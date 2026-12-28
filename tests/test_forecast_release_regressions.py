"""Synthetic regression scenarios for forecast quality (no real user or live data)."""
import os
import math
import unittest
from datetime import datetime, timedelta, timezone

os.environ.setdefault("BOT_TOKEN", "test-bot-token")
import airports
import config
from demand_forecasting import build_forecast

NOW = datetime(2026, 12, 23, 12, 0)
A = "Арбат"
B = "Тверской"

def report(value, minutes=5, uid=1, district=A):
    return {"district": district, "user_id": uid, "coefficient": value,
            "timestamp": (NOW-timedelta(minutes=minutes)).isoformat()}

def shift(district, rate, day=1, hours=4, **extra):
    return {"district": district, "gross_income": rate*hours,
            "hours_worked": hours, "timestamp": (NOW-timedelta(days=day)).isoformat(), **extra}

class ForecastReleaseRegressions(unittest.TestCase):
    def test_repeated_reports_from_one_driver_cannot_dominate(self):
        clean = [report(5, 5, 1), report(1.5, 5, 2), report(1.7, 5, 3)]
        spam = clean + [report(5, 6+i, 1) for i in range(20)]
        first = build_forecast("taxi", {"reports":clean},NOW)["items"][0]
        repeated = build_forecast("taxi", {"reports":spam},NOW)["items"][0]
        self.assertEqual(first["current_coefficient"], repeated["current_coefficient"])
        self.assertEqual(first["confidence"], repeated["confidence"])
        self.assertEqual(repeated["recent_samples"], 3)

    def test_recent_measurements_outweigh_old_measurements(self):
        result = build_forecast("taxi",{"reports":[report(1,5,1),report(5,115,2)]},NOW)["items"][0]
        self.assertLess(result["current_coefficient"], 2.0)
        fresh = build_forecast("taxi",{"reports":[report(2,5,1)]},NOW)["items"][0]
        old = build_forecast("taxi",{"reports":[report(2,115,1)]},NOW)["items"][0]
        self.assertLess(old["confidence"], fresh["confidence"])

    def test_history_requires_distinct_days_not_one_day_many_reports(self):
        reports=[report(5,7*24*60+i,i+1) for i in range(5)]
        result=build_forecast("taxi",{"reports":reports},NOW)
        self.assertEqual(result["items"],[])

    def test_negative_and_nonfinite_factors_cannot_crash_or_saturate(self):
        inputs={"reports":[report(2.0)]}
        plain=build_forecast("taxi",inputs,NOW)["items"][0]
        bad=build_forecast("taxi",inputs,NOW,{"weather":{"impact":float("nan")},
            "events":{A:float("inf")},"reports":{A:float("inf")}})["items"][0]
        self.assertEqual(plain["score"],bad["score"])

    def test_near_equal_courier_rates_have_near_equal_scores(self):
        data=[shift(d,r,day) for day in (1,2,3) for d,r in ((A,500),(B,501))]
        items={i["district"]:i for i in build_forecast("courier",{"shifts":data},NOW)["items"]}
        self.assertLessEqual(abs(items[A]["score"]-items[B]["score"]), 5)

    def test_courier_invalid_floats_do_not_poison_good_districts(self):
        data=[shift(A,200),shift(B,float("nan"))]
        items=build_forecast("courier",{"shifts":data},NOW)["items"]
        self.assertEqual([i["district"] for i in items],[A])

    def test_utc_airport_arrivals_are_correctly_counted_in_moscow(self):
        utc_now=NOW.replace(tzinfo=config.MOSCOW_TZ).astimezone(timezone.utc)
        arrivals=[{"airport":"SVO","time":(utc_now+timedelta(minutes=3*i)).isoformat()} for i in range(20)]
        self.assertEqual(airports.airport_pressure(arrivals,NOW)["SVO"],1.0)
        self.assertEqual(airports.airport_pressure(arrivals,utc_now)["SVO"],1.0)

    def test_horizon_jump_is_bounded(self):
        now=datetime(2026,12,23,5,30)
        row={"district":A,"user_id":1,"coefficient":2.0,"timestamp":now.isoformat()}
        item=build_forecast("taxi",{"reports":[row]},now)["items"][0]
        self.assertLessEqual(item["horizons"]["120"],round(item["score"]*1.25))

    def test_aware_now_and_moscow_wall_time_match(self):
        inputs={"reports":[report(2)]}
        first=build_forecast("taxi",inputs,NOW)["items"]
        second=build_forecast("taxi",inputs,NOW.replace(tzinfo=config.MOSCOW_TZ).astimezone(timezone.utc))["items"]
        self.assertEqual(first,second)

    def test_courier_economic_profit_is_separate_from_cash_income(self):
        data=[shift(A,500,day,hours=4,depreciation_cost=200) for day in (1,2,3)]
        item=build_forecast("courier",{"shifts":data},NOW)["items"][0]
        self.assertEqual(item["net_income_per_hour"],500)
        self.assertEqual(item["economic_profit_per_hour"],450)

    def test_archived_community_data_decays_and_expires(self):
        from unittest.mock import patch
        import external_factors
        snapshot={"date_to":"23.11.2026","district_hourly":{A:{"12":{"messages":5,"demand_score":1.0}}}}
        with patch.object(external_factors, "load_community_signals", return_value=snapshot):
            factors, details=external_factors.community_demand_impacts(NOW)
            stale,_=external_factors.community_demand_impacts(NOW+timedelta(days=31))
        self.assertGreater(factors[A],0)
        self.assertLess(factors[A],0.03)
        self.assertEqual(details[A]["age_days"],30)
        self.assertEqual(stale,{})

    def test_quality_evaluates_blended_prediction_and_equal_reporter_weights(self):
        import database
        import sqlite3
        import tempfile
        from pathlib import Path
        before=config.DB_PATH
        with tempfile.TemporaryDirectory() as d:
            config.DB_PATH=str(Path(d)/"synthetic.db")
            try:
                database.init_db()
                run=database.record_forecast_snapshot(123, "taxi", {"items":[{
                    "district":A,"score":50,"confidence":50,
                    "current_coefficient":3.0,"historical_coefficient":1.5,
                    "predicted_coefficient":2.0}]}, NOW)
                with sqlite3.connect(config.DB_PATH) as c:
                    timestamp=(NOW+timedelta(minutes=65)).isoformat(sep=" ")
                    for reporter,coeff in [(10,4.0)]*20+[(11,2.0)]:
                        c.execute("INSERT INTO coefficients(work_type, user_id,district,coefficient,timestamp) VALUES ('taxi', ?,?,?,?)",
                                  (reporter,A,coeff,timestamp))
                    metric=c.execute("SELECT predicted_metric FROM forecast_evaluations WHERE run_id=?",(run,)).fetchone()[0]
                self.assertEqual(metric,2.0)
                database.evaluate_forecast_snapshots(NOW+timedelta(hours=3))
                with sqlite3.connect(config.DB_PATH) as c:
                    observed,error=c.execute("SELECT observed_metric,absolute_error FROM forecast_evaluations WHERE run_id=?",(run,)).fetchone()
                self.assertEqual(observed,3.0)
                self.assertEqual(error,1.0)
            finally:
                config.DB_PATH=before

    def test_taxi_cold_start_shows_context_not_fabricated_coefficient(self):
        result=build_forecast("taxi",{"reports":[]},NOW,{"events":{A:0.10}})
        self.assertEqual(result["status"],"baseline")
        self.assertEqual(result["items"][0]["method"],"taxi_context_baseline")
        self.assertEqual(result["items"][0]["sample_count"],0)
        self.assertNotIn("predicted_coefficient",result["items"][0])
        self.assertNotIn("horizons",result["items"][0])
        self.assertEqual(result["after_delivery_candidates"],[])
        self.assertLess(result["items"][0]["confidence"],45)

    def test_taxi_nearby_candidates_include_reliable_districts_beyond_top_seven(self):
        districts = list(config.MOSCOW_DISTRICTS)[:8]
        reports = [report(4 - idx * 0.2, 1, uid, district)
                   for idx, district in enumerate(districts) for uid in (1, 2, 3)]
        result = build_forecast("taxi", {"reports": reports}, NOW)
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(result["items"]), 7)
        candidates = {item["district"]: item for item in result["after_delivery_candidates"]}
        self.assertEqual(set(candidates), set(districts))
        for item in result["items"]:
            self.assertEqual(candidates[item["district"]]["horizons"], item["horizons"])
            self.assertIsNot(candidates[item["district"]]["horizons"], item["horizons"])
        self.assertFalse(any("user_id" in item for item in candidates.values()))

    def test_context_and_weak_forecasts_do_not_send_demand_push(self):
        import notifications
        for status, method, confidence in (
            ("baseline", "taxi_context_baseline", 20),
            ("available", "poi_baseline", 25),
            ("available", "", 30),
            ("limited", "", 75),
        ):
            with self.subTest(status=status,method=method):
                self.assertIsNone(notifications.build_demand_message("taxi",{
                    "status":status, "items":[{"district":A,"score":90,"confidence":confidence,"method":method}]
                }))
