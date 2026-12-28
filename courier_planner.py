"""Personal shift-start comparisons for one district and transport."""

from datetime import datetime, time, timedelta
from math import isfinite
from statistics import median

from config import MOSCOW_TZ

HISTORY_DAYS = 90
RECENT_DAYS = 28
MIN_DAYS = 4
MIN_HOURS = 8
START_RADIUS_HOURS = 1.5
NEAR_RATIO = 0.10
VEHICLES = ("foot", "bicycle", "scooter", "motorcycle", "car", "other")


def _local_time(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return result.astimezone(MOSCOW_TZ).replace(tzinfo=None) if result.tzinfo else result


def _observations(rows, now, day):
    weekend = day.weekday() >= 5
    history = []
    for row in rows:
        start = _local_time(row.get("started_at"))
        recorded_at = _local_time(row.get("timestamp"))
        hours, cash = row["hours_worked"], row["net_income"]
        if not start or not recorded_at or not 0.75 <= hours <= 14:
            continue
        age_days = (now.date() - start.date()).days
        if (not 0 <= age_days <= HISTORY_DAYS or (start.weekday() >= 5) != weekend
                or recorded_at > now or recorded_at < start or start + timedelta(hours=hours) > now):
            continue
        count = row["orders_count"]
        order_rate = count / hours if row["orders_count_known"] and 0 <= count / hours <= 80 else None
        economic = row.get("economic_income")
        history.append({
            "economic_income_per_hour": economic / hours if economic is not None and isfinite(economic) else None,
            "date": start.date(), "start_hour": start.hour + start.minute / 60,
            "hours": hours, "recency": 2 ** (-age_days / 30), "recent": age_days <= RECENT_DAYS,
            "net_income_per_hour": cash / hours if cash is not None and isfinite(cash) else None, "orders_per_hour": order_rate,
        })
    return history


def _by_day(samples, metric):
    groups = {}
    for row in samples:
        if row[metric] is not None:
            groups.setdefault(row["date"], []).append(row)
    observations = []
    for rows in groups.values():
        hours = sum(row["hours"] for row in rows)
        observations.append((median(row[metric] for row in rows), hours, rows[0]["recency"], rows[0]["recent"]))
    return observations


def _estimate(samples, metric, prior_days):
    days = _by_day(samples, metric)
    if len(days) < MIN_DAYS or sum(day[1] for day in days) < MIN_HOURS or sum(day[3] for day in days) < 2:
        return None
    values = [day[0] for day in days]
    midpoint = median(values)
    absolute_deviation = median(abs(value - midpoint) for value in values)
    # A small floor avoids forcing legitimate small variations to zero.
    tolerance = max(3 * absolute_deviation, 0.5 if metric == "orders_per_hour" else 50)
    weights = [day[2] for day in days]
    estimate = sum(
        max(midpoint - tolerance, min(midpoint + tolerance, value)) * weight
        for value, weight in zip(values, weights)
    ) / sum(weights)
    prior = median(day[0] for day in prior_days)
    # Two equivalent days of shrinkage toward comparable local history.
    weight = sum(weights) / (sum(weights) + 2)
    return {
        "value": round(estimate * weight + prior * (1 - weight), 1),
        "days": len(days), "recent_days": sum(day[3] for day in days),
    }


def _weather_for_slots(weather, now):
    observed = _local_time((weather or {}).get("observed_at"))
    if not observed or not timedelta(0) <= now - observed <= timedelta(hours=6):
        return {}
    result = {}
    for point in weather.get("forecast", []):
        moment = _local_time(point.get("valid_at"))
        if moment and moment.minute == 0 and moment.second == 0 and isinstance(point.get("text"), str):
            result[moment] = point["text"]
    return result


def _windows(slots):
    ranges = []
    for slot in slots:
        if ranges and ranges[-1]["end_hour"] == slot["hour"]:
            ranges[-1]["end_hour"] = slot["hour"] + 1
        else:
            ranges.append({"start_hour": slot["hour"], "end_hour": slot["hour"] + 1})
    return ranges


def build_plan(preferences, rows, now, offset=0, *, weather=None, context=None, work_type="courier"):
    now = _local_time(now)
    day = now.date() + timedelta(days=offset)
    base = {"date": day.isoformat(), "timezone": "Europe/Moscow", "preferences": preferences,
            "work_type": work_type}
    if not preferences:
        return {**base, "status": "setup", "decision": "setup", "hours": [], "windows": []}

    history = _observations(rows, now, day)
    taxi = work_type == "taxi"
    metrics = ("net_income_per_hour", "economic_income_per_hour", "orders_per_hour") if taxi else (
        "orders_per_hour", "net_income_per_hour")
    priors = {metric: _by_day(history, metric) for metric in metrics}
    forecast = _weather_for_slots(weather, now)
    slots = []
    for hour in range(preferences["start_hour"], preferences["end_hour"]):
        moment = datetime.combine(day, time(hour))
        remaining = moment + timedelta(hours=1) - now
        available = remaining >= timedelta(minutes=30)
        samples = [shift for shift in history if abs(shift["start_hour"] - hour) <= START_RADIUS_HOURS]
        slots.append({
            "hour": hour, "available": available, "sample_days": len({shift["date"] for shift in samples}),
            "estimates": {metric: _estimate(samples, metric, priors[metric]) for metric in metrics},
            "weather": forecast.get(moment) if available else None,
            "is_example": not taxi and not history and (12 <= hour < 15 or 18 <= hour < 21),
        })

    available_slots = [slot for slot in slots if slot["available"]]
    if taxi:
        # Avoid calling two overlapping +/-90 minute bands independent evidence.
        # A taxi recommendation compares only known cash net income, not ride count.
        comparable = [slot["hour"] for slot in available_slots if slot["estimates"]["net_income_per_hour"]]
        metric = "net_income_per_hour" if comparable and max(comparable) - min(comparable) > 2 * START_RADIUS_HOURS else None
    else:
        metric = next((key for key in metrics if sum(bool(slot["estimates"][key]) for slot in available_slots) >= 2), None)
    selected = []
    reason = "outside_availability"
    if available_slots:
        if metric:
            measured = [
                slot for slot in available_slots
                if slot["estimates"][metric] and (
                    slot["estimates"]["net_income_per_hour"] is None
                    or slot["estimates"]["net_income_per_hour"]["value"] > 0
                )
            ]
            best = max((slot["estimates"][metric]["value"] for slot in measured), default=0)
            if best > 0:
                tolerance = max(best * NEAR_RATIO, 0.2 if metric == "orders_per_hour" else 20)
                selected = [slot for slot in measured if slot["estimates"][metric]["value"] >= best - tolerance]
                reason = "personal_history"
            else:
                reason = "nonpositive_history"
        elif taxi:
            reason = "insufficient_history"
        elif not history:
            selected = [slot for slot in available_slots if slot["is_example"]]
            reason = "illustrative_profile" if selected else "no_example_in_availability"
        else:
            reason = "insufficient_history"

    selected_hours = {slot["hour"] for slot in selected}
    for slot in slots:
        slot["is_peak"] = slot["hour"] in selected_hours
    windows = _windows(selected)
    if not selected:
        decision = "none"
    elif reason == "illustrative_profile" or offset:
        decision = "plan"
    else:
        decision = "now" if now.hour in selected_hours else "wait"
    return {
        **base, "status": reason, "decision": decision, "metric": metric,
        "source": "personal_history" if history else "no_history" if taxi else "illustrative_profile",
        "confidence": "limited" if reason == "personal_history" else "low",
        "hours": slots, "windows": windows, "nearest_window": windows[0] if windows else None,
        "context": context or {},
        "rules": {"min_days": MIN_DAYS, "min_hours": MIN_HOURS, "history_days": HISTORY_DAYS},
    }
