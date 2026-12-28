import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "test-bot-token")

import config
import database

NOW = datetime(2026, 1, 7, 18, 0)
STAMP = "2026-01-07 12:00:00"


class AdminQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_db = config.DB_PATH
        cls.db_path = Path(__file__).resolve().parent / "_quality_test.db"
        cls.db_path.unlink(missing_ok=True)
        config.DB_PATH = str(cls.db_path)
        database.init_db()

    @classmethod
    def tearDownClass(cls):
        config.DB_PATH = cls.original_db
        cls.db_path.unlink(missing_ok=True)

    def setUp(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM forecast_evaluations")
            conn.execute("DELETE FROM forecast_runs")
            conn.execute("DELETE FROM coefficients")
            conn.execute("DELETE FROM work_shifts")
            conn.execute("DELETE FROM user_activity_days")
            conn.execute("DELETE FROM users")

    def _seed_forecasts(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute(
                """
                INSERT INTO forecast_runs
                    (user_id, work_type, generated_at, horizon_minutes, status)
                VALUES (1, 'taxi', ?, 60, 'evaluated')
                """,
                (STAMP,),
            )
            run_id = conn.execute("SELECT id FROM forecast_runs").fetchone()[0]
            for district, error in (("Арбат", 0.4), ("Тверской", 0.1)):
                conn.execute(
                    """
                    INSERT INTO forecast_evaluations
                        (run_id, district, predicted_score, confidence, metric_type,
                         predicted_metric, observed_metric, absolute_error,
                         status, evaluated_at)
                    VALUES (?, ?, 50, 40, 'coefficient', 2.0, ?, ?, 'evaluated', ?)
                    """,
                    (run_id, district, 2.0 + error, error, STAMP),
                )
            # Нерассчитанный прогноз не должен попадать в выборку
            conn.execute(
                """
                INSERT INTO forecast_evaluations
                    (run_id, district, predicted_score, confidence, metric_type,
                     predicted_metric, status)
                VALUES (?, 'Сокольники', 30, 20, 'coefficient', 1.5, 'pending')
                """,
                (run_id,),
            )

    def test_quality_by_district_sorts_worst_first(self):
        self._seed_forecasts()
        rows = database.get_forecast_quality_by_district("taxi")
        self.assertEqual([row["district"] for row in rows], ["Арбат", "Тверской"])
        self.assertEqual(rows[0]["mean_absolute_error"], 0.4)
        self.assertEqual(rows[0]["evaluated"], 1)

    def test_quality_by_district_respects_work_type(self):
        self._seed_forecasts()
        self.assertEqual(database.get_forecast_quality_by_district("courier"), [])

    def test_quality_rejects_unknown_work_type(self):
        with self.assertRaises(ValueError):
            database.get_forecast_quality_by_district("bike")

    def test_quality_trend_compares_recent_and_previous_30_day_periods(self):
        self._seed_forecasts()
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute(
                """
                INSERT INTO forecast_runs
                    (user_id, work_type, generated_at, horizon_minutes, status)
                VALUES (1, 'taxi', '2025-12-01 12:00:00', 60, 'evaluated')
                """
            )
            previous_run_id = conn.execute(
                """
                SELECT id FROM forecast_runs
                WHERE generated_at = '2025-12-01 12:00:00'
                """
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO forecast_evaluations
                    (run_id, district, predicted_score, confidence, metric_type,
                     predicted_metric, observed_metric, absolute_error,
                     status, evaluated_at)
                VALUES (?, 'Арбат', 50, 40, 'coefficient', 2.0, 2.2, 0.2,
                        'evaluated', '2025-12-01 13:00:00')
                """,
                (previous_run_id,),
            )

        trend = database.get_forecast_quality_trend(now=NOW)
        taxi = trend["taxi"]["coefficient"]
        self.assertEqual(taxi["recent_evaluated"], 2)
        self.assertEqual(taxi["previous_evaluated"], 1)
        self.assertEqual(taxi["recent_mean_absolute_error"], 0.25)
        self.assertEqual(taxi["previous_mean_absolute_error"], 0.2)
        self.assertEqual(taxi["change_percent"], 25)

    def test_quality_trend_returns_null_for_metrics_without_evaluations(self):
        trend = database.get_forecast_quality_trend(now=NOW)
        self.assertIsNone(trend["taxi"]["coefficient"])
        self.assertIsNone(trend["courier"]["net_income_per_hour"])
        self.assertIsNone(trend["courier"]["orders_per_hour"])

    def test_coverage_counts_only_districts_with_data(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.executemany(
                """
                INSERT INTO coefficients (work_type, user_id, district, coefficient, timestamp)
                VALUES ('taxi', 1, ?, 2.0, ?)
                """,
                [("Арбат", STAMP), ("Тверской", STAMP), ("Арбат", STAMP)],
            )
        coverage = database.get_district_coverage("taxi", now=NOW)
        self.assertEqual(coverage["total"], len(config.MOSCOW_DISTRICTS))
        self.assertEqual(coverage["covered"], 2)
        self.assertGreater(coverage["share"], 0)
        self.assertEqual(
            set(coverage["districts_without_recent_data"]),
            set(config.MOSCOW_DISTRICTS) - {"Арбат", "Тверской"},
        )

    def test_coverage_ignores_old_data(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute(
                """
                INSERT INTO coefficients (work_type, user_id, district, coefficient, timestamp)
                VALUES ('taxi', 1, 'Арбат', 2.0, '2025-01-01 12:00:00')
                """
            )
        self.assertEqual(database.get_district_coverage("taxi", now=NOW)["covered"], 0)

    def test_coverage_for_courier_requires_hours(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.executemany(
                """
                INSERT INTO work_shifts
                    (user_id, work_type, district, hours_worked, timestamp, orders_count_known)
                VALUES (1, 'courier', ?, ?, ?, ?)
                """,
                [("Арбат", 4, STAMP, 1), ("Тверской", 0, STAMP, 1), ("Раменки", 3, STAMP, 0)],
            )
        coverage = database.get_district_coverage("courier", now=NOW)
        self.assertEqual(coverage["covered"], 1)
        self.assertEqual(
            set(coverage["districts_without_recent_data"]),
            set(config.MOSCOW_DISTRICTS) - {"Арбат"},
        )

    def test_admin_summary_includes_quality_blocks(self):
        self._seed_forecasts()
        summary = database.get_admin_summary(now=int(NOW.timestamp()))
        self.assertIn("district_coverage", summary)
        self.assertIn("forecast_quality_trend", summary)
        self.assertIn("forecast_quality_by_district", summary)
        self.assertEqual(
            summary["forecast_quality_by_district"]["taxi"][0]["district"], "Арбат"
        )

    def test_retention_uses_mature_post_tracking_cohorts(self):
        tracking_started_at = "2025-11-30 00:00:00"
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute(
                """
                UPDATE app_settings SET setting_value = ?
                WHERE setting_key = 'retention_tracking_started_at'
                """,
                (tracking_started_at,),
            )
            conn.executemany(
                "INSERT INTO users (user_id, joined_at) VALUES (?, ?)",
                [
                    (1, "2025-12-29 12:00:00"),
                    (2, "2025-12-30 12:00:00"),
                    (3, "2025-12-01 12:00:00"),
                    (4, "2025-11-29 12:00:00"),
                    (5, "2025-12-31 12:00:00"),
                ],
            )
            conn.executemany(
                """
                INSERT INTO user_activity_days (user_id, activity_date)
                VALUES (?, ?)
                """,
                [(1, "2026-01-05"), (3, "2025-12-31"), (4, "2025-12-06")],
            )

        now = int(datetime(2026, 1, 7, 18, tzinfo=timezone.utc).timestamp())
        retention = database.get_user_retention_summary(now=now)
        self.assertEqual(retention["day_7"]["cohort_users"], 3)
        self.assertEqual(retention["day_7"]["retained_users"], 1)
        self.assertEqual(retention["day_7"]["rate_percent"], 33.3)
        self.assertEqual(retention["day_30"]["cohort_users"], 1)
        self.assertEqual(retention["day_30"]["retained_users"], 1)
        self.assertEqual(retention["day_30"]["rate_percent"], 100)

    def test_retention_is_unavailable_without_a_mature_cohort(self):
        now = int(datetime(2026, 1, 7, 18, tzinfo=timezone.utc).timestamp())
        retention = database.get_user_retention_summary(now=now)
        self.assertIsNone(retention["day_7"]["rate_percent"])
        self.assertIsNone(retention["day_30"]["rate_percent"])

    def test_add_user_records_one_activity_per_day_and_exports_it(self):
        database.add_user(42, "driver", "Test", "User")
        database.add_user(42, "driver", "Test", "User")
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            activity_count = conn.execute(
                "SELECT COUNT(*) FROM user_activity_days WHERE user_id = 42"
            ).fetchone()[0]
        self.assertEqual(activity_count, 1)
        self.assertEqual(len(database.export_user_data(42)["activity_days"]), 1)

        database.delete_user_data(42)
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            remaining_activity = conn.execute(
                "SELECT COUNT(*) FROM user_activity_days WHERE user_id = 42"
            ).fetchone()[0]
        self.assertEqual(remaining_activity, 0)


if __name__ == "__main__":
    unittest.main()
