"""First-stage, data-limited demand signals for taxi and courier work."""

from collections import defaultdict
from datetime import datetime, timedelta
import math
from statistics import median

import config
from external_factors import poi_scores

TAXI_HISTORY_DAYS = 30
COURIER_HISTORY_DAYS = 90
COURIER_RECENT_DAYS = 45
COURIER_ORDER_MIN_SAMPLES = 3
COURIER_ORDER_MIN_DAYS = 2
TAXI_CURRENT_WINDOW = timedelta(hours=2)
TAXI_MIN_HISTORY_SAMPLES = 3
TAXI_RECENT_HALF_LIFE_MINUTES = 30
TAXI_HISTORY_HALF_LIFE_DAYS = 14
HORIZON_RATIO_MIN = 0.75
HORIZON_RATIO_MAX = 1.25

# Если личной истории мало, список дополняется стартовой оценкой по заведениям:
# одна-две смены не должны скрывать остальные районы.
BLEND_MIN_DISTRICTS = 5

# Насколько непогода усиливает спрос в баллах (ТЗ, п. 12: у такси и доставки
# влияние разное). Значение — доля, на которую умножается базовый балл.
WEATHER_IMPACT_TAXI = 0.12
WEATHER_IMPACT_COURIER = 0.10

# Горизонты прогноза из ТЗ, п. 6.4
HORIZONS = (30, 60, 120)

# Типичный профиль спроса по часам суток (0..23), нормирован относительно 1.0.
# Это начальная гипотеза для сравнения горизонтов: она не меняет текущий балл,
# а показывает, как он обычно смещается к указанному часу.
# Калибровать по факту наблюдений — ТЗ, п. 9.3.
TAXI_HOUR_PROFILE = (
    0.50, 0.40, 0.35, 0.30, 0.30, 0.35, 0.50, 0.85, 1.00, 0.95,
    0.85, 0.80, 0.85, 0.85, 0.80, 0.80, 0.90, 1.05, 1.00, 0.90,
    0.80, 0.75, 0.70, 0.60,
)
COURIER_HOUR_PROFILE = (
    0.20, 0.15, 0.10, 0.10, 0.15, 0.30, 0.50, 0.70, 0.80, 0.80,
    0.90, 1.00, 1.20, 1.15, 0.90, 0.80, 0.85, 1.00, 1.20, 1.15,
    1.00, 0.80, 0.50, 0.30,
)


def _hour_factor(moment: datetime, work_type: str) -> float:
    profile = TAXI_HOUR_PROFILE if work_type == "taxi" else COURIER_HOUR_PROFILE
    hour = moment.hour % 24
    fraction = (moment.minute * 60 + moment.second) / 3600
    return profile[hour] * (1 - fraction) + profile[(hour + 1) % 24] * fraction


def _horizon_scores(
    score: float, now: datetime, work_type: str, factors: dict | None = None,
    *, for_ranking: bool = False,
) -> dict[str, float]:
    """Балл на 30/60/120 минут вперёд.

    Балл `score` — это сигнал на ближайший час, поэтому горизонт 60 совпадает
    с ним, а 30 и 120 показывают ожидаемый сдвиг по типичному профилю суток.
    """
    # The published score is the 60-minute anchor, not a current-hour value.
    # A bounded smooth seasonal adjustment avoids fictitious overnight spikes.
    anchor = now + timedelta(minutes=60)
    base = _hour_factor(anchor, work_type)
    weather_base, _ = _weather_multiplier(factors or {}, work_type, at=anchor, reference=now)
    result: dict[str, float] = {}
    for minutes in HORIZONS:
        if minutes == 60:
            result["60"] = score
            continue
        moment = now + timedelta(minutes=minutes)
        ratio = _hour_factor(moment, work_type) / base if base else 1.0
        ratio = _clamp(ratio, HORIZON_RATIO_MIN, HORIZON_RATIO_MAX)
        horizon_weather, _ = _weather_multiplier(factors or {}, work_type, at=moment, reference=now)
        # Weather is separately bounded by the published impact model.
        multiplier = ratio * horizon_weather / weather_base
        result[str(minutes)] = score * multiplier if for_ranking else _adjusted_score(score, multiplier)
    return result



