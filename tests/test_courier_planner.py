import os
import unittest
from datetime import datetime, timedelta, timezone

os.environ.setdefault("BOT_TOKEN", "test-bot-token")

from courier_planner import build_plan

NOW = datetime(2026, 12, 23, 11, 15)
PREFS = {"district": "Тверской", "vehicle_type": "bicycle", "start_hour": 8, "end_hour": 22}


def shift(day, hour, orders=9, net=900, duration=3):
    start = datetime(2026, 12, day, hour)
    return {
        "started_at": start.isoformat(), "timestamp": (start + timedelta(hours=duration)).isoformat(),
        "hours_worked": duration, "net_income": net, "orders_count_known": True, "orders_count": orders,
    }


class CourierPlanTests(unittest.TestCase):
    def test_cold_start_keeps_both_meal_windows_without_invented_rates(self):
        plan = build_plan(PREFS, [], NOW)
        self.assertEqual((plan["status"], plan["decision"], plan["confidence"]),
                         ("illustrative_profile", "plan", "low"))
        self.assertEqual(plan["windows"], [{"start_hour": 12, "end_hour": 15}, {"start_hour": 18, "end_hour": 21}])
        self.assertTrue(all(value is None for slot in plan["hours"] for value in slot["estimates"].values()))
        self.assertEqual(plan["nearest_window"], plan["windows"][0])

    def test_only_usable_hours_today_and_moscow_date_rollover(self):
        utc = datetime(2026, 12, 23, 21, 15, tzinfo=timezone.utc)
        today = build_plan(PREFS, [], utc)
        self.assertEqual(today["date"], "2026-12-24")
        self.assertEqual(build_plan(PREFS, [], utc, 1)["date"], "2026-12-25")
        late = build_plan(PREFS, [], NOW.replace(hour=21, minute=40))
        self.assertEqual(late["status"], "outside_availability")
        self.assertEqual(late["windows"], [])
        morning = build_plan(dict(PREFS, start_hour=8, end_hour=11), [], NOW.replace(hour=7))
        self.assertEqual(morning["status"], "no_example_in_availability")

    def test_no_recommendation_with_repeated_shifts_on_one_day_or_future_data(self):
        history = [shift(17, 11) for _ in range(6)] + [shift(24, 11)] + [shift(19, 11)]
        plan = build_plan(PREFS, history, NOW)
        self.assertEqual(plan["status"], "insufficient_history")
        slot = next(row for row in plan["hours"] if row["hour"] == 11)
        self.assertEqual(slot["sample_days"], 1)
        self.assertIsNone(slot["estimates"]["orders_per_hour"])
        self.assertIsNone(plan["nearest_window"])

    def test_groups_equal_peaks_and_limits_one_rare_outlier(self):
        rows = [shift(day, hour) for day in (10, 11, 14, 15, 16, 17, 18, 21) for hour in (12, 18)]
        rows.append(shift(22, 18, orders=66, net=25000))
        plan = build_plan(PREFS, rows, NOW)
        noon = next(row for row in plan["hours"] if row["hour"] == 12)
        evening = next(row for row in plan["hours"] if row["hour"] == 18)
        self.assertEqual((plan["status"], plan["metric"], plan["decision"]),
                         ("personal_history", "orders_per_hour", "now"))
        self.assertAlmostEqual(noon["estimates"]["orders_per_hour"]["value"], 3.0)
        self.assertLess(evening["estimates"]["orders_per_hour"]["value"], 3.2)
        self.assertLess(evening["estimates"]["net_income_per_hour"]["value"], 320)
        self.assertTrue(noon["is_peak"])
        self.assertTrue(evening["is_peak"])
        self.assertEqual(len(plan["windows"]), 2)

    def test_waits_for_later_starts_and_excludes_consistent_cash_losses(self):
        rows = [shift(day, 12, orders=20, net=-1500) for day in (10, 11, 14, 15, 16, 17)]
        rows += [shift(day, 18, orders=9, net=1200) for day in (10, 11, 14, 15, 16, 17)]
        plan = build_plan(PREFS, rows, NOW)
        self.assertEqual(plan["decision"], "wait")
        self.assertGreaterEqual(plan["nearest_window"]["start_hour"], 17)
        weekend = build_plan(PREFS, rows, NOW.replace(day=25), offset=1)
        self.assertEqual((weekend["date"], weekend["status"]), ("2026-12-26", "illustrative_profile"))

    def test_weather_matches_full_timestamp_does_not_change_metrics(self):
        weather = {"observed_at": "2026-12-23T08:00:00Z", "forecast": [
            {"valid_at": "2026-12-23T09:00:00Z", "text": "Снег"},
            {"valid_at": "2026-12-24T09:00:00Z", "text": "Ясно"},
        ]}
        today = build_plan(PREFS, [], NOW, weather=weather)
        tomorrow = build_plan(PREFS, [], NOW, 1, weather=weather)
        self.assertEqual(next(x["weather"] for x in today["hours"] if x["hour"] == 12), "Снег")
        self.assertEqual(next(x["weather"] for x in tomorrow["hours"] if x["hour"] == 12), "Ясно")
        plain = build_plan(PREFS, [], NOW)
        self.assertEqual(today["windows"], plain["windows"])
        stale = build_plan(PREFS, [], NOW + timedelta(hours=7), weather=weather)
        self.assertTrue(all(x["weather"] is None for x in stale["hours"]))


