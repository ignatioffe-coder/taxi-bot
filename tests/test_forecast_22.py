import os
import unittest
from datetime import datetime, timedelta
os.environ.setdefault("BOT_TOKEN","test-bot-token")
from demand_forecasting import build_forecast

NOW=datetime(2026,12,23,12,0)
A="Арбат"; B="Тверской"; C="Басманный"

def report(value=3):
    return {"district":A,"user_id":1,"coefficient":value,"timestamp":NOW.isoformat()}

def shift(district,rate,hours,days):
    return {"district":district,"gross_income":rate*hours,"hours_worked":hours,
            "timestamp":(NOW-timedelta(days=days)).isoformat(),"vehicle_type":"bicycle"}

class Forecast22Tests(unittest.TestCase):
    def test_poi_saturation_keeps_raw_order_and_equal_input_is_deterministic(self):
        from external_factors import load_poi_density

        real = load_poi_density()
        for rows in (real, dict(reversed(list(real.items())))):
            forecast = build_forecast("courier", {}, NOW, {
                "poi_density": rows, "poi_snapshot_date": "2026-11-12", "weather": {"impact": 0.10},
            })
            first, second = forecast["items"][:2]
            self.assertEqual((first["district"], second["district"]), ("Тверской", "Замоскворечье"))
            self.assertEqual((first["score"], second["score"]), (100, 100))
            self.assertEqual(first["poi_snapshot_date"], "2026-11-12")
            self.assertEqual(first["sample_count"], 0)
            for minutes in ("30", "60", "120"):
                self.assertGreater(first["ranking_horizons"][minutes], second["ranking_horizons"][minutes])
        equal = {B: {"food": 150}, A: {"food": 150}}
        for rows in (equal, dict(reversed(list(equal.items())))):
            forecast = build_forecast("courier", {}, NOW, {"poi_density": rows})
            self.assertEqual([item["district"] for item in forecast["items"]], [A, B])
            self.assertEqual(forecast["items"][0]["ranking_horizons"], forecast["items"][1]["ranking_horizons"])

    def test_courier_history_remains_ahead_of_poi_and_taxi_keeps_horizons(self):
        factors = {"poi_density": {B: {"food": 1000}}, "weather": {"impact": 0.10}}
        courier = build_forecast("courier", {"shifts": [shift(A, 100, 4, 1)]}, NOW, factors)
        self.assertEqual(courier["items"][0]["district"], A)
        self.assertEqual(courier["items"][1]["method"], "poi_baseline")
        taxi = build_forecast("taxi", {"reports": [report()]}, NOW, factors)
        self.assertNotEqual(taxi["items"][0].get("method"), "poi_baseline")
        self.assertEqual(set(taxi["items"][0]["horizons"]), {"30", "60", "120"})
        self.assertEqual(taxi["items"][0]["horizons"]["60"], taxi["items"][0]["score"])

    def test_future_snow_applies_to_hour_not_just_current_conditions(self):
        dry={"weather":{"impact":0,"observed_at":NOW.isoformat(),"forecast":[
             {"valid_at":(NOW+timedelta(hours=i)).isoformat(),"impact":0} for i in (1,2)]}}
        change={"weather":{"impact":0,"observed_at":NOW.isoformat(),"forecast":[
             {"valid_at":(NOW+timedelta(hours=1)).isoformat(),"impact":1,"text":"Снег"},
             {"valid_at":(NOW+timedelta(hours=2)).isoformat(),"impact":0,"text":"Ясно"}]}}
        a=build_forecast("taxi",{"reports":[report()]},NOW,dry)["items"][0]
        b=build_forecast("taxi",{"reports":[report()]},NOW,change)["items"][0]
        self.assertGreater(b["score"],a["score"])
        self.assertGreater(b["horizons"]["60"],b["horizons"]["30"])
        self.assertGreater(b["horizons"]["60"],b["horizons"]["120"])

    def test_stale_weather_is_not_treated_as_current(self):
        old={"weather":{"impact":1,"observed_at":(NOW-timedelta(days=1)).isoformat(),
             "forecast":[{"valid_at":(NOW-timedelta(days=1)+timedelta(hours=1)).isoformat(),"impact":1}]}}
        base=build_forecast("taxi",{"reports":[report()]},NOW)["items"][0]
        result=build_forecast("taxi",{"reports":[report()]},NOW,old)["items"][0]
        self.assertEqual(base["score"], result["score"])

    def test_one_short_outlier_does_not_beat_established_history(self):
        stable=[shift(d,rate,5,day) for d,rate in ((A,500),(B,450)) for day in range(1,6)]
        anomaly=shift(C,5000,0.1,1)
        result=build_forecast("courier",{"shifts":stable+[anomaly],"vehicle_type":"bicycle"},NOW)
        items={i["district"]:i for i in result["items"] if i["sample_count"]}
        self.assertGreater(items[A]["score"],items[C]["score"])
        self.assertEqual(items[C]["net_income_per_hour"],5000)
        self.assertLess(items[C]["ranking_rate"],5000)

    def test_recent_single_shift_does_not_erase_historical_base(self):
        histories=[shift(A,400,5,day) for day in (50,60,70,80)]
        histories.append(shift(A,1500,1,1))
        result=build_forecast("courier",{"shifts":histories,"vehicle_type":"bicycle"},NOW)["items"][0]
        self.assertEqual(result["net_income_per_hour"],1500)
        self.assertLess(result["ranking_rate"],900)

    def test_courier_quality_records_stabilized_forecast_not_raw_rate(self):
        import database, config, sqlite3, tempfile
        from pathlib import Path
        orig=config.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            config.DB_PATH=str(Path(tmp)/"synthetic.db")
            try:
                database.init_db()
                run=database.record_forecast_snapshot(101,"courier",{"items":[{
                    "district":A,"score":50,"confidence":30,"metric_type":"net_income_per_hour",
                    "net_income_per_hour":1500,"ranking_rate":450}]},NOW)
                with sqlite3.connect(config.DB_PATH) as conn:
                    result=conn.execute("SELECT predicted_metric FROM forecast_evaluations WHERE run_id=?",(run,)).fetchone()
                self.assertEqual(result[0],450)
            finally:
                config.DB_PATH=orig

    def test_walk_forward_taxi_does_not_see_future_labels(self):
        from tools.forecast_backtest import backtest_taxi
        data=[
            {"district":A,"user_id":"anon1","coefficient":1.0,"timestamp":"2026-12-23T09:00:00+03:00"},
            {"district":A,"user_id":"anon2","coefficient":5.0,"timestamp":"2026-12-23T10:00:00+03:00"},
        ]
        result=backtest_taxi(data)
        self.assertEqual(result["paired"],1)
        self.assertEqual(result["model_mae_paired"],4.0)
        self.assertEqual(result["baseline_mae_paired"],4.0)

    def test_walk_forward_courier_requires_record_available_before_target(self):
        from tools.forecast_backtest import backtest_courier
        data=[
            {"district":A,"user_key":"anon","vehicle_type":"bicycle","started_at":"2026-12-20T09:00:00",
             "timestamp":"2026-12-20T13:00:00","hours_worked":4,"gross_income":1600},
            {"district":A,"user_key":"anon","vehicle_type":"bicycle","started_at":"2026-12-21T09:00:00",
             "timestamp":"2026-12-23T13:00:00","hours_worked":4,"gross_income":40000},
            {"district":A,"user_key":"anon","vehicle_type":"bicycle","started_at":"2026-12-22T09:00:00",
             "timestamp":"2026-12-22T13:00:00","hours_worked":4,"gross_income":2000},
        ]
        result=backtest_courier(data)["net_income_per_hour"]
        self.assertEqual(result["paired"],2)
        # 2nd shift error 9600; 3rd error 100; the late saved anomalous
        # 2nd shift must not contaminate the third shift's forecast.
        self.assertEqual(result["model_mae_paired"],4850.0)
        self.assertEqual(result["baseline_mae_paired"],4850.0)


    def test_walk_forward_unknown_cost_excludes_cash_target_but_keeps_order_target(self):
        from tools.forecast_backtest import backtest_courier

        common = {"district": A, "user_key": "synthetic", "vehicle_type": "bicycle",
                  "hours_worked": 4, "orders_count": 8, "orders_count_known": True}
        known = dict(common, started_at="2026-12-20T09:00:00", timestamp="2026-12-20T13:00:00",
                     gross_income=1600, cash_expenses_known=True)
        unknown = dict(common, started_at="2026-12-21T09:00:00", timestamp="2026-12-21T13:00:00",
                       gross_income=20000, cash_expenses_known=False)
        later = dict(common, started_at="2026-12-22T09:00:00", timestamp="2026-12-22T13:00:00",
                     gross_income=2000, cash_expenses_known=True)
        for flag in (False, None):
            with self.subTest(cash_expenses_known=flag):
                result = backtest_courier([known, dict(unknown, cash_expenses_known=flag), later])
                self.assertEqual(result["net_income_per_hour"]["observed"], 2)
                self.assertEqual(result["net_income_per_hour"]["model_mae_paired"], 100)
                self.assertEqual(result["net_income_per_hour"]["baseline_mae_paired"], 100)
                self.assertEqual(result["orders_per_hour"]["observed"], 3)