def _finite_float(value, default=0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _weather_multiplier(
    factors: dict, work_type: str, *, at: datetime | None = None,
    reference: datetime | None = None,
) -> tuple[float, str | None]:
    """Bounded weather context; use dated hourly forecast at each horizon.

    Legacy weather objects without a timestamp remain compatible. Dated stale
    observations must not be interpreted as present weather or as a future forecast.
    """
    weather = factors.get("weather") or {}
    selected = weather
    impact = _clamp(_finite_float(weather.get("impact")), 0, 1)
    if at is not None:
        reference = reference or at
        observed = _parse_timestamp(weather.get("observed_at"))
        # Forecast points are only trusted by their full date/time, not HH:MM
        # (which would match yesterday's conditions after midnight).
        points = []
        if observed is not None and abs((reference - observed).total_seconds()) <= 90 * 60:
            points.append((observed, impact, weather))
        elif observed is None and not weather.get("observed_at"):
            points.append((reference, impact, weather))
        for candidate in weather.get("forecast") or []:
            if not isinstance(candidate, dict):
                continue
            valid_at = _parse_timestamp(candidate.get("valid_at"))
            value = _finite_float(candidate.get("impact"), -1)
            if valid_at is not None and value >= 0 and valid_at >= reference - timedelta(minutes=90):
                points.append((valid_at, _clamp(value, 0, 1), candidate))
        if points:
            points.sort(key=lambda point: point[0])
            before = [point for point in points if point[0] <= at]
            after = [point for point in points if point[0] >= at]
            nearest = min(points, key=lambda point: abs((point[0] - at).total_seconds()))
            if abs((nearest[0] - at).total_seconds()) <= 90 * 60:
                selected = nearest[2]
                impact = nearest[1]
                if before and after and after[0][0] > before[-1][0]:
                    left, right = before[-1], after[0]
                    span = (right[0] - left[0]).total_seconds()
                    if span <= 3 * 3600:
                        portion = (at - left[0]).total_seconds() / span
                        impact = left[1] * (1 - portion) + right[1] * portion
            else:
                # Preserve previous behaviour for undated legacy current-only
                # inputs but do not extrapolate a dated stale observation.
                if observed is not None or weather.get("observed_at"):
                    return 1.0, None
        elif weather.get("observed_at"):
            return 1.0, None
    if impact <= 0:
        return 1.0, None
    share = WEATHER_IMPACT_TAXI if work_type == "taxi" else WEATHER_IMPACT_COURIER
    label = f"{selected.get('emoji', '')} {selected.get('text', '')}".strip()
    return 1.0 + share * impact, label or None


def _courier_mode_context(vehicle_type: str, weather: dict | None) -> str:
    """Give cautious, mode-specific context without treating weather as orders."""
    modes = {
        "foot": ("пешком", "Пешая доставка"),
        "walking": ("пешком", "Пешая доставка"),
        "bicycle": ("на велосипеде", "Велосипедная доставка"),
        "bike": ("на велосипеде", "Велосипедная доставка"),
        "scooter": ("на самокате", "Доставка на самокате"),
        "motorcycle": ("на мотоцикле", "Моторизованная доставка"),
        "car": ("на автомобиле", "Автомобильная доставка"),
    }
    key = str(vehicle_type or "").strip().lower()
    mode = modes.get(key)
    if not mode:
        return (
            "Тип транспорта не указан или не распознан; прогноз не переносит "
            "оценки между режимами."
        )
    name, label = mode
    try:
        impact = float((weather or {}).get("impact") or 0)
    except (TypeError, ValueError):
        impact = 0
    if impact >= 0.5 and key in {"foot", "walking", "bicycle", "bike", "scooter"}:
        return (
            f"{label} {name}: непогода может усложнить передвижение; "
            "это контекст условий, а не отдельная оценка спроса."
        )
    if impact >= 0.5 and key in {"car", "motorcycle"}:
        return (
            f"{label} {name}: учитывай дорожные условия; погодный сигнал "
            "не является прогнозом коэффициента сервиса."
        )
    return f"Персональная история отбирается для транспорта {name}."


def _canonical_vehicle_type(vehicle_type: str) -> str:
    key = str(vehicle_type or "").strip().lower()
    return {"walking": "foot", "bike": "bicycle"}.get(key, key)


def _pickup_delay_signals(factors: dict, now: datetime) -> list[dict]:
    """Expose fresh restaurant pickup-delay reports without affecting demand."""
    result = []
    for district, details in (factors.get("report_details") or {}).items():
        report = ((details.get("category_details") or {}).get("pickup_delay") or {})
        try:
            reporters = int(report.get("reporters") or 0)
            confirmed_reporters = int(
                report.get("recent_reporters", reporters) or 0
            )
        except (TypeError, ValueError):
            reporters = 0
            confirmed_reporters = 0
        updated = _parse_timestamp(report.get("last_report_update"))
        if not report.get("report_count", reporters) or updated is None or updated > now:
            continue
        age_minutes = round((now - updated).total_seconds() / 60)
        if age_minutes > 45:
            continue
        result.append({
            "district": district,
            "risk": "corroborated" if confirmed_reporters >= 2 else "single",
            "reporters": reporters,
            "corroborating_reporters": confirmed_reporters,
            "reported_minutes_ago": age_minutes,
            "separate_from_demand": True,
        })
    return sorted(result, key=lambda row: (row["reported_minutes_ago"], row["district"]))


def _adjusted_score(score: int, multiplier: float) -> int:
    return max(0, min(100, round(score * multiplier)))


def _location_multiplier(factors: dict, district: str) -> float:
    """Добавка к баллу района от аэропортов и мероприятий (ТЗ, п. 7.3 и 13)."""
    airports_map = factors.get("airports") or {}
    events_map = factors.get("events") or {}
    bonus = (
        _clamp(_finite_float(airports_map.get(district)), 0, 0.15)
        + _clamp(_finite_float(events_map.get(district)), 0, 0.20)
    )
    if bonus <= 0:
        return 1.0
    return 1.0 + min(0.25, bonus)


def _reports_multiplier(factors: dict, district: str) -> float:
    """Множитель по сообщениям водителей и курьеров (ТЗ, п. 9.2, 10, 14)."""
    reports = factors.get("reports") or {}
    value = _finite_float(reports.get(district), 1.0)
    return _clamp(value, 0.85, 1.15) if value > 0 else 1.0


def _traffic_multiplier(factors: dict, district: str) -> float:
    """Apply a small road-access penalty, not a direct demand measurement."""
    traffic = factors.get("traffic") or {}
    impact = _finite_float(traffic.get(district))
    return 1.0 - min(0.12, max(0.0, impact))


def _community_multiplier(factors: dict, district: str) -> float:
    """Cautious multiplier from anonymised historical Telegram signals."""
    community = factors.get("community") or {}
    impact = _finite_float(community.get(district))
    return 1.0 + max(-0.03, min(0.03, impact))


def _traffic_suffix(factors: dict) -> str:
    if not factors.get("traffic"):
        return ""
    return (
        " Дорожная обстановка TomTom слегка снижает оценку рядом с инцидентами; "
        "это не прямое измерение спроса."
    )


def _courier_item_signals(
    factors: dict, district: str, metric_type: str, now: datetime | None = None
) -> list[str]:
    if metric_type == "poi_baseline":
        signals = ["Плотность кафе и магазинов"]
    elif metric_type == "orders_per_hour":
        signals = ["Личные заказы/ч"]
    else:
        signals = ["Личный доход/ч"]

    _, weather_label = _weather_multiplier(
        factors, "courier", at=now + timedelta(minutes=60) if now is not None else None,
        reference=now,
    )
    if weather_label:
        signals.append("Погодный спрос")

    for key, label in (
        ("events", "Событие рядом"),
        ("airports", "Аэропорт рядом"),
    ):
        try:
            if float((factors.get(key) or {}).get(district, 0)) > 0:
                signals.append(label)
        except (TypeError, ValueError):
            continue

    try:
        if float((factors.get("traffic") or {}).get(district, 0)) > 0:
            signals.append("Дорожные инциденты")
    except (TypeError, ValueError):
        pass

    reports = _reports_multiplier(factors, district)
    categories = set(
        ((factors.get("report_details") or {}).get(district) or {}).get(
            "report_categories"
        ) or []
    )
    if reports > 1.005:
        if "few_couriers" in categories:
            label = "Мало курьеров"
        elif "many_orders" in categories:
            label = "Много заказов"
        else:
            label = "Сообщения: спрос выше"
        signals.append(f"{label} ({(reports - 1) * 100:+.1f}%)")
    elif reports < 0.995:
        if "many_couriers" in categories:
            label = "Высокая конкуренция"
        elif "long_wait" in categories:
            label = "Долгое ожидание"
        else:
            label = "Сообщения: есть сложности"
        signals.append(f"{label} ({(reports - 1) * 100:+.1f}%)")

    return signals[:6]



def _parse_timestamp(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(config.MOSCOW_TZ).replace(tzinfo=None)
    return parsed


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(value, upper))


def _coefficient_score(value: float) -> int:
    return round(_clamp((value - 0.5) / 4.5 * 100, 0, 100))


def _taxi_forecast(inputs: dict, now: datetime, factors: dict) -> dict:
    current_since = now - TAXI_CURRENT_WINDOW
    history_since = now - timedelta(days=TAXI_HISTORY_DAYS)
    valid_districts = set(config.MOSCOW_DISTRICTS)
    multiplier, weather_label = _weather_multiplier(
        factors, "taxi", at=now + timedelta(minutes=60), reference=now
    )
    # A single account can contribute only its latest current observation in
    # each district, and only one observation per historical calendar day.
    # This limits repeated submissions without treating them as independent votes.
    recent_by_district = defaultdict(dict)
    history_by_district = defaultdict(dict)
    for report in inputs.get("reports", []):
        district = report.get("district")
        timestamp = _parse_timestamp(report.get("timestamp"))
        coefficient = _finite_float(report.get("coefficient"), -1.0)
        if (
            district not in valid_districts or timestamp is None
            or timestamp > now or timestamp < history_since
            or not 0.5 <= coefficient <= 5
        ):
            continue
        account = str(report.get("user_id") or "unknown")
        if timestamp >= current_since:
            target, key = recent_by_district[district], account
        else:
            # Compare the actual wall-clock window on the same weekday.
            if timestamp.weekday() != now.weekday() or abs(timestamp.hour - now.hour) > 1:
                continue
            target, key = history_by_district[district], (account, timestamp.date())
        previous = target.get(key)
        if previous is None or timestamp > previous[0]:
            target[key] = (timestamp, coefficient)

    def weighted_average(rows, half_life_minutes):
        weights = [
            2 ** (-max(0, (now - timestamp).total_seconds() / 60) / half_life_minutes)
            for timestamp, _ in rows
        ]
        return (
            sum(weight * row[1] for weight, row in zip(weights, rows)) / sum(weights)
            if weights else None
        )

    items = []
    for district in set(recent_by_district) | set(history_by_district):
        recent = list(recent_by_district[district].values())
        history = list(history_by_district[district].values())
        history_days = defaultdict(list)
        for timestamp, value in history:
            history_days[timestamp.date()].append((timestamp, value))
        # Weight each day once, so repeated reports on a single date are not
        # mistaken for a stable pattern. More recent weeks receive more weight.
        daily_history = [
            (max(row[0] for row in rows), sum(row[1] for row in rows) / len(rows))
            for rows in history_days.values()
        ]
        current_average = weighted_average(recent, TAXI_RECENT_HALF_LIFE_MINUTES)
        history_average = (
            weighted_average(daily_history, TAXI_HISTORY_HALF_LIFE_DAYS * 1440)
            if len(daily_history) >= TAXI_MIN_HISTORY_SAMPLES else None
        )
        if current_average is None and history_average is None:
            continue

        latest_age = (
            (now - max(timestamp for timestamp, _ in recent)).total_seconds() / 60
            if recent else None
        )
        freshness = 2 ** (-latest_age / 60) if latest_age is not None else 0.0
        # Blend measured coefficient values first. External contextual factors
        # influence the relative score but not a supposed observed coefficient.
        if current_average is not None and history_average is not None:
            current_weight = _clamp(0.25 + 0.18 * min(len(recent), 3) * freshness, 0.25, 0.79)
            predicted = current_average * current_weight + history_average * (1 - current_weight)
        else:
            predicted = current_average if current_average is not None else history_average
        base_score = _coefficient_score(predicted)
        score = _adjusted_score(
            base_score,
            multiplier
            * _location_multiplier(factors, district)
            * _traffic_multiplier(factors, district)
            * _community_multiplier(factors, district)
            * _reports_multiplier(factors, district),
        )
        if recent:
            support = min(75, 25 + min(len(recent), 4) * 10 + min(len(history_days), 4) * 3)
            spread = max(row[1] for row in recent) - min(row[1] for row in recent)
            agreement = 1 - min(0.28, spread / 4.5 * 0.28)
            confidence = round(max(10, support * (0.50 + 0.50 * freshness) * agreement))
        else:
            confidence = min(45, 10 + len(history_days) * 5)

        difference = (
            current_average - history_average
            if current_average is not None and history_average is not None
            else None
        )
        trend = (
            "rising" if difference is not None and difference >= 0.15
            else "falling" if difference is not None and difference <= -0.15
            else "steady" if difference is not None
            else "unknown"
        )
        items.append({
            "district": district,
            "score": score,
            "score_base": base_score,
            "confidence": confidence,
            "trend": trend,
            "sample_count": len(recent) + (len(history_days) if history_average is not None else 0),
            "recent_samples": len(recent),
            "historical_samples": len(history_days) if history_average is not None else 0,
            "current_coefficient": round(current_average, 2) if current_average is not None else None,
            "historical_coefficient": round(history_average, 2) if history_average is not None else None,
            "predicted_coefficient": round(predicted, 2),
            "recent_reporters": len(recent),
            "historical_days": len(history_days),
            "latest_report_minutes_ago": round(latest_age) if latest_age is not None else None,
            "metric_label": "коэффициент",
            "horizons": _horizon_scores(score, now, "taxi", factors),
        })

    items.sort(key=lambda item: (-item["score"], -item["confidence"], item["district"]))
    # Cold start: show a clearly labelled spatial context only when we have
    # a positive independent event/arrival signal. Never manufacture a taxi
    # coefficient or imply actual orders from event schedules.
    if not items:
        context = []
        for district in valid_districts:
            event_bonus = _clamp(_finite_float((factors.get("events") or {}).get(district)), 0, 0.20)
            airport_bonus = _clamp(_finite_float((factors.get("airports") or {}).get(district)), 0, 0.15)
            signal = min(0.25, event_bonus + airport_bonus)
            if signal < 0.005:
                continue
            context.append({
                "district": district, "score": round(signal / 0.25 * 100),
                "confidence": 20, "sample_count": 0, "trend": "unknown",
                "method": "taxi_context_baseline", "metric_label": "городской контекст",
                "signals": (["Мероприятие рядом"] if event_bonus else [])
                    + (["Прилёты рядом"] if airport_bonus else []),
            })
        if context:
            context.sort(key=lambda item: (-item["score"], item["district"]))
            return {
                "work_type": "taxi", "title": "Городские сигналы без замеров такси",
                "status": "baseline", "method": "taxi_context_baseline",
                "horizon_minutes": None, "horizon_supported": False,
                "note": "Замеров такси нет. Показаны только подтверждённые расписания "
                        "мероприятий или прилётов и относительная сила их косвенного влияния. "
                        "Это не коэффициенты, не спрос на заказы и не гарантия заработка.",
                "empty_message": "Нет подтверждённых городских сигналов.",
                "items": context[:7], "after_delivery_candidates": [],
            }
    status = (
        "insufficient_data" if not items
        else "available" if sum(item["sample_count"] for item in items) >= 5
        and max(item["confidence"] for item in items) >= 45
        else "limited"
    )
    weather_suffix = (
        f" Погода на горизонте часа: {weather_label}."
        if weather_label
        else " Погода сейчас недоступна, оценка без неё."
    )
    return {
        "work_type": "taxi",
        "title": "Сигнал спроса на такси на ближайший час",
        "horizon_minutes": 60,
        "status": status,
        "note": (
            "Оценка учитывает свежие коэффициенты (за 2 часа), похожий день и "
            "час за последние 30 дней, погоду и сообщения водителей о пробках и "
            "спросе. Один водитель — один свежий замер по району; свежесть "
            "и независимость наблюдений влияют на вес и уверенность. "
            "Балл 0–100 — сравнительный ориентир, не число заказов; уверенность "
            "отражает качество наблюдений, не доказанную вероятность. "
            "Пока не учитываются реальное число машин на линии и расстояние от "
            "вашей точки." + weather_suffix + _traffic_suffix(factors)
        ),
        "empty_message": (
            "Пока недостаточно замеров на это время. Добавляй коэффициенты, "
            "чтобы постепенно сформировать историю."
        ),
        # Nearby recommendations must be able to use districts outside the
        # seven citywide leaders, with exactly the same horizon scores.
        "after_delivery_candidates": [
            _nearby_candidate(item) for item in items
            if item["confidence"] >= 45 and item["sample_count"] > 0
        ],
        "items": items[:7],
    }


def _nearby_candidate(item: dict) -> dict:
    """Share only aggregate forecast fields needed on the map and nearby card."""
    keys = ("district", "score", "score_base", "confidence", "sample_count",
            "method", "horizons", "ranking_horizons")
    return {key: (dict(item[key]) if isinstance(item[key], dict) else item[key])
            for key in keys if key in item}


def _courier_hints(inputs: dict) -> list[str]:
    """Почему часть смен не участвует в прогнозе — простым языком."""
    hints: list[str] = []
    excluded = inputs.get("excluded") or {}
    if excluded.get("no_district"):
        hints.append(
            f"{excluded['no_district']} смен(и) без района не учитываются — "
            "укажи район при сохранении."
        )
    if excluded.get("no_hours"):
        hints.append(
            f"{excluded['no_hours']} смен(и) без часов не учитываются — "
            "укажи длительность смены, иначе доход в час не посчитать."
        )
    other = inputs.get("other_direction_shifts") or 0
    if other:
        hints.append(
            f"Ещё {other} смен(и) записаны в другом направлении: такси и "
            "доставка считаются отдельно."
        )
    unknown_orders = inputs.get("orders_count_unknown")
    if unknown_orders is None:
        unknown_orders = (inputs.get("excluded") or {}).get("orders_count_unknown", 0)
    if unknown_orders:
        hints.append(
            f"В {unknown_orders} смен(ах) не указано число заказов; они не "
            "учитываются при расчёте заказов/ч. Укажи число заказов, включая 0."
        )
    return hints


def _baseline_items(
    factors: dict, now: datetime, skip: set[str] | None = None
) -> list[dict]:
    """Пункты стартовой оценки по плотности заведений (OpenStreetMap)."""
    density = factors.get("poi_density")
    if not density:
        # Снимок с диска специально не подхватывается автоматически:
        # без явно переданных данных поведение должно оставаться прежним.
        return []
    scores = poi_scores(density)
    if not scores:
        return []
    excluded = skip or set()
    multiplier, _ = _weather_multiplier(
        factors, "courier", at=now + timedelta(minutes=60), reference=now
    )
    items = []
    for district, index in scores.items():
        if district in excluded:
            continue
        base_score = index * 100
        rank_score = base_score * (
            multiplier
            * _location_multiplier(factors, district)
            * _traffic_multiplier(factors, district)
            * _community_multiplier(factors, district)
            * _reports_multiplier(factors, district)
        )
        ranking = _horizon_scores(rank_score, now, "courier", factors, for_ranking=True)
        items.append({
            "district": district,
            "score": _adjusted_score(rank_score, 1),
            "score_base": base_score,
            "confidence": 25,
            "trend": "unknown",
            "sample_count": 0,
            "recent_samples": 0,
            "historical_samples": 0,
            "poi_index": index,
            "metric_label": "плотность заведений",
            "signals": _courier_item_signals(
                factors, district, "poi_baseline", now
            ),
            "method": "poi_baseline",
            "horizons": {key: _adjusted_score(value, 1) for key, value in ranking.items()},
            "ranking_horizons": ranking,
            "poi_snapshot_date": factors.get("poi_snapshot_date"),
        })
    items.sort(key=lambda item: (
        -item["ranking_horizons"]["60"], -item["confidence"], -item["score_base"], item["district"],
    ))
    return items


def _courier_poi_baseline(
    factors: dict, now: datetime, inputs: dict | None = None
) -> dict | None:
    """Стартовая оценка районов без личных смен — по плотности заведений.

    Решает холодный старт: у нового пользователя нет истории, но плотность
    кафе, магазинов и вузов (OpenStreetMap) уже известна.
    """
    if not factors.get("poi_density"):
        return None
    items = _baseline_items(factors, now)
    if not items:
        return None
    _, weather_label = _weather_multiplier(
        factors, "courier", at=now + timedelta(minutes=60), reference=now
    )
    weather_suffix = (
        f" Погода на горизонте часа: {weather_label}."
        if weather_label
        else " Погода сейчас недоступна."
    )
    return {
        "work_type": "courier",
        "title": "Районы по плотности заведений",
        "horizon_minutes": 60,
        "status": "baseline",
        "method": "poi_baseline",
        "note": (
            "Стартовая оценка по плотности кафе, магазинов и вузов "
            "(OpenStreetMap). Это снимок заведений и косвенные сигналы. "
            "Нет замеров заказов и дохода по этим районам."
            + (f" Дата снимка: {factors['poi_snapshot_date']}." if factors.get("poi_snapshot_date") else "")
            + weather_suffix + _traffic_suffix(factors)
        ),
        "empty_message": "Нет данных о плотности заведений.",
        "hints": _courier_hints(inputs or {}),
        "items": items[:7],
    }


def _courier_forecast(inputs: dict, now: datetime, factors: dict) -> dict:
    multiplier, weather_label = _weather_multiplier(
        factors, "courier", at=now + timedelta(minutes=60), reference=now
    )
    valid_districts = set(config.MOSCOW_DISTRICTS)
    recent_since = now - timedelta(days=COURIER_RECENT_DAYS)
    history_since = now - timedelta(days=COURIER_HISTORY_DAYS)
    target_time = now + timedelta(minutes=60)
    all_shifts = inputs.get("shifts", [])
    selected_vehicle = _canonical_vehicle_type(inputs.get("vehicle_type"))
    matching_shifts = [
        shift for shift in all_shifts
        if (
            _canonical_vehicle_type(shift.get("vehicle_type")) == selected_vehicle
            and selected_vehicle
        )
    ]
    legacy_shifts = [
        shift for shift in all_shifts if not shift.get("vehicle_type")
    ]
    if selected_vehicle and matching_shifts:
        shifts = matching_shifts
        transport_basis = "matched"
    elif selected_vehicle and legacy_shifts:
        shifts = legacy_shifts
        transport_basis = "unspecified"
    elif selected_vehicle:
        shifts = []
        transport_basis = "unavailable"
    else:
        shifts = all_shifts
        transport_basis = "all"

    def period_totals():
        return {
            "income": 0.0,
            "depreciation": 0.0,
            "hours": 0.0,
            "shifts": 0,
            "days": set(),
            "orders": 0,
            "order_hours": 0.0,
            "order_shifts": 0,
            "order_days": set(),
        }

    def district_totals():
        return {
            "income": 0.0,
            "depreciation": 0.0,
            "hours": 0.0,
            "shifts": 0,
            "days": set(),
            "orders": 0,
            "order_hours": 0.0,
            "order_shifts": 0,
            "order_days": set(),
            "recent": period_totals(),
            "historical": period_totals(),
        }

    totals_by_district = defaultdict(district_totals)
    timed_totals_by_district = defaultdict(district_totals)

    for shift in shifts:
        district = shift.get("district")
        try:
            hours = float(shift.get("hours_worked") or 0)
            income = (
                float(shift.get("gross_income") or 0)
                + float(shift.get("tips") or 0)
                - float(shift.get("fuel_cost") or 0)
                - float(shift.get("commission_cost") or 0)
                - float(shift.get("maintenance_cost") or 0)
                - float(shift.get("other_cost") or 0)
                - float(shift.get("rental_cost") or 0)
                - float(shift.get("insurance_cost") or 0)
                - float(shift.get("tax_cost") or 0)
                - float(shift.get("charging_cost") or 0)
                - float(shift.get("connectivity_cost") or 0)
            )
            depreciation = float(shift.get("depreciation_cost") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(value) for value in (hours, income, depreciation)):
            continue
        start_time = _parse_timestamp(shift.get("started_at"))
        work_date = _parse_timestamp(shift.get("work_date"))
        if (
            start_time is not None
            and work_date is not None
            and start_time.date() != work_date.date()
        ):
            start_time = None
        timestamp = (
            start_time
            or work_date
            or _parse_timestamp(shift.get("timestamp"))
        )
        if (
            district not in valid_districts
            or hours <= 0
            or timestamp is None
            or timestamp > now
            or timestamp < history_since
        ):
            continue
        total = totals_by_district[district]
        period = total["recent"] if timestamp >= recent_since else total["historical"]
        income_known = shift.get("cash_expenses_known", True) == 1
        # A counted order contributes to throughput even if the cash ledger is incomplete.
        if income_known:
            for aggregate in (total, period):
                aggregate["income"] += income
                aggregate["depreciation"] += depreciation
                aggregate["hours"] += hours
                aggregate["shifts"] += 1
                aggregate["days"].add(timestamp.date())

        has_orders_field = (
            "orders_count" in shift and shift["orders_count"] is not None
        )
        orders_count_known = shift.get("orders_count_known")
        if orders_count_known is None:
            orders_count_known = has_orders_field
        try:
            orders_count = int(shift.get("orders_count") or 0)
        except (TypeError, ValueError, OverflowError):
            orders_count = -1
        if orders_count_known and orders_count >= 0:
            for aggregate in (total, period):
                aggregate["orders"] += orders_count
                aggregate["order_hours"] += hours
                aggregate["order_shifts"] += 1
                aggregate["order_days"].add(timestamp.date())

        if start_time is not None:
            hour_difference = abs(start_time.hour - target_time.hour)
            hour_difference = min(hour_difference, 24 - hour_difference)
            if (
                start_time.weekday() == target_time.weekday()
                and hour_difference <= 1
            ):
                timed = timed_totals_by_district[district]
                if income_known:
                    timed["income"] += income
                    timed["depreciation"] += depreciation
                    timed["hours"] += hours
                    timed["shifts"] += 1
                    timed["days"].add(start_time.date())
                if orders_count_known and orders_count >= 0:
                    timed["orders"] += orders_count
                    timed["order_hours"] += hours
                    timed["order_shifts"] += 1
                    timed["order_days"].add(start_time.date())

    timed_sample_count = sum(
        total["shifts"] for total in timed_totals_by_district.values()
    )
    timed_day_count = len({
        day
        for total in timed_totals_by_district.values()
        for day in total["days"]
    })
    income_time_match_supported = timed_sample_count >= 3 and timed_day_count >= 2

    def order_rates(source):
        return {
            district: total["orders"] / total["order_hours"]
            for district, total in source.items()
            if total["order_hours"] > 0
        }

    all_order_rates = order_rates(totals_by_district)
    order_sample_count = sum(
        total["order_shifts"] for total in totals_by_district.values()
    )
    order_day_count = len({
        day
        for total in totals_by_district.values()
        for day in total["order_days"]
    })
    order_data_supported = (
        order_sample_count >= COURIER_ORDER_MIN_SAMPLES
        and order_day_count >= COURIER_ORDER_MIN_DAYS
        and len(all_order_rates) >= 2
    )
    timed_order_rates = order_rates(timed_totals_by_district)
    timed_order_sample_count = sum(
        total["order_shifts"] for total in timed_totals_by_district.values()
    )
    timed_order_day_count = len({
        day
        for total in timed_totals_by_district.values()
        for day in total["order_days"]
    })
    order_time_match_supported = (
        timed_order_sample_count >= COURIER_ORDER_MIN_SAMPLES
        and timed_order_day_count >= COURIER_ORDER_MIN_DAYS
        and len(timed_order_rates) >= 2
    )
    use_order_rate = order_data_supported
    time_match_supported = (
        order_time_match_supported
        if use_order_rate else income_time_match_supported
    )
    ranking_totals = (
        timed_totals_by_district if time_match_supported else totals_by_district
    )
    rates = (
        order_rates(ranking_totals)
        if use_order_rate
        else {
            district: total["income"] / total["hours"]
            for district, total in ranking_totals.items()
            if total["hours"] > 0
        }
    )
    if not rates:
        baseline = _courier_poi_baseline(factors, now, inputs)
        if baseline is not None:
            baseline["horizon_supported"] = False
            baseline["transport_basis"] = transport_basis
            baseline["transport_type"] = selected_vehicle or None
            if transport_basis == "unavailable":
                baseline["note"] += " В истории нет смен на выбранном транспорте."
            return baseline
        return {
            "work_type": "courier",
            "title": "Районы по вашей истории смен",
            "horizon_minutes": None,
            "horizon_supported": False,
            "transport_basis": transport_basis,
            "transport_type": selected_vehicle or None,
            "status": "insufficient_data",
            "note": (
                "Для персональной оценки нужны сохранённые курьерские смены "
                "с районом, транспортом и количеством отработанных часов."
            ),
            "empty_message": (
                "Пока нет подходящих смен. Указывай район и часы при сохранении "
                "курьерской смены."
            ),
            "hints": _courier_hints(inputs),
            "items": [],
        }

    comparison_rates = {
        district: (
            (
                totals_by_district[district]["recent"]["orders"]
                / totals_by_district[district]["recent"]["order_hours"]
                if use_order_rate else
                totals_by_district[district]["recent"]["income"]
                / totals_by_district[district]["recent"]["hours"]
            )
            if not time_match_supported
            and (
                totals_by_district[district]["recent"]["order_hours"] > 0
                if use_order_rate else
                totals_by_district[district]["recent"]["hours"] > 0
            )
            else rates[district]
        )
        for district in ranking_totals
        if district in rates
    }
    def metric_evidence(total):
        if use_order_rate:
            hours = total["order_hours"]
            count = total["order_shifts"]
            days = total["order_days"]
            value = total["orders"] / hours if hours > 0 else None
        else:
            hours = total["hours"]
            count = total["shifts"]
            days = total["days"]
            value = total["income"] / hours if hours > 0 else None
        return value, hours, count, len(days)

    def reliable(total):
        value, hours, count, days = metric_evidence(total)
        return value is not None and hours >= 3 and count >= 3 and days >= 2

    comparison_totals = {}
    for district in comparison_rates:
        recent = totals_by_district[district]["recent"]
        comparison_totals[district] = (
            recent if not time_match_supported and metric_evidence(recent)[0] is not None
            else ranking_totals[district]
        )

    stable_rates = {
        district: metric_evidence(total)[0]
        for district, total in comparison_totals.items() if reliable(total)
    }
    ranking_rates = {}
    ranking_basis = {}
    for district, raw_rate in comparison_rates.items():
        selected = comparison_totals[district]
        _, hours, count, days = metric_evidence(selected)
        prior = None
        basis = "observed"
        if not reliable(selected):
            older = totals_by_district[district]["historical"]
            if reliable(older):
                prior = metric_evidence(older)[0]
                basis = "district_history"
            elif stable_rates:
                prior = median(stable_rates.values())
                basis = "personal_history"
        if prior is not None:
            # Prior weight is stated and fixed for cold-start stabilization;
            # it can later be calibrated with chronological holdout data.
            weight = (hours / (hours + 12.0)) * min(1.0, days / 2)
            ranking_rates[district] = prior + (raw_rate - prior) * weight
        else:
            ranking_rates[district] = raw_rate
        ranking_basis[district] = basis

    minimum_rate = min(ranking_rates.values())
    maximum_rate = max(ranking_rates.values())
    items = []
    for district, rate in comparison_rates.items():
        total = ranking_totals[district]
        trend_total = totals_by_district[district]
        recent_total = trend_total["recent"]
        historical_total = trend_total["historical"]
        if use_order_rate:
            recent_rate = (
                recent_total["orders"] / recent_total["order_hours"]
                if recent_total["order_hours"] > 0 else None
            )
            historical_rate = (
                historical_total["orders"] / historical_total["order_hours"]
                if historical_total["order_hours"] > 0 else None
            )
            sample_count = total["order_shifts"]
            sample_days = total["order_days"]
            recent_samples = recent_total["order_shifts"]
            historical_samples = historical_total["order_shifts"]
        else:
            recent_rate = (
                recent_total["income"] / recent_total["hours"]
                if recent_total["hours"] > 0 else None
            )
            historical_rate = (
                historical_total["income"] / historical_total["hours"]
                if historical_total["hours"] > 0 else None
            )
            sample_count = total["shifts"]
            sample_days = total["days"]
            recent_samples = recent_total["shifts"]
            historical_samples = historical_total["shifts"]
        recent_metric_has_data = (
            recent_total["order_hours"] > 0
            if use_order_rate else recent_total["hours"] > 0
        )
        rate_period = (
            "similar_time"
            if time_match_supported
            else "recent_45"
            if recent_metric_has_data
            else "history_90"
        )
        change = (
            recent_rate - historical_rate
            if recent_rate is not None and historical_rate is not None
            else None
        )
        threshold = (
            max(abs(historical_rate) * 0.1, 0.1 if use_order_rate else 25)
            if historical_rate is not None else None
        )
        trend = (
            "rising" if change is not None and change >= threshold
            else "falling" if change is not None and change <= -threshold
            else "steady" if change is not None
            else "unknown"
        )
        # Small differences are not evidence of an extreme 0 vs 100 gap.
        midpoint = (minimum_rate + maximum_rate) / 2
        min_span = max(0.5 if use_order_rate else 25.0, abs(midpoint) * 0.15)
        span = max(maximum_rate - minimum_rate, min_span)
        base_score = round(_clamp(50 + (ranking_rates[district] - midpoint) / span * 100, 0, 100))
        score = _adjusted_score(
            base_score,
            multiplier
            * _location_multiplier(factors, district)
            * _traffic_multiplier(factors, district)
            * _community_multiplier(factors, district)
            * _reports_multiplier(factors, district),
        )
        comparison_total = (
            recent_total if rate_period == "recent_45" else total
        )
        net_income_per_hour = (
            comparison_total["income"] / comparison_total["hours"]
            if comparison_total["hours"] > 0 else None
        )
        economic_profit_per_hour = (
            (comparison_total["income"] - comparison_total["depreciation"])
            / comparison_total["hours"] if comparison_total["hours"] > 0 else None
        )
        orders_per_hour = (
            comparison_total["orders"] / comparison_total["order_hours"]
            if comparison_total["order_hours"] > 0 else None
        )
        # Confidence reflects the observations actually used by the selected
        # period, not shifts discarded by the recent/similar-time filter.
        selected_count = comparison_total["order_shifts"] if use_order_rate else comparison_total["shifts"]
        selected_days = comparison_total["order_days"] if use_order_rate else comparison_total["days"]
        selected_hours = comparison_total["order_hours"] if use_order_rate else comparison_total["hours"]
        freshness_weight = 0.75 if rate_period == "history_90" else 1.0
        transport_weight = 0.85 if transport_basis in {"unspecified", "all"} else 1.0
        confidence = round(min(85, 15 + min(selected_count, 5) * 9 + min(len(selected_days), 5) * 4
            + min(selected_hours, 20) / 20 * 5) * freshness_weight * transport_weight)
        items.append({
            "district": district,
            "score": score,
            "score_base": base_score,
            "confidence": confidence,
            "trend": trend,
            "sample_count": sample_count,
            "effective_sample_count": selected_count,
            "income_sample_count": comparison_total["shifts"],
            "effective_sample_days": len(selected_days),
            "recent_samples": recent_samples,
            "historical_samples": historical_samples,
            "metric_type": (
                "orders_per_hour" if use_order_rate else "net_income_per_hour"
            ),
            "signals": _courier_item_signals(
                factors,
                district,
                "orders_per_hour" if use_order_rate else "net_income_per_hour", now
            ),
            "rate_period": rate_period,
            "ranking_rate": round(ranking_rates[district], 2),
            "ranking_basis": ranking_basis[district],
            "metric_label": "заказов/ч" if use_order_rate else "чистый доход/ч",
            "orders_per_hour": (
                round(orders_per_hour, 2) if orders_per_hour is not None else None
            ),
            "recent_orders_per_hour": (
                round(recent_rate, 2)
                if use_order_rate and recent_rate is not None else None
            ),
            "historical_orders_per_hour": (
                round(historical_rate, 2)
                if use_order_rate and historical_rate is not None else None
            ),
            "net_income_per_hour": (
                round(net_income_per_hour, 2)
                if net_income_per_hour is not None else None
            ),
            "economic_profit_per_hour": (
                round(economic_profit_per_hour, 2) if economic_profit_per_hour is not None else None
            ),
            "historical_net_income_per_hour": (
                round(
                    historical_total["income"] / historical_total["hours"], 2
                )
                if historical_total["hours"] > 0 else None
            ),
            "horizons": _horizon_scores(score, now, "courier", factors),
        })

    # Одна-две смены не должны скрывать остальные районы: дополняем список
    # стартовой оценкой по плотности заведений (ТЗ, п. 8.2).
    if len(items) < BLEND_MIN_DISTRICTS:
        known = {item["district"] for item in items}
        items.extend(_baseline_items(factors, now, skip=known))
    items.sort(
        key=lambda item: (
            item.get("method") == "poi_baseline",
            -item.get("ranking_horizons", {}).get("60", item["score"]),
            -item["confidence"],
            -item.get("score_base", item["score"]),
            item["district"],
        )
    )
    total_shifts = sum(item["sample_count"] for item in items)
    blend_suffix = (
        " Районы без ваших смен отмечены как стартовая оценка по заведениям."
        if any(item.get("method") == "poi_baseline" for item in items)
        else ""
    )
    transport_name = {
        "foot": "пешком",
        "bicycle": "велосипед",
        "scooter": "самокат",
        "motorcycle": "мотоцикл",
        "car": "автомобиль",
    }.get(selected_vehicle, selected_vehicle)
    transport_suffix = (
        f" Учтены смены на транспорте «{transport_name}»."
        if transport_basis == "matched" and transport_name
        else " В части истории транспорт не указан, поэтому эти смены нельзя разделить по типу."
        if transport_basis == "unspecified"
        else " В истории нет смен на выбранном транспорте."
        if transport_basis == "unavailable"
        else ""
    )
    time_suffix = (
        " Для рейтинга учтены смены, начатые в похожие день недели и час."
        if time_match_supported
        else " Для сравнения времени начала смен пока недостаточно наблюдений; "
        "использована вся доступная история."
    )
    weather_suffix = (
        f" Погода на горизонте часа: {weather_label}."
        if weather_label
        else " Погода сейчас недоступна."
    )
    metric_note = (
        "При достаточной истории рейтинг основан на заказах в час; чистый "
        "доход в час показан отдельно."
        if use_order_rate
        else "Пока нет достаточной истории с указанным числом заказов; рейтинг "
        "временно основан на чистом доходе в час. Указывай число заказов в смене."
    )
    blended = any(item.get("method") == "poi_baseline" for item in items)
    return {
        "work_type": "courier",
        "title": (
            "Ваши районы и стартовая оценка"
            if blended
            else "Районы по вашей истории смен"
        ),
        "horizon_minutes": None,
        "horizon_supported": time_match_supported,
        "transport_basis": transport_basis,
        "transport_type": selected_vehicle or None,
        "status": "available" if total_shifts >= 3 else "limited",
        "note": (
            f"Балл сравнивает районы по данным смен за последние 90 дней. {metric_note} "
            "Динамика сравнивает последние 45 дней с предыдущими 45. "
            "При редких сменах рейтинг сглаживается по доступной личной истории, "
            "а фактический показатель остаётся отдельно. "
            "Уверенность показывает достаточность данных, не вероятность. "
            "Чистый доход показан отдельно от прибыли с учётом амортизации. "
            "Учтены погода и сообщения курьеров об обстановке."
            + transport_suffix + time_suffix + weather_suffix + blend_suffix
            + _traffic_suffix(factors)
        ),
        "empty_message": "Нет сохранённых смен с районом и часами работы.",
        "hints": _courier_hints(inputs),
        "after_delivery_candidates": [
            _nearby_candidate(item) for item in items
            if item.get("method") != "poi_baseline"
            and int(item.get("effective_sample_count") or 0) >= 3
            and int(item.get("confidence") or 0) >= 50
        ],
        "items": items[:7],
    }


def build_forecast(
    work_type: str,
    inputs: dict,
    now: datetime | None = None,
    factors: dict | None = None,
) -> dict:
    """Build a transparent, first-stage forecast from available app data.

    `factors` — внешние данные (погода, плотность заведений). Если их нет,
    оценка считается ровно как раньше: без погоды и без стартовой базы.
    """
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    generated_at = _parse_timestamp(now) if now is not None else config.get_moscow_time()
    if generated_at is None:
        raise ValueError("Invalid forecast timestamp")
    factors = factors or {}
    result = (
        _taxi_forecast(inputs, generated_at, factors)
        if work_type == "taxi"
        else _courier_forecast(inputs, generated_at, factors)
    )
    result["generated_at"] = generated_at.isoformat(timespec="minutes")
    result["weather"] = factors.get("weather")
    if work_type == "courier":
        result["transport_context"] = _courier_mode_context(
            result.get("transport_type") or inputs.get("vehicle_type") or "",
            factors.get("weather"),
        )
        result["pickup_delay_signals"] = _pickup_delay_signals(
            factors, generated_at
        )
    result["horizons_minutes"] = list(HORIZONS)
    result["factors"] = {
        "weather": bool(factors.get("weather")),
        "poi_density": bool(factors.get("poi_density")),
        "airports": bool(factors.get("airports")),
        "events": bool(factors.get("events")),
        "traffic": bool(factors.get("traffic")),
        "reports": bool(factors.get("reports")),
    }
    return result