class TaxiPlanTests(unittest.TestCase):
    prefs = dict(PREFS, vehicle_type="car")

    def test_no_invented_taxi_peak_or_rate_from_empty_history(self):
        plan = build_plan(self.prefs, [], NOW, work_type="taxi")
        self.assertEqual((plan["status"], plan["decision"], plan["source"]),
                         ("insufficient_history", "none", "no_history"))
        self.assertFalse(plan["windows"])
        self.assertTrue(all(not slot["is_example"] and all(v is None for v in slot["estimates"].values())
                            for slot in plan["hours"]))

    def test_taxi_ranks_known_profit_not_rides_and_displays_wear_separately(self):
        weekdays = (10, 11, 14, 15, 16, 17)
        rows = [dict(shift(day, 12, 24, 600), economic_income=300) for day in weekdays]
        rows += [dict(shift(day, 18, 8, 2400), economic_income=1800) for day in weekdays]
        plan = build_plan(self.prefs, rows, NOW, work_type="taxi")
        self.assertEqual((plan["metric"], plan["decision"]), ("net_income_per_hour", "wait"))
        noon, evening = (next(s for s in plan["hours"] if s["hour"] == h) for h in (12,18))
        self.assertGreater(noon["estimates"]["orders_per_hour"]["value"], evening["estimates"]["orders_per_hour"]["value"])
        self.assertTrue(evening["is_peak"])
        self.assertFalse(noon["is_peak"])
        self.assertLess(evening["estimates"]["economic_income_per_hour"]["value"], evening["estimates"]["net_income_per_hour"]["value"])

    def test_unknown_expenses_never_rank_taxi_and_adjacent_slots_not_independent(self):
        weekdays = (10, 11, 14, 15, 16, 17)
        only_noon = [shift(day, 12, 8, 900) for day in weekdays]
        plan = build_plan(self.prefs, only_noon, NOW, work_type="taxi")
        self.assertIsNone(plan["metric"])
        self.assertTrue(any(s["estimates"]["net_income_per_hour"] for s in plan["hours"]))
        self.assertFalse(plan["windows"])
        unknown = [shift(day, hour, 15, None) for day in weekdays for hour in (12,18)]
        plan = build_plan(self.prefs, unknown, NOW, work_type="taxi")
        self.assertIsNone(plan["metric"])
        self.assertTrue(any(s["estimates"]["orders_per_hour"] for s in plan["hours"]))
        self.assertTrue(all(s["estimates"]["net_income_per_hour"] is None for s in plan["hours"]))
        self.assertFalse(plan["windows"])
