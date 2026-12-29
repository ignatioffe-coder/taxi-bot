import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import time
import unittest
import asyncio
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import urlencode

os.environ.setdefault("BOT_TOKEN", "test-bot-token")

import config
import courier_bonus
import subscriptions
import screenshot_orders
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from mini_app import create_app, validate_init_data


def signed_init_data(user: dict, bot_token: str, auth_date: int) -> str:
    values = {
        "auth_date": str(auth_date),
        "user": json.dumps(user, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()
    return urlencode(values)


class TelegramInitDataTests(unittest.TestCase):
    def test_accepts_valid_data(self):
        user = {"id": 123, "first_name": "Driver"}
        init_data = signed_init_data(user, "test-bot-token", int(time.time()))
        self.assertEqual(validate_init_data(init_data, "test-bot-token")["id"], 123)

    def test_rejects_bad_signature_and_expired_data(self):
        now = int(time.time())
        init_data = signed_init_data({"id": 123}, "test-bot-token", now)
        with self.assertRaises(web.HTTPUnauthorized):
            validate_init_data(init_data, "wrong-token", now=now)

        expired = signed_init_data(
            {"id": 123}, "test-bot-token", now - 24 * 60 * 60 - 1
        )
        with self.assertRaises(web.HTTPUnauthorized):
            validate_init_data(expired, "test-bot-token", now=now)


class ScreenshotOrderParserTests(unittest.TestCase):
    def test_parses_top_screen_financial_fields(self):
        parsed = screenshot_orders.parse_order_text(
            """
            Адрес отправления: ул. Ленина, 10
            Адрес назначения: ул. Садовая, 5
            Платная доставка: 119 ₽
            Оплата за заказ: 111 ₽
            Стоимость заказа: 92,50 ₽
            Доплата 20%: 18,50 ₽
            Расстояние: 1 км
            Вес: 0,3 кг
            """
        )
        self.assertEqual(parsed["gross_payment_amount_kopeks"], 11100)
        self.assertEqual(parsed["paid_delivery_kopeks"], 11900)
        self.assertEqual(parsed["base_cost_kopeks"], 9250)
        self.assertEqual(parsed["unidentified_bonus_percent"], 20.0)
        self.assertEqual(parsed["unidentified_bonus_amount_kopeks"], 1850)
        self.assertIsNone(parsed["base_level_bonus_amount_kopeks"])
        self.assertEqual(parsed["high_demand_bonus_amount_kopeks"], None)
        self.assertEqual(parsed["distance_km"], 1.0)
        self.assertEqual(parsed["weight_kg"], 0.3)

    def test_separates_named_bonus_types_and_completed_status(self):
        parsed = screenshot_orders.parse_order_text(
            """
            Номер заказа: ABC-12345
            Статус: Завершён
            Оплата за заказ: 141 ₽
            Стоимость заказа: 92,50 ₽
            Базовая доплата по уровню 20%: 18,50 ₽
            Доплата за повышенный спрос 30%: 30 ₽
            Начало: 19.12.2026 в 10:15
            Завершение: 19.12.2026 в 10:45
            """
        )
        self.assertEqual(parsed["external_order_number"], "ABC-12345")
        self.assertEqual(parsed["status"], "completed")
        self.assertEqual(parsed["base_level_bonus_percent"], 20.0)
        self.assertEqual(parsed["base_level_bonus_amount_kopeks"], 1850)
        self.assertEqual(parsed["high_demand_bonus_percent"], 30.0)
        self.assertEqual(parsed["high_demand_bonus_amount_kopeks"], 3000)
        self.assertEqual(parsed["total_bonus_amount_kopeks"], 4850)
        self.assertIsNone(parsed["user_level_at_order"])
        self.assertEqual(parsed["started_at"], "2026-12-19 10:15:00")
        self.assertEqual(parsed["completed_at"], "2026-12-19 10:45:00")

    def test_address_labels_never_generate_pickup_or_persist_raw_ocr(self):
        for text in (
            "Откуда: TEST-PRIVATE-PICKUP\nКуда: TEST-RECIPIENT",
            "Куда\nTEST-RECIPIENT\nОткуда\nTEST-PRIVATE-PICKUP",
            "Откуда\nКуда: TEST-RECIPIENT",
            "TEST-PRIVATE-PICKUP\nTEST-RECIPIENT",
        ):
            with self.subTest(text=text):
                parsed = screenshot_orders.parse_order_text(text + "\nОплата за заказ: 300 ₽")
                self.assertEqual(parsed["gross_payment_amount_kopeks"], 30000)
                self.assertFalse({"origin_address", "destination_address", "ocr_text"} & parsed.keys())
                observation = courier_bonus.snapshot([text], parsed)
                self.assertIsNone(observation["district"])
                self.assertIsNone(observation["district_source"])
                self.assertNotIn("TEST-", json.dumps(observation))

    def test_ocr_processing_error_never_returns_exception_text(self):
        with patch.object(screenshot_orders, "pytesseract", object()), patch.object(
            screenshot_orders, "prepare_image", side_effect=ValueError("TEST-PRIVATE-RECIPIENT")
        ):
            result = screenshot_orders.run_ocr(b"synthetic")
        self.assertFalse(result["available"])
        self.assertEqual(result["text"], "")
        self.assertNotIn("TEST-", json.dumps(result))

    def test_parses_real_first_screenshot_layout(self):
        parsed = screenshot_orders.parse_order_text(
            """
            Откуда
            TEST-PRIVATE-PICKUP, 6
            Куда
            TEST-PRIVATE-RECIPIENT, 13к2
            Платная доставка
            119,00 ₽
            Оплата за заказ
            111,00 ₽
            Стоимость заказа
            92,50 ₽
            Доплата 20%
            18,50 ₽
            Расстояние
            1 км
            Вес
            0,3 кг
            Статус
            Завершён
            """
        )
        self.assertFalse({"origin_address", "destination_address", "ocr_text"} & parsed.keys())
        self.assertEqual(parsed["paid_delivery_kopeks"], 11900)
        self.assertEqual(parsed["gross_payment_amount_kopeks"], 11100)
        self.assertEqual(parsed["base_cost_kopeks"], 9250)
        self.assertEqual(parsed["unidentified_bonus_percent"], 20.0)
        self.assertEqual(parsed["unidentified_bonus_amount_kopeks"], 1850)
        self.assertIsNone(parsed["base_level_bonus_amount_kopeks"])
        self.assertIsNone(parsed["high_demand_bonus_amount_kopeks"])
        self.assertEqual(parsed["distance_km"], 1.0)
        self.assertEqual(parsed["weight_kg"], 0.3)
        self.assertEqual(parsed["status"], "completed")

    def test_parses_real_second_screenshot_layout(self):
        parsed = screenshot_orders.parse_order_text(
            """
            Оплата за заказ
            111,00 ₽
            Стоимость заказа
            92,50 ₽
            Доплата 20%
            18,50 ₽
            Расстояние
            1 км
            Вес
            0,3 кг
            Статус
            Завершён
            Номер заказа
            261220-3525622
            Начало
            2026.12.20 21:58
            Завершение
            2026.12.20 22:19
            """
        )
        self.assertEqual(parsed["external_order_number"], "261220-3525622")
        self.assertEqual(parsed["started_at"], "2026-12-20 21:58:00")
        self.assertEqual(parsed["completed_at"], "2026-12-20 22:19:00")
        self.assertEqual(parsed["gross_payment_amount_kopeks"], 11100)
        self.assertEqual(parsed["unidentified_bonus_percent"], 20.0)
        self.assertEqual(parsed["unidentified_bonus_amount_kopeks"], 1850)

    def test_splits_total_bonus_using_profile_base_level(self):
        expected_levels = {
            "bronze": (10, "Бронза"),
            "silver": (15, "Серебро"),
            "gold": (20, "Золото"),
            "platinum": (25, "Платинум"),
        }
        for level_key, (base_percent, level_title) in expected_levels.items():
            with self.subTest(level=level_key):
                parsed = screenshot_orders.classify_bonus_for_profile(
                    screenshot_orders.parse_order_text(
                        "Стоимость заказа: 100 ₽\nДоплата 25%: 25 ₽"
                    ),
                    level_key,
                )
                self.assertEqual(parsed["base_level_bonus_percent"], base_percent)
                self.assertEqual(
                    parsed["high_demand_bonus_percent"],
                    25 - base_percent,
                )
                self.assertEqual(
                    parsed["base_level_bonus_amount_kopeks"],
                    base_percent * 100,
                )
                self.assertEqual(
                    parsed["high_demand_bonus_amount_kopeks"],
                    (25 - base_percent) * 100,
                )
                self.assertEqual(parsed["user_level_at_order"], level_title)
                self.assertIsNone(parsed["unidentified_bonus_amount_kopeks"])

    def test_unknown_level_and_explicit_demand_are_not_misclassified(self):
        unknown = screenshot_orders.classify_bonus_for_profile(
            screenshot_orders.parse_order_text(
                "Оплата за заказ: 100 ₽\nДоплата 25%: 25 ₽"
            ),
            "",
        )
        self.assertEqual(unknown["unidentified_bonus_percent"], 25)
        self.assertIsNone(unknown["base_level_bonus_percent"])

        under_base = screenshot_orders.classify_bonus_for_profile(
            screenshot_orders.parse_order_text(
                "Оплата за заказ: 100 ₽\nДоплата 15%: 15 ₽"
            ),
            "gold",
        )
        self.assertEqual(under_base["unidentified_bonus_percent"], 15)
        self.assertEqual(under_base["user_level_at_order"], "Золото")
        self.assertIsNone(under_base["high_demand_bonus_percent"])

        demand = screenshot_orders.parse_order_text(
            "Оплата за заказ: 100 ₽\nДоплата за повышенный спрос 20%: 10 ₽"
        )
        self.assertIsNone(demand["base_level_bonus_percent"])
        self.assertEqual(demand["high_demand_bonus_percent"], 20.0)

    def test_merges_two_screens_without_double_counting_overlapping_bonus(self):
        top = screenshot_orders.parse_order_text(
            """
            Откуда
            улица Ленина, 10
            Оплата за заказ: 111 ₽
            Стоимость заказа: 92,50 ₽
            Доплата 20%: 18,50 ₽
            """
        )
        bottom = screenshot_orders.parse_order_text(
            """
            Оплата за заказ: 111 ₽
            Стоимость заказа: 92,50 ₽
            Доплата 20%: 18,50 ₽
            Номер заказа: TEST-100
            Начало: 2026.12.20 10:00
            Завершение: 2026.12.20 10:15
            """
        )
        merged = screenshot_orders.classify_bonus_for_profile(
            screenshot_orders.merge_order_parses([top, bottom]),
            "bronze",
        )
        self.assertFalse({"origin_address", "destination_address", "ocr_text"} & merged.keys())
        self.assertEqual(merged["external_order_number"], "TEST-100")
        self.assertEqual(merged["gross_payment_amount_kopeks"], 11100)
        self.assertEqual(merged["base_level_bonus_amount_kopeks"], 925)
        self.assertEqual(merged["high_demand_bonus_amount_kopeks"], 925)
        self.assertEqual(merged["total_bonus_amount_kopeks"], 1850)

    def test_conflicting_order_values_require_confirmation(self):
        first = screenshot_orders.parse_order_text("Оплата за заказ: 111 ₽")
        second = screenshot_orders.parse_order_text("Оплата за заказ: 112 ₽")
        merged = screenshot_orders.merge_order_parses([first, second])
        self.assertIn("gross_payment_amount_kopeks", merged["field_conflicts"])
        self.assertLess(merged["confidence"], 0.85)

    def test_missing_payment_is_not_a_valid_order(self):
        parsed = screenshot_orders.parse_order_text(
            "Расстояние: 2 км\nВес: 1 кг\nСтатус: Завершён"
        )
        self.assertIsNone(parsed["gross_payment_amount_kopeks"])


class MiniAppApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous_db_path = config.DB_PATH
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test-mini-app.db")
        config.DB_PATH = self.db_path
        import database

        database.init_db()
        self.client = TestClient(TestServer(create_app()))
        await self.client.start_server()
        self.init_data = signed_init_data(
            {"id": 123456, "first_name": "Driver", "username": "driver"},
            config.BOT_TOKEN,
            int(time.time()),
        )

    async def complete_onboarding(
        self, headers=None, name="Driver", work_type="taxi", plan_id=None
    ):
        headers = headers or {"X-Telegram-Init-Data": self.init_data}
        await self.client.get("/api/profile", headers=headers)
        response = await self.client.post(
            "/api/onboarding",
            headers=headers,
            json={"name": name, "work_type": work_type},
        )
        self.assertEqual(response.status, 200)
        if plan_id:
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    """
                    UPDATE user_subscriptions
                    SET plan_id = ?, paid_until = ?
                    WHERE user_id = ?
                    """,
                    (plan_id, int(time.time()) + 30 * 24 * 60 * 60, 123456),
                )
                conn.commit()

    async def asyncTearDown(self):
        await self.client.close()
        config.DB_PATH = self.previous_db_path
        self.temp_dir.cleanup()

    async def test_repeating_shift_submissions_does_not_duplicate_money_or_xp(self):
        import database
        import uuid

        await self.complete_onboarding(work_type="courier")
        headers = {"X-Telegram-Init-Data": self.init_data}
        manual = {"work_type": "courier", "hours_worked": 2, "gross_income": 400,
                  "cash_expenses_known": True, "request_key": str(uuid.uuid4())}
        responses = await asyncio.gather(*(
            self.client.post("/api/shifts", headers=headers, json=manual) for _ in range(3)
        ))
        self.assertTrue(all(response.status == 200 for response in responses))
        results = [await response.json() for response in responses]
        self.assertEqual(len({result["shift_id"] for result in results}), 1)
        started = await self.client.post("/api/shifts/start", headers=headers, json={"work_type": "courier"})
        active_id = (await started.json())["shift"]["id"]
        now = config.get_moscow_time().replace(microsecond=0)
        with sqlite3.connect(config.DB_PATH) as conn:
            conn.execute(
                """UPDATE active_work_shifts SET started_at = ?, status = 'paused',
                   paused_at = ?, paused_seconds = 600 WHERE id = ?""",
                ((now - timedelta(hours=2)).isoformat(" "), (now - timedelta(minutes=20)).isoformat(" "), active_id),
            )
        endpoint = f"/api/shifts/{active_id}/complete"
        responses = await asyncio.gather(*(
            self.client.post(endpoint, headers=headers, json={"gross_income": 700, "cash_expenses_known": True})
            for _ in range(3)
        ))
        self.assertTrue(all(response.status == 200 for response in responses))
        finished = [await response.json() for response in responses]
        self.assertEqual(len({item["completed_shift_id"] for item in finished}), 1)
        self.assertEqual(finished[0]["hours_worked"], 1.5)
        self.assertIsNone(database.get_active_work_shift(123456, "courier"))
        with sqlite3.connect(config.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*), SUM(gross_income) FROM work_shifts").fetchone(), (2, 1100))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM xp_events WHERE event_key = ?",
                (f"shift_report:{finished[0]['completed_shift_id']}",),
            ).fetchone()[0], 1)

    async def test_weekly_diary_badge_uses_distinct_confirmed_days_and_never_awards_xp(self):
        import database
        import uuid

        headers = {"X-Telegram-Init-Data": self.init_data}
        empty = {"days": 0, "earned": False, "recorded_net": None}
        sunday = datetime.fromisoformat("2026-12-27T23:59:59+03:00")
        for role, plan in (("taxi", "free"), ("courier", "premium")):
            with self.subTest(role=role, plan=plan):
                await self.complete_onboarding(headers, work_type=role, plan_id=plan)
                self.assertEqual(database.get_subscription_access(123456)["plan_id"], plan)
                endpoint = "/api/overview/insights?work_type=" + role

                async def diary(now=sunday):
                    with patch.object(config, "get_moscow_time", return_value=now):
                        result = await self.client.get(endpoint, headers=headers)
                    self.assertEqual(result.status, 200)
                    return (await result.json())["weekly_diary"]

                async def save(day, amount, cost, *, repeat=False):
                    payload = {
                        "work_type": role, "completed": True, "request_key": str(uuid.uuid4()),
                        "entered_work_date": day, "gross_payment_amount_kopeks": amount,
                        "cash_cost_kopeks": cost,
                    }
                    with patch.object(config, "get_moscow_time", return_value=sunday):
                        first = await self.client.post("/api/orders/manual", headers=headers, json=payload)
                        self.assertEqual(first.status, 200)
                        order = (await first.json())["order"]
                        if repeat:
                            retry = await self.client.post("/api/orders/manual", headers=headers, json=payload)
                            self.assertEqual(retry.status, 200)
                            self.assertEqual((await retry.json())["order"]["id"], order["id"])
                    return order

                self.assertEqual((await diary())["current"], empty)
                await save("2026-12-21", 10000, 0, repeat=True)
                await save("2026-12-21", 20000, 5000)
                await save("2026-12-24", 7000, 1000)
                await save("2026-12-25", 9900, None)
                last = await save("2026-12-27", 9000, None)
                self.assertEqual((await diary())["current"],
                                 {"days": 2, "earned": False, "recorded_net": None})
                before_xp = database.get_gamification_summary(123456)["xp"]

                path = "/api/orders/" + str(last["id"])
                with patch.object(config, "get_moscow_time", return_value=sunday):
                    changed = await self.client.patch(path, headers=headers, json={
                        "entered_work_date": "2026-12-27", "gross_payment_amount_kopeks": 9000,
                        "cash_cost_kopeks": 11001, "revision": last["revision"],
                    })
                self.assertEqual(changed.status, 200)
                changed_order = (await changed.json())["order"]
                earned = {"days": 3, "earned": True, "recorded_net": 289.99}
                self.assertEqual((await diary())["current"], earned)
                self.assertEqual((await diary())["current"], earned)
                self.assertEqual(database.get_gamification_summary(123456)["xp"], before_xp)
                fourth = await save("2026-12-26", 5000, 2000)
                earned = {"days": 4, "earned": True, "recorded_net": 319.99}
                self.assertEqual((await diary())["current"], earned)
                before_cancel_xp = database.get_gamification_summary(123456)["xp"]
                monday = await diary(sunday + timedelta(seconds=1))
                self.assertEqual(monday, {"target": 3, "current": empty, "previous": earned})

                cancelled = await self.client.delete(path, headers=headers, json={
                    "confirm": True, "revision": changed_order["revision"],
                })
                self.assertEqual(cancelled.status, 200)
                self.assertEqual((await diary())["current"],
                                 {"days": 3, "earned": True, "recorded_net": 340})
                fourth_cancelled = await self.client.delete(
                    "/api/orders/" + str(fourth["id"]), headers=headers,
                    json={"confirm": True, "revision": fourth["revision"]},
                )
                self.assertEqual(fourth_cancelled.status, 200)
                self.assertEqual((await diary())["current"],
                                 {"days": 2, "earned": False, "recorded_net": None})
                self.assertEqual(database.get_gamification_summary(123456)["xp"], before_cancel_xp)

    async def test_overview_keeps_unknown_expenses_and_weekly_roles_separate(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        onboarding = await self.client.post("/api/onboarding", headers=headers,
            json={"name": "Courier", "work_type": "courier", "vehicle_type": "bicycle"})
        self.assertEqual(onboarding.status, 200)
        profile = await (await self.client.get("/api/profile", headers=headers)).json()
        self.assertEqual(profile["vehicle_type"], "bicycle")
        current = config.get_moscow_time().date()
        def shift(day, cost_known, amount=400, role="courier", hours=2):
            database.add_work_shift(
                123456, role, "Арбат", amount, 0, 100, 0, 0, 0, hours,
                orders_count=6, orders_count_known=True, work_date=(current - timedelta(days=day)).isoformat(),
                cash_expenses_known=cost_known,
            )
        shift(0, False)
        shift(1, True)
        shift(2, True)
        shift(8, True)
        shift(9, True, hours=0)
        shift(1, True, amount=9999, role="taxi")
        endpoint = "/api/overview/insights?work_type=courier"
        response = await self.client.get(endpoint, headers=headers)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = await response.json()
        self.assertEqual(data["today"]["gross"], 400)
        self.assertIsNone(data["today"]["expenses"])
        self.assertIsNone(data["today"]["net"])
        self.assertEqual(data["current_week"], {"shifts": 2, "hours": 4, "orders": 12, "net_per_hour": 150})
        self.assertIsNone(data["previous_week"]["net_per_hour"])
        summary = database.get_work_summary(123456, "courier", datetime.combine(current, datetime.min.time()))
        self.assertIsNone(summary["net_income"])
        self.assertIsNone(summary["chart"][-1]["net_income"])

    async def test_dashboard_distinguishes_legacy_expenses_from_confirmed_zero(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="pro")

        with patch.object(config, "get_moscow_time", return_value=datetime(2026, 12, 23, 12)), patch(
            "external_factors.load_live_factors", return_value={},
        ):
            legacy_id = database.add_work_shift(
                123456, "taxi", None, 600, 25, 80, 0, 0, 0, 2, work_date="2026-12-23",
            )
            # These records must not affect the selected user, role or period.
            database.add_work_shift(654321, "taxi", None, 1000, 0, 0, 0, 0, 0, 1)
            database.add_work_shift(123456, "courier", None, 1000, 0, 0, 0, 0, 0, 1)
            database.add_work_shift(
                123456, "taxi", None, 500, 0, 0, 0, 0, 0, 1, work_date="2026-12-20",
            )
            created = await self.client.post("/api/shifts", headers=headers, json={
                "work_type": "taxi", "gross_income": 400, "hours_worked": 1,
                "cash_expenses_known": True, "work_date": "2026-12-22",
            })
            self.assertEqual(created.status, 200)

            async def fetch_summary(period="week"):
                response = await self.client.get(
                    f"/api/dashboard?work_type=taxi&period={period}", headers=headers,
                )
                self.assertEqual(response.status, 200)
                return (await response.json())["summary"]

            summary = await fetch_summary()
            self.assertEqual((summary["gross_income"], summary["tips"]), (1000, 25))
            self.assertIsNone(summary["net_income"])
            self.assertIsNone(summary["total_expenses"])
            self.assertIsNone(summary["average_per_hour"])
            self.assertIsNone(summary["previous_period_average_per_hour"])
            self.assertEqual(summary["weekday_efficiency"], [])
            self.assertEqual(summary["recorded_expenses"], 80)
            self.assertEqual(summary["expense_coverage"], {
                "shifts": {"known": 1, "total": 2}, "orders": {"known": 0, "total": 0},
            })
            chart = {row["date"]: row for row in summary["chart"]}
            self.assertEqual(chart["2026-12-23"], {"date": "2026-12-23", "net_income": None, "has_records": True})
            self.assertEqual(chart["2026-12-22"]["net_income"], 400)
            self.assertFalse(chart["2026-12-21"]["has_records"])
            self.assertIsNone(summary["recent_shifts"][0]["net_income"])
            self.assertEqual(summary["recent_shifts"][1]["net_income"], 400)

            overview = await self.client.get("/api/overview/insights?work_type=taxi", headers=headers)
            self.assertEqual((await overview.json())["today"]["net"], (await fetch_summary("day"))["net_income"])

            for metric in ("net_profit", "gross_income"):
                goal_response = await self.client.put("/api/goals", headers=headers, json={
                    "work_type": "taxi", "period_type": "week", "metric_type": metric, "target_value": 500,
                })
                self.assertEqual(goal_response.status, 200)

            async def goals():
                response = await self.client.get("/api/goals?work_type=taxi", headers=headers)
                self.assertEqual(response.status, 200)
                return {goal["metric_type"]: goal for goal in (await response.json())["goals"]}

            before_goals = await goals()
            self.assertTrue(before_goals["net_profit"]["progress_incomplete"])
            for key in ("current_value", "progress_percent", "remaining_value"):
                self.assertIsNone(before_goals["net_profit"][key])
            self.assertEqual(before_goals["gross_income"]["current_value"], 1025)

            updated = await self.client.patch(f"/api/shifts/{legacy_id}", headers=headers, json={
                "cash_expenses_known": True, "reason": "Проверены расходы",
            })
            self.assertEqual(updated.status, 200)
            updated_summary = await fetch_summary()
            self.assertEqual(updated_summary["net_income"], 945)
            self.assertEqual(updated_summary["expense_coverage"]["shifts"], {"known": 2, "total": 2})
            self.assertEqual(updated_summary["chart"][-1]["net_income"], 545)
            net_goal = (await goals())["net_profit"]
            self.assertFalse(net_goal["progress_incomplete"])
            self.assertEqual(net_goal["current_value"], 945)
            self.assertEqual(net_goal["progress_percent"], 100)

    async def test_launch_day_unique_first_records_and_applied_payments(self):
        import database
        day = datetime(2026, 12, 28).date()
        start, end = "2026-12-27 21:00:00", "2026-12-28 21:00:00"
        previous = "2026-12-27 20:59:59"
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE product_tracking SET start_date='2026-12-20' WHERE name='useful'")
            conn.executemany("INSERT INTO users(user_id,joined_at,is_active,onboarding_complete) VALUES (?,?,?,?)",
                             [(i, {7: previous, 8: end}.get(i, start), i != 4, i != 3) for i in range(1, 9)])
            conn.executemany("INSERT INTO product_events VALUES (?,?,?,?,date(?, '+3 hours'))", [
                (i, event, str(index), stamp, stamp) for index, (i, event, stamp) in enumerate([
                    (1, "order_confirmed", start), (1, "shift_saved", start), (2, "shift_saved", start),
                    (3, "recommendation", start), (3, "order_confirmed", end), (3, "shift_saved", previous),
                    (4, "order_confirmed", start), (5, "order_confirmed", start), (6, "shift_saved", start),
                    (7, "order_confirmed", start), (8, "order_confirmed", end)])])
            conn.executemany(
                """INSERT INTO yookassa_payments (payment_ref,user_id,kind,idempotence_key,
                       period_start,status,applied_at,created_at,updated_at)
                   VALUES (?,?,?,?,0,?,strftime('%s',?),0,0)""",
                [(str(n), uid, kind, str(n), status, stamp) for n, (uid, kind, status, stamp) in enumerate([
                    (1, "initial", "succeeded", start), (1, "initial", "succeeded", start),
                    (2, "initial", "pending", None), (2, "renewal", "succeeded", start),
                    (3, "initial", "succeeded", end), (4, "initial", "succeeded", start)])])
        with patch.object(config, "ADMIN_IDS", [5]), patch.object(config, "ANALYTICS_TEST_IDS", [6]):
            now, yesterday = database.get_activity_metrics(day)["launch_days"]
            self.assertEqual(now, dict(date="2026-12-28", joined=3, profiles_now=2, recorded=2, paid=1,
                                       rate_percent=66.7, tracking_complete=True))
            self.assertEqual((yesterday["joined"], yesterday["recorded"]), (1, 0))
            self.assertIsNone(database.get_activity_metrics(day + timedelta(days=2))["launch_days"][0]["rate_percent"])
        with patch.object(config, "ADMIN_IDS", []), patch.object(config, "ANALYTICS_TEST_IDS", []):
            self.assertEqual(database.get_activity_metrics(day)["launch_days"][0]["recorded"], 4)

    async def test_private_launch_and_free_help(self):
        import bot
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        message = SimpleNamespace(from_user=SimpleNamespace(id=456), chat=SimpleNamespace(type="private"),
                                  answer=AsyncMock())
        await bot.cmd_start(message)
        rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(rows[0][0].web_app.url, config.WEBAPP_URL + "/?open=estimate")
        self.assertEqual(rows[1][0].web_app.url, config.WEBAPP_URL)
        await bot.cmd_help(message)
        help_text = message.answer.await_args_list[1].args[0]
        self.assertIn("Free", help_text)
        self.assertIn("299 ₽", help_text)
        self.assertNotIn("499 ₽", help_text)
        self.assertNotIn("500 ₽", help_text)
        message.chat.type = "group"
        with patch.object(bot.database, "add_user") as register:
            await bot.cmd_start(message)
            register.assert_not_called()
        self.assertNotIn("reply_markup", message.answer.await_args.kwargs)

    async def test_role_scoped_manual_observations_and_unattributed_history(self):
        import database
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="pro")
        database.add_driver_direction(123456, "courier")
        district = config.MOSCOW_DISTRICTS[0]
        stamp = config.get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("INSERT INTO coefficients(user_id,district,coefficient,timestamp) VALUES(?,?,5,?)",
                         (123456, district, stamp))
            conn.execute("""INSERT INTO work_shifts(user_id,work_type,district,gross_income,hours_worked,timestamp)
                            VALUES(123456,'courier',?,10000,1,?)""", (district, stamp))
        database.init_db()
        self.assertEqual(database.get_demand_forecast_inputs(123456, "courier")["shifts"], [])
        ambiguous = await self.client.post("/api/coefficients", headers=headers,
                                           json={"district": district, "coefficient": 3.0})
        self.assertEqual(ambiguous.status, 400)
        for role, value in (("courier", {"increase_percent": 80}), ("taxi", {"coefficient": 2.3})):
            result = await self.client.post("/api/coefficients", headers=headers,
                                            json={"district": district, "work_type": role, **value})
            self.assertEqual(result.status, 200)
        for role, expected in (("taxi", 2.3), ("courier", 1.8)):
            with patch("external_factors.load_live_factors", side_effect=dict):
                for endpoint in ("districts", "dashboard"):
                    result = await self.client.get(f"/api/{endpoint}?work_type={role}", headers=headers)
                    self.assertEqual(result.status, 200)
                    payload = await result.json()
                    row = next(d for g in payload["district_groups"] for d in g["districts"] if d["name"] == district)
                    self.assertEqual((row["records"], row["avg_coefficient"]), (1, expected))
                    if endpoint == "dashboard":
                        self.assertEqual(payload["coefficient_stats"]["total_records"], 1)
        reports = database.get_demand_forecast_inputs(123456, "taxi")["reports"]
        self.assertEqual([r["coefficient"] for r in reports], [2.3])
        self.assertEqual(database.get_user_stats(123456)["total_records"], 3)

    async def test_courier_forecast_counts_orders_without_inventing_cash_income(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, work_type="courier", plan_id="premium")
        districts = list(config.MOSCOW_DISTRICTS)[:2]
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            for i, known in enumerate((0, None, 0, None)):
                day = (config.get_moscow_time() - timedelta(days=i + 1)).date().isoformat()
                conn.execute("""INSERT INTO work_shifts(user_id,work_type,district,gross_income,
                    hours_worked,orders_count,orders_count_known,cash_expenses_known,work_date,timestamp)
                    VALUES(123456,'courier',?,10000,2,?,1,?,?,?)""",
                    (districts[i % 2], 4 + 2 * (i % 2), known, day, day + " 12:00:00"))
        with patch("external_factors.load_live_factors", side_effect=dict):
            response = await self.client.get("/api/dashboard?work_type=courier&period=week", headers=headers)
        items = (await response.json())["forecast"]["items"]
        rates = {item["district"]: item for item in items if item.get("metric_type") == "orders_per_hour"}
        for index, district in enumerate(districts):
            self.assertEqual(rates[district]["orders_per_hour"], 2 + index)
            self.assertEqual(rates[district]["income_sample_count"], 0)
            self.assertIsNone(rates[district]["net_income_per_hour"])
            self.assertIsNone(rates[district]["economic_profit_per_hour"])

    async def test_day_metrics_require_complete_denominators(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="pro")
        import database
        database.add_driver_direction(123456, "courier")
        for role in ("taxi", "courier"):
            for amount, extra in ((500, {"orders_count": 2, "distance_km": 10}), (1500, {})):
                response = await self.client.post("/api/shifts", headers=headers, json={
                    "work_type": role, "gross_income": amount, "hours_worked": 2,
                    "cash_expenses_known": True, "fuel_cost": 100, **extra,
                })
                self.assertEqual(response.status, 200)
            with patch("external_factors.load_live_factors", side_effect=dict):
                result = await self.client.get(f"/api/dashboard?work_type={role}&period=day", headers=headers)
            summary = (await result.json())["summary"]
            self.assertEqual((summary["net_income"], summary["average_per_hour"]), (1800, 450))
            for key in ("average_check", "average_order_duration_minutes", "expenses_per_km"):
                self.assertIsNone(summary[key], key)
            self.assertIsNone(summary["courier_insights"]["cash_expenses_per_km"])
            self.assertEqual(summary["courier_insights"]["orders_per_hour"], 1)

    async def test_missing_distance_inside_one_day_and_unknown_order_expense(self):
        import uuid
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        today = config.get_moscow_time().date().isoformat()
        for amount, distance, cost in [(50000, 10, 0), (80000, None, 10000), (40000, 4, None)]:
            response = await self.client.post("/api/orders/manual", headers=headers, json={
                "work_type": "taxi", "completed": True, "request_key": str(uuid.uuid4()),
                "entered_work_date": today, "gross_payment_amount_kopeks": amount,
                "distance_km": distance, "cash_cost_kopeks": cost,
            })
            self.assertEqual(response.status, 200)
            dashboard = await self.client.get("/api/dashboard?work_type=taxi&period=day", headers=headers)
            summary = (await dashboard.json())["summary"]
            self.assertEqual(summary["expenses_per_km"], 0 if amount == 50000 else None)
            self.assertIsNone(summary["average_order_duration_minutes"])
            overview = await self.client.get("/api/overview/insights?work_type=taxi", headers=headers)
            self.assertEqual((await overview.json())["today"]["unknown_order_costs"], cost is None)

    async def test_section_hints_never_grant_access(self):
        import database
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch.object(config, "ADMIN_IDS", [123456]):
            database.assign_ambassador(123456, 123456)
            profile = await self.client.get("/api/profile", headers=headers)
            self.assertEqual((await profile.json())["sections"], {"admin": True, "partner": True})
            self.assertEqual(profile.headers["Cache-Control"], "no-store")
        database.assign_ambassador(123456, 123456, False)
        for endpoint in ("admin/summary", "partner/dashboard"):
            self.assertEqual((await self.client.get("/api/" + endpoint, headers=headers)).status, 403)
        profile = await self.client.get("/api/profile", headers=headers)
        self.assertEqual((await profile.json())["sections"], {"admin": False, "partner": False})

    async def test_order_review_applies_moscow_period_and_cost_state_before_limit(self):
        import uuid
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, work_type="courier")
        with patch.object(config, "get_moscow_time", return_value=datetime(2026, 12, 23, 12)):
            async def add(day, amount, cost=None):
                response = await self.client.post("/api/orders/manual", headers=headers, json={
                    "work_type": "courier", "completed": True, "request_key": str(uuid.uuid4()),
                    "entered_work_date": f"2026-12-{day}", "gross_payment_amount_kopeks": amount,
                    "cash_cost_kopeks": cost,
                })
                self.assertEqual(response.status, 200)
                return (await response.json())["order"]

            async def ids(period, query=""):
                path = "/api/orders?review=1&include_cancelled=1&period=" + period + query
                response = await self.client.get(path, headers=headers)
                self.assertEqual(response.status, 200)
                return {o["id"] for o in (await response.json())["orders"]}

            month = await add(20, 15000)
            week = await add(21, 16000)
            day = await add(23, 17000)
            await add(23, 18000, 0)
            await add(23, 19000, 500)
            cancelled = await add(23, 20000)
            response = await self.client.delete(f"/api/orders/{cancelled['id']}", headers=headers,
                                                json={"confirm": True, "revision": cancelled["revision"]})
            self.assertEqual(response.status, 200)
            self.assertEqual(await ids("day", "&limit=1&work_type=courier"), {day["id"]})
            self.assertEqual(await ids("week"), {day["id"], week["id"]})
            self.assertEqual(await ids("month"), {day["id"], week["id"], month["id"]})
            self.assertEqual(await ids("month", "&work_type=taxi"), set())
            self.assertEqual((await self.client.get("/api/orders?period=other", headers=headers)).status, 400)

    async def test_dashboard_counts_only_separate_orders_in_expense_coverage(self):
        import uuid

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, work_type="courier")
        with patch.object(config, "get_moscow_time", return_value=datetime(2026, 12, 23, 12)):
            async def fetch_summary():
                response = await self.client.get(
                    "/api/dashboard?work_type=courier&period=day", headers=headers,
                )
                self.assertEqual(response.status, 200)
                return (await response.json())["summary"]

            async def order(amount, cost):
                response = await self.client.post("/api/orders/manual", headers=headers, json={
                    "work_type": "courier", "completed": True, "request_key": str(uuid.uuid4()),
                    "entered_work_date": "2026-12-23", "gross_payment_amount_kopeks": amount,
                    "cash_cost_kopeks": cost,
                })
                self.assertEqual(response.status, 200)
                return (await response.json())["order"]

            empty = await fetch_summary()
            self.assertEqual(empty["expense_coverage"]["orders"], {"known": 0, "total": 0})
            separate = await order(25515, 0)
            standalone = await fetch_summary()
            self.assertEqual(standalone["shifts"], 0)
            self.assertEqual(standalone["gross_income"], 255.15)
            self.assertEqual(standalone["net_income"], 255.15)
            self.assertEqual(standalone["expense_coverage"]["orders"], {"known": 1, "total": 1})
            self.assertIsNone(standalone["average_per_hour"])

            # Adding a shift makes the previously automatic order require reconciliation.
            shift = await self.client.post("/api/shifts", headers=headers, json={
                "work_type": "courier", "gross_income": 600, "fuel_cost": 50,
                "cash_expenses_known": True, "hours_worked": 2,
            })
            self.assertEqual(shift.status, 200)
            shift_id = (await shift.json())["shift_id"]
            async def review_ids():
                res = await self.client.get("/api/orders?period=day&review=1", headers=headers)
                return [o["id"] for o in (await res.json())["orders"]]

            self.assertEqual(await review_ids(), [separate["id"]])
            pending = await fetch_summary()
            self.assertEqual(pending["gross_income"], 600)
            self.assertEqual(pending["orders_needing_reconciliation"], 1)
            self.assertIsNone(pending["net_income"])
            self.assertEqual(pending["expense_coverage"]["orders"], {"known": 0, "total": 0})

            included = await self.client.post(f"/api/orders/{separate['id']}/reconcile", headers=headers, json={
                "mode": "included", "shift_id": shift_id, "revision": separate["revision"],
            })
            self.assertEqual(included.status, 200)
            self.assertEqual(await review_ids(), [])
            reconciled = await fetch_summary()
            self.assertEqual((reconciled["gross_income"], reconciled["net_income"]), (600, 550))
            self.assertEqual(reconciled["expense_coverage"]["orders"], {"known": 0, "total": 0})

    async def test_weekly_shift_comparison_uses_only_like_for_like_completed_shifts(self):
        import uuid

        for role, vehicle, other_vehicle in (("taxi", "car", "motorcycle"),
                                            ("courier", "bicycle", "foot")):
            with self.subTest(role=role), patch.object(
                config, "get_moscow_time", return_value=datetime(2026, 12, 23, 12),
            ):
                user_id = 123456 if role == "taxi" else 654321
                headers = {"X-Telegram-Init-Data": signed_init_data(
                    {"id": user_id}, config.BOT_TOKEN, int(time.time()),
                )}
                endpoint = f"/api/overview/insights?work_type={role}"
                response = await self.client.post("/api/onboarding", headers=headers,
                    json={"name": "Synthetic", "work_type": role})
                self.assertEqual(response.status, 200)
                initial = await (await self.client.get(endpoint, headers=headers)).json()
                self.assertEqual(initial["shift_comparison"]["status"], "profile_transport_required")
                with closing(sqlite3.connect(self.db_path)) as conn, conn:
                    conn.execute(
                        "UPDATE driver_profiles SET vehicle_type = ? WHERE user_id = ? AND work_type = ?",
                        (vehicle, user_id, role),
                    )

                    def seed(day, *, hours=1, income=900, expense=0, known=1, district="Арбат",
                             transport=vehicle, shift_role=role, owner=user_id):
                        work_date = f"2026-12-{day:02d}"
                        conn.execute(
                            """INSERT INTO work_shifts (
                                   user_id, work_type, district, vehicle_type, hours_worked, gross_income,
                                   other_cost, cash_expenses_known, work_date, timestamp
                               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (owner, shift_role, district, transport, hours, income, expense,
                             known, work_date, work_date + " 12:00:00"),
                        )

                    seed(22, hours=1.234, income=1000)
                    seed(22, hours=0.305, income=100, expense=200)
                    seed(15, hours=1.235, income=501, expense=101)
                    seed(9, hours=2, income=600)
                    seed(14)
                    seed(20, known=0)
                    seed(20, known=None)
                    seed(19, hours=0)
                    seed(18, hours=float("inf"))
                    seed(17, district="Тверской")
                    seed(16, district="Нет района")
                    seed(21, transport=other_vehicle)
                    seed(21, owner=42)
                    seed(21, shift_role="courier" if role == "taxi" else "taxi")
                    seed(23, hours=2)
                    seed(8)

                pending = await self.client.post("/api/orders/manual", headers=headers, json={
                    "work_type": role, "completed": True, "request_key": str(uuid.uuid4()),
                    "entered_work_date": "2026-12-14", "gross_payment_amount_kopeks": 10000,
                })
                self.assertEqual(pending.status, 200)
                self.assertEqual((await pending.json())["order"]["accounting_status"], "needs_reconciliation")
                order_only = await self.client.post("/api/orders/manual", headers=headers, json={
                    "work_type": role, "completed": True, "request_key": str(uuid.uuid4()),
                    "entered_work_date": "2026-12-13", "gross_payment_amount_kopeks": 10000,
                })
                self.assertEqual(order_only.status, 200)

                result = await (await self.client.get(endpoint, headers=headers)).json()
                insufficient = result["shift_comparison"]
                self.assertEqual(insufficient["status"], "insufficient_data")
                self.assertEqual(insufficient["district"], "Арбат")
                self.assertEqual(insufficient["current_week"], {"shifts": 2, "hours": 1.54, "net_per_hour": None})
                self.assertEqual(insufficient["previous_week"], {"shifts": 2, "hours": 3.24, "net_per_hour": None})
                self.assertIsNotNone(result["week_goal"]["net"])

                with closing(sqlite3.connect(self.db_path)) as conn, conn:
                    seed(20, hours=2.345, income=500, expense=25)
                comparable = (await (await self.client.get(endpoint, headers=headers)).json())["shift_comparison"]
                self.assertEqual(comparable, {
                    "status": "comparable", "district": "Арбат",
                    "current_week": {"shifts": 3, "hours": 3.88, "net_per_hour": 354.02},
                    "previous_week": {"shifts": 2, "hours": 3.24, "net_per_hour": 309.12},
                })

                with closing(sqlite3.connect(self.db_path)) as conn, conn:
                    for day in (22, 21, 15, 10, 9):
                        seed(day, district="Басманный")
                tied = (await (await self.client.get(endpoint, headers=headers)).json())["shift_comparison"]
                self.assertEqual(tied["district"], "Арбат")

                with closing(sqlite3.connect(self.db_path)) as conn, conn:
                    seed(19, district="Басманный")
                    conn.execute(
                        "INSERT INTO courier_planner_preferences VALUES (?, 'Арбат', ?, 10, 21)",
                        (user_id, vehicle),
                    )
                selected = (await (await self.client.get(endpoint, headers=headers)).json())["shift_comparison"]
                self.assertEqual(selected["district"], "Арбат" if role == "courier" else "Басманный")

    async def test_taxi_planner_is_private_role_scoped_and_excludes_unknown_expenses(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        second = {"X-Telegram-Init-Data": signed_init_data({"id": 654321}, config.BOT_TOKEN, int(time.time()))}
        await self.complete_onboarding(headers, work_type="taxi")
        await self.complete_onboarding(second, work_type="courier")
        endpoint = "/api/taxi/shift-planner"
        prefs = {"district": "Тверской", "vehicle_type": "car", "start_hour": 9, "end_hour": 22}
        self.assertEqual((await self.client.get(endpoint)).status,401)
        self.assertEqual((await self.client.get(endpoint,headers=second)).status,403)
        with patch.object(config,"TAXI_PLANNER_ENABLED",True), patch.object(config,"get_moscow_time", return_value=datetime(2026,12,23,10)), patch("external_factors.get_weather",return_value=None):
            setup = await (await self.client.get(endpoint,headers=headers)).json()
            self.assertEqual((setup["status"],setup["default_vehicle"]),("setup","car"))
            self.assertEqual((await self.client.put(endpoint,headers=headers,json={**prefs,"latitude":55.75})).status,400)
            self.assertEqual((await self.client.put(endpoint,headers=headers,json={**prefs,"vehicle_type":"foot"})).status,400)
            self.assertEqual((await self.client.put(endpoint,headers=headers,json=prefs)).status,200)
            self.assertIsNone(database.get_courier_planner_preferences(123456))
            cold=await self.client.get(endpoint+"?day=tomorrow",headers=headers)
            self.assertEqual(cold.headers["Cache-Control"],"no-store")
            self.assertEqual((await cold.json())["date"],"2026-12-24")
            with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                for user,role,district,vehicle,cash_known in (
                    (123456,"taxi","Тверской","car",1),
                    (654321,"taxi","Тверской","car",1),
                    (123456,"courier","Тверской","car",1),
                    (123456,"taxi","Арбат","car",1),
                    (123456,"taxi","Тверской","",1),
                    (123456,"taxi","Тверской","car",None),
                ):
                    own = user == 123456 and role == "taxi" and district == "Тверской" and vehicle == "car" and cash_known == 1
                    for day in (10,11,14,15,16):
                        for hour in (12,18):
                            start=f"2026-12-{day:02d} {hour:02d}:00:00"
                            end=f"2026-12-{day:02d} {hour+2:02d}:00:00"
                            gross=(500 if hour==12 else 1800) if own else 10000
                            conn.execute("""INSERT INTO work_shifts(user_id,work_type,district,vehicle_type,started_at,timestamp,hours_worked,gross_income,fuel_cost,orders_count,orders_count_known,cash_expenses_known,depreciation_cost) VALUES(?,?,?,?,?,?,2,?,200,8,1,?,100)""",(user,role,district,vehicle,start,end,gross,cash_known))
            measured=await (await self.client.get(endpoint,headers=headers)).json()
            self.assertEqual(measured["metric"],"net_income_per_hour")
            noon, evening=(next(slot for slot in measured["hours"] if slot["hour"]==h) for h in (12,18))
            self.assertEqual(evening["estimates"]["net_income_per_hour"]["days"],5)
            self.assertGreater(evening["estimates"]["net_income_per_hour"]["value"],noon["estimates"]["net_income_per_hour"]["value"])
            self.assertLess(evening["estimates"]["net_income_per_hour"]["value"],800)
            self.assertLess(evening["estimates"]["economic_income_per_hour"]["value"],evening["estimates"]["net_income_per_hour"]["value"])
            with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                conn.execute("UPDATE work_shifts SET cash_expenses_known=0 WHERE user_id=123456 AND work_type='taxi'")
            unknown=await (await self.client.get(endpoint,headers=headers)).json()
            self.assertFalse(unknown["windows"])
            self.assertIsNone(unknown["metric"])
            self.assertTrue(all(s["estimates"]["net_income_per_hour"] is None for s in unknown["hours"]))
            exported=await (await self.client.get("/api/privacy/export",headers=headers)).json()
            self.assertEqual(exported["taxi_planner_preferences"][0]["district"],"Тверской")
            database.delete_user_data(123456)
            self.assertIsNone(database.get_courier_planner_preferences(123456,"taxi"))
        with patch.object(config,"TAXI_PLANNER_ENABLED",False):
            self.assertEqual((await self.client.get(endpoint,headers=second)).status,404)

    async def test_courier_planner_persists_timezone_and_filters_history(self):
        import database

        await self.complete_onboarding(work_type="courier")
        headers = {"X-Telegram-Init-Data": self.init_data}
        second_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": 654321}, config.BOT_TOKEN, int(time.time()),
        )}
        await self.complete_onboarding(headers=second_headers, work_type="courier")
        endpoint = "/api/courier/shift-planner"
        prefs = {"district": "Тверской", "vehicle_type": "bicycle", "start_hour": 10, "end_hour": 21}
        self.assertEqual((await self.client.get(endpoint)).status, 401)
        with patch.object(config, "COURIER_PLANNER_ENABLED", True), patch.object(
            config, "get_moscow_time", return_value=datetime(2026, 12, 23, 10)
        ), patch("external_factors.get_weather", return_value=None):
            empty = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertEqual(empty["status"], "setup")
            self.assertEqual((await self.client.put(endpoint, headers=headers,
                                                    json={**prefs, "latitude": 55.75})).status, 400)
            self.assertEqual((await self.client.put(endpoint, headers=headers,
                                                    json={**prefs, "district": "Не район"})).status, 400)
            self.assertEqual((await self.client.put(endpoint, headers=headers,
                                                    json={**prefs, "end_hour": 9})).status, 400)
            saved = await self.client.put(endpoint, headers=headers, json=prefs)
            self.assertEqual(saved.status, 200)
            self.assertEqual((await saved.json())["preferences"], prefs)
            first = await self.client.get(endpoint + "?day=tomorrow", headers=headers)
            self.assertEqual(first.headers["Cache-Control"], "no-store")
            cold = await first.json()
            self.assertEqual((cold["status"], cold["date"], cold["timezone"]),
                             ("illustrative_profile", "2026-12-24", "Europe/Moscow"))
            self.assertEqual((await (await self.client.get(endpoint, headers=second_headers)).json())["status"],
                             "setup")

            with sqlite3.connect(config.DB_PATH) as conn:
                for user, role, district, vehicle, orders, income in (
                    (123456, "courier", "Тверской", "bicycle", 8, 1000),
                    (123456, "courier", "Арбат", "bicycle", 70, 10000),
                    (123456, "courier", "Тверской", "car", 70, 10000),
                    (123456, "taxi", "Тверской", "bicycle", 70, 10000),
                    (654321, "courier", "Тверской", "bicycle", 70, 10000),
                ):
                    for day in (10, 11, 14, 15, 16):
                        start = f"2026-12-{day:02d} 12:00:00"
                        recorded = f"2026-12-{day:02d} 15:00:00"
                        conn.execute("""
                            INSERT INTO work_shifts(user_id, work_type, district, vehicle_type,
                                started_at, timestamp, hours_worked, gross_income, fuel_cost,
                                orders_count, orders_count_known)
                            VALUES(?, ?, ?, ?, ?, ?, 2, ?, 200, ?, 1)
                            """, (user, role, district, vehicle, start, recorded, income, orders))
            measured = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertEqual(measured["status"], "personal_history")
            noon = next(slot for slot in measured["hours"] if slot["hour"] == 12)
            self.assertEqual(noon["estimates"]["orders_per_hour"]["value"], 4)
            self.assertIsNone(noon["estimates"]["net_income_per_hour"])
            self.assertEqual(noon["estimates"]["orders_per_hour"]["days"], 5)

            selector = """WHERE user_id = 123456 AND work_type = 'courier'
                          AND district = 'Тверской' AND vehicle_type = 'bicycle'"""
            with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                conn.execute("UPDATE work_shifts SET cash_expenses_known = 0 " + selector)
            unknown = await (await self.client.get(endpoint, headers=headers)).json()
            noon = next(slot for slot in unknown["hours"] if slot["hour"] == 12)
            self.assertIsNone(noon["estimates"]["net_income_per_hour"])
            self.assertEqual(noon["estimates"]["orders_per_hour"]["value"], 4)

            for fuel, expected in ((0, 500), (200, 400)):
                with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                    conn.execute("UPDATE work_shifts SET cash_expenses_known = 1, fuel_cost = ? " + selector,
                                 (fuel,))
                    conn.execute("UPDATE work_shifts SET started_at = NULL " + selector
                                 + " AND timestamp = '2026-12-10 15:00:00'")
                known = await (await self.client.get(endpoint, headers=headers)).json()
                noon = next(slot for slot in known["hours"] if slot["hour"] == 12)
                self.assertEqual(noon["estimates"]["net_income_per_hour"]["value"], expected)
                self.assertEqual(noon["estimates"]["orders_per_hour"]["days"], 4)
            self.assertEqual((await self.client.put(endpoint, headers=headers,
                                                    json={**prefs, "district": "Басманный"})).status, 200)
            changed = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertEqual(changed["preferences"]["district"], "Басманный")
            self.assertEqual(changed["status"], "illustrative_profile")
            exported = await (await self.client.get("/api/privacy/export", headers=headers)).json()
            self.assertEqual(exported["courier_planner_preferences"][0]["district"], "Басманный")
            database.delete_user_data(123456)
            self.assertIsNone(database.get_courier_planner_preferences(123456))
        with patch.object(config, "COURIER_PLANNER_ENABLED", False):
            self.assertEqual((await self.client.get(endpoint, headers=second_headers)).status, 404)

    async def test_screenshot_order_candidate_can_be_confirmed_once(self):
        import database

        await self.complete_onboarding(work_type="courier")
        parsed = screenshot_orders.parse_order_text(
            """
            Номер заказа: TEST-100
            Статус: Завершён
            Оплата за заказ: 111 ₽
            Расстояние: 1 км
            Вес: 0,3 кг
            Доплата 20%: 18,50 ₽
            """
        )
        parsed = screenshot_orders.classify_bonus_for_profile(parsed, "bronze")
        candidate = await asyncio.to_thread(
            database.create_work_order_candidate,
            123456,
            "courier",
            "a" * 64,
            parsed,
            1001,
        )
        result = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            candidate["candidate_id"],
            123456,
        )
        self.assertTrue(result["saved"])
        self.assertEqual(result["order"]["gross_payment_amount_kopeks"], 11100)
        duplicate = await asyncio.to_thread(
            database.find_work_order_duplicate,
            123456,
            parsed,
            "a" * 64,
        )
        self.assertIsNotNone(duplicate)

        headers = {"X-Telegram-Init-Data": self.init_data}
        response = await self.client.get(
            "/api/orders?work_type=courier",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["summary"]["order_count"], 1)
        self.assertEqual(payload["summary"]["gross_payment_kopeks"], 11100)
        self.assertEqual(payload["summary"]["base_bonus_kopeks"], 925)
        self.assertEqual(payload["summary"]["high_demand_bonus_kopeks"], 925)
        self.assertEqual(payload["summary"]["unidentified_bonus_kopeks"], 0)
        self.assertEqual(len(payload["orders"]), 1)

    async def test_screenshot_orders_aggregate_on_completion_day(self):
        import database

        await self.complete_onboarding(work_type="courier")
        upload_time = (database.get_moscow_time() - timedelta(days=1)).replace(
            hour=18, minute=30, second=0, microsecond=0
        )
        upload_text = upload_time.strftime("%Y-%m-%d %H:%M:%S")
        completed_day = upload_time.date() - timedelta(days=2)
        work_date = completed_day.isoformat()
        order_day_text = completed_day.strftime("%d.%m.%Y")
        parsed = screenshot_orders.parse_order_text(
            f"""
            Оплата за заказ: 111 ₽
            Доплата 20%: 18,50 ₽
            Расстояние: 1 км
            Начало: {order_day_text} 10:00
            Завершение: {order_day_text} 10:30
            """
        )
        second_parsed = screenshot_orders.parse_order_text(
            f"""
            Оплата за заказ: 100 ₽
            Расстояние: 2 км
            Начало: {order_day_text} 11:00
            Завершение: {order_day_text} 11:20
            """
        )
        for image_hash, order_data, message_id in (
            ("c" * 64, parsed, 1003),
            ("d" * 64, second_parsed, 1004),
        ):
            candidate = await asyncio.to_thread(
                database.create_work_order_candidate,
                123456,
                "courier",
                image_hash,
                order_data,
                message_id,
                upload_text,
            )
            saved = await asyncio.to_thread(
                database.confirm_work_order_candidate,
                candidate["candidate_id"],
                123456,
                confirmed_completed=True,
            )
            self.assertTrue(saved["saved"])
            self.assertEqual(saved["order"]["registered_at"], upload_text)
            self.assertEqual(saved["order"]["work_date"], work_date)

        other_work_date = completed_day + timedelta(days=1)
        other_day_text = other_work_date.strftime("%d.%m.%Y")
        other_day_order = screenshot_orders.parse_order_text(
            f"""
            Оплата за заказ: 80 ₽
            Начало: {other_day_text} 12:00
            Завершение: {other_day_text} 12:10
            """
        )
        other_day_candidate = await asyncio.to_thread(
            database.create_work_order_candidate,
            123456,
            "taxi",
            "e" * 64,
            other_day_order,
            1005,
            upload_text,
        )
        other_day_saved = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            other_day_candidate["candidate_id"],
            123456,
                confirmed_completed=True,
        )
        self.assertTrue(other_day_saved["saved"])
        self.assertEqual(
            other_day_saved["order"]["work_date"],
            other_work_date.isoformat(),
        )

        fallback_order = screenshot_orders.parse_order_text(
            "Оплата за заказ: 70 ₽"
        )
        fallback_candidate = await asyncio.to_thread(
            database.create_work_order_candidate,
            123456,
            "taxi",
            "f" * 64,
            fallback_order,
            1006,
            upload_text,
        )
        fallback_saved = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            fallback_candidate["candidate_id"],
            123456,
                confirmed_completed=True,
        )
        self.assertTrue(fallback_saved["saved"])
        self.assertEqual(
            fallback_saved["order"]["work_date"],
            upload_time.date().isoformat(),
        )
        self.assertIsNone(fallback_saved["order"]["duration_minutes"])

        completed_date = datetime.combine(completed_day, datetime.min.time())
        summary = await asyncio.to_thread(
            database.get_work_summary,
            123456,
            "courier",
            completed_date,
        )
        self.assertEqual(summary["gross_income"], 211)
        self.assertEqual(summary["screenshot_order_income"], 211)
        self.assertEqual(summary["screenshot_order_count"], 2)
        self.assertEqual(summary["orders_count"], 2)
        self.assertEqual(summary["hours_worked"], 0)
        self.assertEqual(summary["distance_km"], 3)
        self.assertEqual(summary["average_order_duration_minutes"], 25)
        self.assertIsNone(summary["net_income"])
        self.assertEqual(len(summary["recent_shifts"]), 1)
        self.assertEqual(
            summary["recent_shifts"][0]["source"],
            "screenshot_orders",
        )

        upload_day = datetime.combine(upload_time.date(), datetime.min.time())
        upload_day_summary = await asyncio.to_thread(
            database.get_work_summary,
            123456,
            "courier",
            upload_day,
        )
        self.assertEqual(upload_day_summary["screenshot_order_income"], 0)
        self.assertEqual(upload_day_summary["gross_income"], 0)
        next_day_summary = await asyncio.to_thread(
            database.get_work_summary,
            123456,
            "courier",
            upload_day + timedelta(days=1),
        )
        self.assertEqual(next_day_summary["screenshot_order_income"], 0)
        self.assertEqual(next_day_summary["gross_income"], 0)
        taxi_summary = await asyncio.to_thread(
            database.get_work_summary,
            123456,
            "taxi",
            upload_day,
        )
        self.assertEqual(taxi_summary["screenshot_order_income"], 70)
        self.assertEqual(taxi_summary["screenshot_order_count"], 1)
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            taxi_days = conn.execute(
                """
                SELECT work_date, gross_income, orders_count, hours_worked
                FROM work_shifts
                WHERE user_id = ? AND work_type = ?
                  AND source = 'screenshot_orders'
                ORDER BY work_date
                """,
                (123456, "taxi"),
            ).fetchall()
        self.assertEqual(len(taxi_days), 2)
        self.assertEqual(taxi_days[0][0], other_work_date.isoformat())
        self.assertEqual(taxi_days[0][1:3], (80, 1))
        self.assertAlmostEqual(taxi_days[0][3], 10 / 60)
        self.assertEqual(
            taxi_days[1],
            (upload_time.date().isoformat(), 70, 1, 0),
        )

    async def test_existing_screenshot_orders_migrate_into_daily_shift(self):
        import database

        await self.complete_onboarding(work_type="taxi")
        completed_day = database.get_moscow_time().date() - timedelta(days=2)
        order_day_text = completed_day.strftime("%d.%m.%Y")
        parsed = screenshot_orders.parse_order_text(
            f"""
            Оплата за заказ: 250 ₽
            Начало: {order_day_text} 10:00
            Завершение: {order_day_text} 10:40
            """
        )
        candidate = await asyncio.to_thread(
            database.create_work_order_candidate,
            123456,
            "taxi",
            "e" * 64,
            parsed,
            1005,
            database.get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
        )
        saved = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            candidate["candidate_id"],
            123456,
                confirmed_completed=True,
        )
        self.assertTrue(saved["saved"])

        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute("PRAGMA user_version = 1")
                conn.execute(
                    """
                    UPDATE work_orders
                    SET work_date = NULL, duration_minutes = NULL
                    WHERE id = ?
                    """,
                    (saved["order_id"],),
                )
                conn.execute(
                    """
                    DELETE FROM work_shifts
                    WHERE user_id = ? AND source = 'screenshot_orders'
                    """,
                    (123456,),
                )
        database.init_db()

        summary = await asyncio.to_thread(
            database.get_work_summary,
            123456,
            "taxi",
            datetime.combine(completed_day, datetime.min.time()),
        )
        self.assertEqual(summary["gross_income"], 250)
        self.assertEqual(summary["hours_worked"], 0)
        self.assertEqual(summary["average_order_duration_minutes"], 40)
        self.assertEqual(summary["orders_count"], 1)
        self.assertEqual(len(summary["recent_shifts"]), 1)

    async def test_clear_own_orders_snapshot_rollback_and_reupload(self):
        import database
        from chat_ocr_preview import Sessions

        path = "/api/orders/clear"
        headers = {"X-Telegram-Init-Data": self.init_data}
        other = {"X-Telegram-Init-Data": signed_init_data({"id": 654321}, config.BOT_TOKEN, int(time.time()))}
        await self.complete_onboarding(headers, work_type="courier", plan_id="premium")
        await self.complete_onboarding(other, work_type="courier")
        original = database.get_subscription_access(123456)
        self.assertEqual((await self.client.post(path, json={})).status, 401)
        parsed = screenshot_orders.parse_order_text(
            "Статус: Завершён\nОплата за заказ: 1000 ₽\nРасстояние: 10 км")
        def upload(uid):
            row = database.create_work_order_candidate(uid, "courier", "1"*64, parsed, 800)
            result = database.confirm_work_order_candidate(row["candidate_id"], uid)
            self.assertTrue(result["saved"])
            return result["order_id"]

        for uid in (123456, 654321):
            database.add_work_shift(uid, "courier", None, 500, 0, 0, 0, 0, 0, 1)
            order_id = upload(uid)
            self.assertTrue(database.set_work_order_cash_cost(uid, order_id, 1234))
            self.assertTrue(database.list_order_history(uid, order_id))
        sessions = Sessions()
        token = sessions.offer(123456, ["synthetic"])
        other_token = sessions.offer(654321, ["synthetic"])
        sessions.discard_owner(123456)
        self.assertIsNone(sessions.take_upload(token, 123456))
        self.assertIsNotNone(sessions.take_upload(other_token, 654321))
        async def preview():
            response = await self.client.get(path, headers=headers)
            return (await response.json())["version"]
        async def clear(version, **extra):
            return (await self.client.post(path, headers=headers, json={
                "version": version, "confirm": "УДАЛИТЬ", **extra})).status
        v = await preview()
        self.assertEqual(await clear(v, user_id=654321), 400)
        self.assertEqual(await clear(v, confirm=""), 400)
        self.assertEqual(await clear(database.own_order_history(654321)["version"]), 409)
        database.create_work_order_candidate(123456, "taxi", "2"*64, parsed, 801)
        self.assertEqual(await clear(v), 409)
        v = await preview()
        with closing(sqlite3.connect(self.db_path)) as conn:
            def snapshot(uid):
                return {table: conn.execute(f"SELECT * FROM {table} WHERE user_id=?", (uid,)).fetchall()
                        for table in ("work_orders","work_order_candidates","work_order_history","work_shifts",
                                      "order_rewards","xp_events","user_subscriptions","product_events","driver_profiles")}
            conn.execute("INSERT INTO order_rewards(user_id,claimed_at,redeemed_at) VALUES (123456,'test','test')")
            conn.execute("""CREATE TRIGGER simulate_failure BEFORE DELETE ON work_orders
                         BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
            conn.commit()
            before, theirs = snapshot(123456), snapshot(654321)
            with self.assertRaises(sqlite3.IntegrityError):
                database.own_order_history(123456, v)
            self.assertEqual(snapshot(123456), before)
            conn.execute("DROP TRIGGER simulate_failure")
            conn.commit()
            self.assertEqual(await clear(v), 200)
            after = snapshot(123456)
            self.assertEqual(snapshot(654321), theirs)
            for key in ("work_orders","work_order_history","work_order_candidates"):
                self.assertEqual(after[key], [])
            for key in ("order_rewards","xp_events","user_subscriptions","driver_profiles"):
                self.assertEqual(after[key], before[key])
            self.assertEqual(len(after["work_shifts"]), 1)
            self.assertNotIn("screenshot_orders", after["work_shifts"][0])
            self.assertEqual(database.get_subscription_access(123456), original)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM product_events WHERE user_id=123456 AND event_type='order_confirmed'").fetchone()[0], 0)
            upload(123456)
            self.assertEqual(await clear(v), 409)
            self.assertEqual(len(snapshot(123456)["work_orders"]), 1)
            self.assertEqual(snapshot(123456)["xp_events"], before["xp_events"])

    async def test_launch_ocr_reconciliation_and_retries(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(work_type="courier")
        now = database.get_moscow_time()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        shift_id = database.add_work_shift(
            123456, "courier", None, 1000, 0, 200, 0, 0, 0, 2,
            distance_km=10, orders_count=1, orders_count_known=True, cash_expenses_known=True,
            work_date=now.date().isoformat(),
        )
        parsed = screenshot_orders.parse_order_text(
            "Статус: Завершён\nОплата за заказ: 1000 ₽\nРасстояние: 10 км"
        )
        parsed.update(origin_address="TEST-HOUSE", destination_address="TEST-RECIPIENT",
                      ocr_text="TEST-PHONE", external_order_number="TEST-ORDER")
        parsed["field_confidence"]["TEST-RECIPIENT"] = 0.9
        parsed["courier_demand"] = dict(courier_bonus.snapshot([], parsed), district="Арбат",
                                        destination_address="TEST-RECIPIENT")
        candidate = database.create_work_order_candidate(123456, "courier", "1"*64, parsed, 800)
        with sqlite3.connect(config.DB_PATH) as conn:
            raw = conn.execute("SELECT parsed_data FROM work_order_candidates WHERE id=?",
                               (candidate["candidate_id"],)).fetchone()[0]
        self.assertNotIn("TEST-", raw)
        self.assertIsNone(json.loads(raw)["courier_demand"]["district"])
        results = await asyncio.gather(*(
            asyncio.to_thread(database.confirm_work_order_candidate, candidate["candidate_id"], 123456)
            for _ in range(5)
        ))
        self.assertTrue(all(item["saved"] for item in results))
        self.assertEqual(len({item["order_id"] for item in results}), 1)
        order_id = results[0]["order_id"]
        with sqlite3.connect(config.DB_PATH) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM xp_events WHERE event_key = ?",
                             (f"work_order:{order_id}",)).fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT external_order_number, origin_address, ocr_text FROM work_orders WHERE id=?",
                             (order_id,)).fetchone(), (None, None, "")
            )
        before = database.get_work_summary(123456, "courier", start)
        self.assertEqual(before["gross_income"], 1000)
        self.assertIsNone(before["net_income"])
        self.assertEqual(before["orders_needing_reconciliation"], 1)
        response = await self.client.post(
            f"/api/orders/{order_id}/reconcile", headers=headers,
            json={"mode": "included", "shift_id": shift_id},
        )
        self.assertEqual(response.status, 200)
        after = database.get_work_summary(123456, "courier", start)
        self.assertEqual(
            tuple(after[key] for key in ("gross_income", "net_income", "hours_worked", "distance_km", "orders_count")),
            (1000, 800, 2, 10, 1),
        )

    async def test_launch_ocr_weak_matches_and_unknown_values(self):
        import database

        await self.complete_onboarding(work_type="taxi")
        today = database.get_moscow_time().replace(hour=0, minute=0, second=0, microsecond=0)
        parsed = screenshot_orders.parse_order_text("Оплата за заказ: 111 ₽\nРасстояние: 1 км")
        for n in range(2):
            candidate = database.create_work_order_candidate(
                123456, "taxi", str(n + 2)*64, parsed, 900+n,
                (today - timedelta(days=n)).strftime("%Y-%m-%d %H:%M:%S"),
            )
            denied = database.confirm_work_order_candidate(candidate["candidate_id"], 123456)
            self.assertEqual(denied["reason"], "completion_required")
            accepted = database.confirm_work_order_candidate(
                candidate["candidate_id"], 123456, confirmed_completed=True
            )
            self.assertTrue(accepted["saved"])
            self.assertEqual(accepted["order"]["work_date_source"], "upload")
        summary = database.get_work_summary(123456, "taxi", today - timedelta(days=1))
        self.assertEqual(summary["gross_income"], 222)
        self.assertEqual(summary["orders_count"], 2)
        self.assertIsNone(summary["net_income"])
        self.assertIsNone(summary["average_per_hour"])

        order = database.get_work_orders(123456, "taxi", 1)[0]
        headers = {"X-Telegram-Init-Data": self.init_data}
        response = await self.client.post(
            f"/api/orders/{order['id']}/reconcile", json={"cash_cost_kopeks": 0}, headers=headers
        )
        self.assertEqual(response.status, 200)
        day_summary = database.get_work_summary(123456, "taxi", today)
        self.assertEqual(day_summary["net_income"], 111)
        self.assertIsNone(day_summary["average_per_hour"])

    async def test_launch_public_documents_and_consent_versions(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        await self.complete_onboarding(work_type="taxi")
        headers = {"X-Telegram-Init-Data": self.init_data}
        with TemporaryDirectory() as directory, patch.object(config, "LEGAL_DOCUMENTS_DIR", directory):
            file = Path(directory) / "geolocation.json"
            doc = {"approved": True, "title": "Synthetic", "effective_date": "2020-01-01",
                   "version": "1", "text": "<PRIVATE synthetic test>"}
            file.write_text(json.dumps(doc), encoding="utf-8")
            public = await self.client.get("/legal/geolocation")
            self.assertEqual(public.status, 200)
            self.assertIn("&lt;PRIVATE synthetic test&gt;", await public.text())
            self.assertEqual((await self.client.get("/legal/terms")).status, 503)
            endpoint = "/api/privacy/consents"
            payload = {"document": "geolocation", "version": "1", "action": "accepted"}
            response = await self.client.post(endpoint, headers=headers, json=payload)
            self.assertEqual(response.status, 200)
            state = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertTrue(state["geolocation"]["accepted"])
            doc["version"] = "2"
            file.write_text(json.dumps(doc), encoding="utf-8")
            state = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertFalse(state["geolocation"]["accepted"])
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 409)
            self.assertEqual((await self.client.get("/api/dashboard?work_type=taxi", headers=headers)).status, 200)

    async def test_ocr_album_consent_and_courier_observation_lifecycle(self):
        import io
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from aiogram import types
        import bot as telegram
        import database

        await self.complete_onboarding(work_type="courier")
        headers = {"X-Telegram-Init-Data": self.init_data}
        foreign = {"X-Telegram-Init-Data": signed_init_data({"id": 654321}, config.BOT_TOKEN, int(time.time()))}
        await self.complete_onboarding(headers=foreign, work_type="courier")
        profile = database.get_driver_profile(123456, "courier")
        database.save_driver_profile(123456, {**profile, "base_bonus_level": "bronze"})
        now = datetime(2027, 1, 14, 14, 0)
        observed = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        chat = {"id": 123456, "type": "private"}
        user = {"id": 123456, "is_bot": False, "first_name": "Synthetic"}
        callbacks = 0

        async def message(number, **extra):
            await telegram.dp.feed_update(telegram.bot, types.Update.model_validate({
                "update_id": number,
                "message": {"chat": chat, "from": user, "message_id": number,
                            "date": int(time.time()), **extra},
            }))

        async def callback(data):
            nonlocal callbacks
            callbacks += 1
            await telegram.dp.feed_update(telegram.bot, types.Update.model_validate({
                "update_id": 20 + callbacks, "callback_query": {
                    "id": str(callbacks), "from": user, "chat_instance": "sandbox", "data": data,
                    "message": {"chat": chat, "message_id": 20, "date": int(time.time())},
                },
            }))

        async def upload(album, number):
            for offset, file in enumerate(("earnings", "bonus")):
                await message(number + offset, media_group_id=album, photo=[
                    {"file_id": file, "file_unique_id": file, "width": 100, "height": 100},
                ])
            await asyncio.gather(*tuple(telegram._pending_order_album_tasks.values()))

        real_ocr = screenshot_orders.run_ocr

        def recognize(data):
            caption = {
                b"earnings": f"Яндекс Про\nСтатус: Завершён\nОплата за заказ: 540 ₽\nЗавершение: {observed}\nОткуда: район {config.MOSCOW_DISTRICTS[0]}\nTEST-PRIVATE-PICKUP",
                b"bonus": "+25%\nРасстояние: 4 км\nКуда: TEST-DELIVERY-RECIPIENT",
            }[data]
            if os.getenv("MOVENTA_TEST_REAL_OCR") == "1":
                from PIL import Image, ImageDraw, ImageFont
                image = Image.new("RGB", (1500, 450), "white")
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 46)
                ImageDraw.Draw(image).multiline_text((40, 45), caption, font=font, fill="black", spacing=20)
                buffer = io.BytesIO()
                image.save(buffer, format="PNG")
                return real_ocr(buffer.getvalue())
            return {"available": True, "confidence": 0.99, "text": caption}

        with patch.object(config, "get_moscow_time", return_value=now), patch.object(
            database, "get_moscow_time", return_value=now,
        ), patch.object(config, "LEGAL_DOCUMENTS_DIR", self.temp_dir.name), patch.object(
            types.Message, "answer", new_callable=AsyncMock,
        ) as answer, patch.object(types.Message, "edit_text", new_callable=AsyncMock), patch.object(
            types.CallbackQuery, "answer", new_callable=AsyncMock,
        ), patch.object(telegram, "ORDER_ALBUM_DEBOUNCE_SECONDS", 0.01), patch.object(
            telegram.bot, "get_file", new=AsyncMock(side_effect=lambda file: SimpleNamespace(file_path=file)),
        ) as get_file, patch.object(
            telegram.bot, "download_file", new=AsyncMock(side_effect=lambda file: io.BytesIO(file.encode())),
        ), patch.object(screenshot_orders, "run_ocr", side_effect=recognize) as ocr:
            doc = {"approved": False, "title": "Synthetic OCR", "version": "sample-1",
                   "effective_date": "2020-01-01", "text": "Synthetic test only"}
            path = Path(self.temp_dir.name, "ocr.json")
            path.write_text(json.dumps(doc), encoding="utf-8")
            self.assertEqual((await self.client.get("/legal/ocr")).status, 503)
            await upload("before-approval", 1)
            self.assertIn("распознать эти снимки прямо в чате", answer.await_args.args[0])
            self.assertEqual(get_file.await_count, 0)
            markup = answer.await_args.kwargs["reply_markup"]
            self.assertTrue(all(button.url is None for row in markup.inline_keyboard for button in row))
            self.assertTrue(any((button.callback_data or "").startswith("chat_ocr:read:")
                                for row in markup.inline_keyboard for button in row))

            doc["approved"] = True
            path.write_text(json.dumps(doc), encoding="utf-8")
            self.assertEqual((await self.client.get("/legal/ocr")).status, 200)
            endpoint = "/api/privacy/consents"
            state = (await (await self.client.get(endpoint, headers=headers)).json())["ocr"]
            self.assertFalse(state["accepted"])
            self.assertEqual(state["effective_date"], "2020-01-01")
            await upload("before-consent", 3)
            self.assertEqual(get_file.await_count, 0)
            keyboard = answer.await_args.kwargs["reply_markup"].inline_keyboard
            buttons = [button for row in keyboard for button in row]
            skip = next(button.callback_data for button in buttons if "skip" in (button.callback_data or ""))
            old_accept = next(button.callback_data for button in buttons if "accept" in (button.callback_data or ""))
            await callback(skip)
            self.assertIsNone(database.last_consent(123456, "ocr"))
            doc["version"] = "sample-2"
            path.write_text(json.dumps(doc), encoding="utf-8")
            await callback(old_accept)
            self.assertIsNone(database.last_consent(123456, "ocr"))
            await callback(f"ocr_consent:accept:{telegram._ocr_document_stamp(doc)}")
            state = (await (await self.client.get(endpoint, headers=headers)).json())["ocr"]
            self.assertTrue(state["accepted"])

            await upload("allowed", 5)
            self.assertEqual(get_file.await_count, 2)
            self.assertEqual(ocr.call_count, 2)
            keyboard = answer.await_args.kwargs["reply_markup"].inline_keyboard
            candidate_id = keyboard[1][0].callback_data.split(":")[1]
            draft_path = f"/api/order-candidates/{candidate_id}"
            await upload("allowed", 7)
            with closing(sqlite3.connect(config.DB_PATH)) as conn:
                stored_drafts = conn.execute("SELECT parsed_data FROM work_order_candidates").fetchall()
                self.assertEqual(len(stored_drafts), 1)
                self.assertNotIn("TEST-PRIVATE-PICKUP", stored_drafts[0][0])
                self.assertNotIn("TEST-DELIVERY-RECIPIENT", stored_drafts[0][0])
            draft = await (await self.client.get(draft_path, headers=headers)).json()
            self.assertNotIn("TEST-PRIVATE-PICKUP", json.dumps(draft))
            self.assertNotIn("TEST-DELIVERY-RECIPIENT", json.dumps(draft))
            self.assertIsNone(draft["courier_demand"]["district"])
            self.assertEqual(draft["pickup_suggestion"], config.MOSCOW_DISTRICTS[0])
            self.assertEqual(draft["courier_demand"]["ocr_ambiguous_percent"], 25)
            self.assertIsNone(draft["courier_demand"]["demand_pp"])
            self.assertEqual((await self.client.get(draft_path, headers=foreign)).status, 403)
            district = config.MOSCOW_DISTRICTS[0]
            details = {"gross_payment_amount_kopeks": draft["gross_payment_amount_kopeks"],
                       "completed_at": observed, "distance_km": 4,
                       "demand_context": {"district": district, "format": "combined",
                                          "program": "moscow_rating", "order_level": "bronze"}, "revision": draft["revision"]}
            for bad in ({"base_override": -1}, {"district": "TEST-RECIPIENT"},
                        {"destination_address": "TEST-RECIPIENT"}, {"demand_pp": 100},
                        {"order_level": []}, {"program": "unknown"}, {"format": "guess"}):
                rejected = await self.client.patch(draft_path, headers=headers,
                                                   json={**details, "demand_context": bad})
                self.assertEqual(rejected.status, 400)
            changed = await self.client.patch(draft_path, headers=headers, json=details)
            self.assertEqual(changed.status, 200)
            confirm = {"completed": True, "revision": (await changed.json())["revision"]}
            saved = (await (await self.client.post(draft_path, headers=headers, json=confirm)).json())["order"]
            repeated = (await (await self.client.post(draft_path, headers=headers, json=confirm)).json())["order"]
            self.assertEqual(saved["id"], repeated["id"])
            self.assertEqual(saved["gross_payment_amount_kopeks"], 54000)
            profile = database.get_driver_profile(123456, "courier")
            database.save_driver_profile(123456, {**profile, "base_bonus_level": "platinum"})
            self.assertEqual(database.get_courier_ocr_demand(123456, now)[0]["median_pp"], 15)
            self.assertEqual(saved["courier_demand"]["district_source"], "ocr_pickup_confirmed")
            legacy = dict(saved["courier_demand"], destination_address="TEST-RECIPIENT")
            legacy.pop("district_source")
            with sqlite3.connect(config.DB_PATH) as conn:
                conn.execute("UPDATE work_orders SET courier_demand=? WHERE id=?", (json.dumps(legacy), saved["id"]))
            self.assertEqual(database.get_courier_ocr_demand(123456, now), [])
            exposed = (await (await self.client.get(f"/api/orders/{saved['id']}", headers=headers)).json())["order"]
            self.assertIsNone(exposed["courier_demand"]["district"])
            self.assertNotIn("TEST-RECIPIENT", json.dumps(exposed))
            with sqlite3.connect(config.DB_PATH) as conn:
                conn.execute("UPDATE work_orders SET courier_demand=? WHERE id=?",
                             (json.dumps(saved["courier_demand"]), saved["id"]))
            self.assertEqual(database.get_courier_ocr_demand(654321, now), [])
            self.assertEqual(database.get_courier_ocr_demand(123456, now + timedelta(hours=73)), [])
            dashboard = await self.client.get("/api/dashboard?work_type=courier", headers=headers)
            self.assertEqual((await dashboard.json())["courier_order_demand"][0]["orders"], 1)
            taxi = await self.client.get("/api/dashboard?work_type=taxi", headers=headers)
            self.assertEqual((await taxi.json())["courier_order_demand"], [])

            order_path = f"/api/orders/{saved['id']}"
            revised = await self.client.patch(order_path, headers=headers, json={
                **details, "revision": saved["revision"], "demand_context": {"base_override": 25},
            })
            self.assertEqual(revised.status, 200)
            result = (await revised.json())["order"]
            self.assertEqual(result["gross_payment_amount_kopeks"], 54000)
            self.assertEqual(database.get_courier_ocr_demand(123456, now)[0]["median_pp"], 0)
            moved = await self.client.patch(order_path, headers=headers, json={
                **details, "completed_at": "2027-01-15 00:00:00", "revision": result["revision"],
                "demand_context": {"base_override": None},
            })
            self.assertEqual(moved.status, 400)  # Future order time is rejected at the API.
            outside = await self.client.patch(order_path, headers=headers, json={
                **details, "revision": result["revision"],
                "demand_context": {"program": "outside_moscow", "base_override": 10},
            })
            self.assertEqual(outside.status, 200)
            outside_order = (await outside.json())["order"]
            self.assertEqual(outside_order["courier_demand"]["demand_pp"], 15)
            self.assertEqual(database.get_courier_ocr_demand(123456, now), [])
            restored = await self.client.patch(order_path, headers=headers, json={
                **details, "revision": outside_order["revision"],
                "demand_context": {"program": "moscow_rating", "base_override": None},
            })
            self.assertEqual(restored.status, 200)
            self.assertEqual(database.get_courier_ocr_demand(123456, now)[0]["median_pp"], 15)
            cancelled = await self.client.delete(order_path, headers=headers, json={
                "confirm": True, "revision": (await restored.json())["order"]["revision"],
            })
            self.assertEqual(cancelled.status, 200)
            self.assertEqual(database.get_courier_ocr_demand(123456, now), [])
            with closing(sqlite3.connect(config.DB_PATH)) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM xp_events WHERE event_key = ?",
                                              (f"work_order:{saved['id']}",)).fetchone()[0], 1)
            await callback(f"ocr_consent:revoke:{telegram._ocr_button_stamp(doc['version'])}")
            self.assertEqual(database.last_consent(123456, "ocr"), ("sample-2", "revoked"))
            get_file.reset_mock()
            await upload("revoked", 9)
            get_file.assert_not_awaited()

    async def test_chat_ocr_ignores_recipient_and_records_real_demand(self):
        import bot as telegram
        import database
        import chat_ocr_preview
        from aiogram import types
        from unittest.mock import AsyncMock, patch
        from types import SimpleNamespace
        import io
        import time

        await self.complete_onboarding(work_type="courier")
        profile = database.get_driver_profile(123456, "courier")
        database.save_driver_profile(123456, {**profile, "base_bonus_level": "bronze"})
        test_today = datetime(2026, 12, 28, 12, 0)
        district = config.MOSCOW_DISTRICTS[0]
        chat = {"id": 123456, "type": "private"}
        user = {"id": 123456, "is_bot": False, "first_name": "Synthetic"}
        count = 0

        async def submit_photo(fileid, index):
            await telegram.dp.feed_update(telegram.bot, types.Update.model_validate({
                "update_id": index, "message": {"chat": chat, "from": user, "message_id": index,
                "date": int(time.time()), "media_group_id": "anonymized-album", "photo": [
                    {"file_id": fileid, "file_unique_id": fileid, "width": 100, "height": 100}
                ]},
            }))

        async def click(data, sender=user, where=chat):
            nonlocal count
            count += 1
            await telegram.dp.feed_update(telegram.bot, types.Update.model_validate({
                "update_id": 60+count, "callback_query": {"id": str(count), "from": sender,
                    "chat_instance": "synthetic", "data": data,
                    "message": {"chat": where, "message_id": 20, "date": int(time.time())}},
            }))

        with patch.object(config, "get_moscow_time", return_value=test_today), patch.object(database, "get_moscow_time", return_value=test_today), patch.object(config, "LEGAL_DOCUMENTS_DIR", ""), patch.object(telegram, "_chat_ocr_sessions", chat_ocr_preview.Sessions()), \
                patch.object(types.Message, "answer", new_callable=AsyncMock) as answer, \
                patch.object(types.Message, "edit_text", new_callable=AsyncMock), \
                patch.object(types.CallbackQuery, "answer", new_callable=AsyncMock), \
                patch.object(telegram.bot, "get_file", new=AsyncMock(side_effect=lambda f: SimpleNamespace(file_path=f, file_size=20))) as get_file, \
                patch.object(telegram.bot, "download_file", new=AsyncMock(side_effect=lambda f: io.BytesIO(f.encode()))), \
                patch.object(chat_ocr_preview, "recognize_image", side_effect=lambda data:
                             f"Яндекс Про\nОткуда: район {district}\nКуда: TEST-RECIPIENT\nТелефон: +7 999 123-45-67\nОплата за заказ\n224,26 ₽\nДоплата 75%\nЗа заказ • 60%\nЗа рейтинг • 15%" if data == b"financial" else "Расстояние\n2 км\nЗавершение\n2026.12.28 10:30") as recognize:
            await submit_photo("financial", 100)
            await submit_photo("distance", 101)
            await asyncio.gather(*tuple(telegram._pending_order_album_tasks.values()))
            get_file.assert_not_awaited()
            button = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertTrue(button.callback_data.startswith("chat_ocr:read:"))
            await click(button.callback_data, {"id": 654321, "is_bot": False, "first_name": "Other"},
                        {"id": 654321, "type": "private"})
            get_file.assert_not_awaited()
            await click(button.callback_data)
            self.assertEqual(get_file.await_count, 2)
            self.assertIn("224,26 ₽", answer.await_args.args[0])
            self.assertIn("2 км", answer.await_args.args[0])
            self.assertIn("60 п.п.", answer.await_args.args[0])
            self.assertIn("Уровень взят из этого заказа", answer.await_args.args[0])
            self.assertNotIn("TEST-RECIPIENT", answer.await_args.args[0])
            save = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            await click(save)
            await click(save)
            with sqlite3.connect(config.DB_PATH) as conn:
                rows = conn.execute("SELECT source, gross_payment_amount_kopeks, distance_km, cash_cost_kopeks, image_sha256, origin_address, destination_address, ocr_text, external_order_number, courier_demand FROM work_orders WHERE user_id = ?", (123456,)).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][:9], ("telegram_screenshot", 22426, 2.0, None, None, None, None, "", None))
                observation = json.loads(rows[0][9])
                self.assertEqual(observation["demand_pp"], 60)
                self.assertEqual(observation["district"], district)
                self.assertEqual(observation["order_level"], "silver")
                self.assertNotIn("TEST-RECIPIENT", rows[0][9])
                self.assertEqual(conn.execute("SELECT count(*) FROM work_order_candidates").fetchone()[0], 0)
            self.assertEqual(database.get_driver_profile(123456, "courier")["base_bonus_level"], "bronze")
            self.assertIsNone(database.last_consent(123456, "ocr"))
            self.assertEqual(database.get_courier_ocr_demand(123456, test_today)[0]["median_pp"], 60)

            # Simulate an old row whose district was never captured.
            with sqlite3.connect(config.DB_PATH) as conn:
                order_id, revision = conn.execute("SELECT id, revision FROM work_orders").fetchone()
                observation.update(district=None, district_source=None)
                conn.execute("UPDATE work_orders SET courier_demand = ?, pickup_district = NULL, pickup_district_source = NULL WHERE id = ?",
                             (json.dumps(observation), order_id))
            self.assertEqual(database.get_courier_ocr_demand(123456, test_today), [])
            headers = {"X-Telegram-Init-Data": self.init_data}
            edited = await self.client.patch(f"/api/orders/{order_id}", headers=headers, json={
                "revision": revision, "gross_payment_amount_kopeks": 22426,
                "cash_cost_kopeks": None, "distance_km": 2,
                "completed_at": "2026-12-28 10:30:00", "entered_work_date": "2026-12-28",
                "demand_context": {"district": "Раменки"},
            })
            self.assertEqual(edited.status, 200, await edited.text())
            dashboard = await self.client.get("/api/dashboard?work_type=courier", headers=headers)
            samples = (await dashboard.json())["courier_order_demand"]
            self.assertEqual([(row["district"], row["orders"], row["median_pp"]) for row in samples],
                             [("Раменки", 1, 60)])
            with sqlite3.connect(config.DB_PATH) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM work_orders").fetchone()[0], 1)

            for number, amount, bonus in ((110, "94,34", ""), (120, "302,67", "Доплата 75%\nЗа заказ 60%\nЗа рейтинг 15%")):
                recognize.side_effect = lambda data: (
                    f"Яндекс Про\nОткуда: район Раменки\nКуда: район Арбат\nОплата за заказ: {amount} ₽\n{bonus}"
                    if data == b"financial" else f"Расстояние: 4 км\nЗавершение: 28.12.2026 {number // 10 - 2}:20"
                )
                await submit_photo("financial", number)
                await submit_photo("distance", number + 1)
                await asyncio.gather(*tuple(telegram._pending_order_album_tasks.values()))
                await click(answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)
                self.assertIn("Район забора: Раменки", answer.await_args.args[0])
                buttons = [button for row in answer.await_args.kwargs["reply_markup"].inline_keyboard for button in row]
                choice = next(button.callback_data for button in buttons
                              if (button.callback_data or "").startswith("chat_ocr:save_no_demand:"))
                await click(choice)
                await click(choice)
            with sqlite3.connect(config.DB_PATH) as conn:
                rows = conn.execute("""SELECT id, revision, pickup_district, pickup_district_source, courier_demand
                                       FROM work_orders WHERE id <> ? ORDER BY id""", (order_id,)).fetchall()
            self.assertEqual([row[2:] for row in rows],
                             [("Раменки", "ocr_pickup_confirmed", None)] * 2)
            old_id, old_revision, *_ = rows[0]
            revised = await self.client.patch(f"/api/orders/{old_id}", headers=headers, json={
                "revision": old_revision, "gross_payment_amount_kopeks": 9434, "cash_cost_kopeks": None,
                "distance_km": 4, "completed_at": "2026-12-28 09:20:00",
                "entered_work_date": "2026-12-28", "demand_context": {"district": "Арбат"},
            })
            self.assertEqual(revised.status, 200, await revised.text())
            edited_order = (await revised.json())["order"]
            self.assertEqual(edited_order["pickup_district"], "Арбат")
            self.assertEqual(edited_order["pickup_district_source"], "manual_pickup")
            self.assertIsNone(edited_order["courier_demand"])
            observed = database.get_courier_ocr_demand(123456, test_today)
            self.assertEqual([(item["district"], item["orders"]) for item in observed], [("Раменки", 1)])

    async def test_order_lifecycle_manual_edit_and_cancel(self):
        import database
        import uuid

        await self.complete_onboarding(work_type="courier")
        headers = {"X-Telegram-Init-Data": self.init_data}
        other_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": 654321}, config.BOT_TOKEN, int(time.time())
        )}
        await self.complete_onboarding(headers=other_headers, work_type="courier")
        now = database.get_moscow_time()
        today, yesterday = now.date(), now.date() - timedelta(days=1)
        start = datetime.combine(today, datetime.min.time())
        payload = {"work_type": "courier", "completed": True, "request_key": str(uuid.uuid4()),
                   "entered_work_date": today.isoformat(), "gross_payment_amount_kopeks": 12500,
                   "cash_cost_kopeks": 500, "distance_km": 3}
        responses = await asyncio.gather(*(
            self.client.post("/api/orders/manual", headers=headers, json=payload) for _ in range(2)
        ))
        results = [await response.json() for response in responses]
        self.assertTrue(all(result["saved"] for result in results))
        order = results[0]["order"]
        self.assertEqual(order["id"], results[1]["order"]["id"])
        self.assertNotIn("manual_request_key", order)
        self.assertEqual(database.get_work_summary(123456, "courier", start)["net_income"], 120)

        path = f"/api/orders/{order['id']}"
        edited = {**payload, "revision": order["revision"], "gross_payment_amount_kopeks": 15000,
                  "entered_work_date": yesterday.isoformat(), "cash_cost_kopeks": 0}
        self.assertEqual((await self.client.patch(path, headers=other_headers, json=edited)).status, 404)
        self.assertEqual((await self.client.get(path, headers=other_headers)).status, 404)
        result = await self.client.patch(path, headers=headers, json=edited)
        self.assertEqual(result.status, 200)
        moved = (await result.json())["order"]
        self.assertEqual(database.get_work_summary(123456, "courier", start)["gross_income"], 0)
        earlier = database.get_work_summary(123456, "courier", start - timedelta(days=1))
        self.assertEqual((earlier["gross_income"], earlier["net_income"], earlier["orders_count"]), (150, 150, 1))
        self.assertEqual((await self.client.patch(path, headers=headers, json=edited)).status, 409)

        cancel = {"confirm": True, "revision": moved["revision"]}
        self.assertEqual((await self.client.delete(path, headers=other_headers, json=cancel)).status, 404)
        for _ in range(2):
            result = await self.client.delete(path, headers=headers, json=cancel)
            self.assertEqual((await result.json())["order"]["verification_status"], "cancelled")
        after = database.get_work_summary(123456, "courier", start - timedelta(days=1))
        self.assertEqual((after["gross_income"], after["orders_count"]), (0, 0))
        retry = await self.client.post("/api/orders/manual", headers=headers, json=payload)
        self.assertEqual((await retry.json())["reason"], "original_cancelled")
        history = (await (await self.client.get(path, headers=headers)).json())["history"]
        self.assertEqual([event["action"] for event in history], ["cancelled", "edited"])
        self.assertEqual(history[1]["before_data"]["gross_payment_amount_kopeks"], 12500)
        self.assertEqual(history[1]["after_data"]["gross_payment_amount_kopeks"], 15000)
        listings = await (await self.client.get("/api/orders?include_cancelled=1", headers=headers)).json()
        self.assertEqual(listings["orders"][0]["verification_status"], "cancelled")
        self.assertEqual(listings["summary"]["order_count"], 0)
        with sqlite3.connect(config.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM xp_events WHERE event_key = ?",
                                         (f"work_order:{order['id']}",)).fetchone()[0], 1)

    async def test_rewards_follow_eligible_orders_and_claim_once_per_account(self):
        import uuid
        import database

        endpoint = "/api/rewards"
        headers = {"X-Telegram-Init-Data": self.init_data}
        self.assertEqual((await self.client.get(endpoint)).status, 401)
        await self.client.get("/api/profile", headers=headers)
        self.assertEqual((await self.client.get(endpoint, headers=headers)).status, 403)
        await self.complete_onboarding(work_type="taxi")

        async def snapshot():
            response = await self.client.get(endpoint, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            return await response.json()

        empty = {"count": 0, "target": 15, "award": 1000, "price": 1000, "balance": 0,
                 "claimed_at": None, "redeemed_at": None, "frame_enabled": False, "suspended": False}
        self.assertEqual(await snapshot(), empty)
        for enabled in (True, 1):
            response = await self.client.post(endpoint + "/frame", headers=headers, json={"enabled": enabled})
            self.assertEqual(response.status, 409 if enabled is True else 400)

        today = database.get_moscow_time().date()
        shift_id = database.add_work_shift(123456, "taxi", None, 500, 0, 0, 0, 0, 0, 1,
                                           orders_count=30, orders_count_known=True)
        candidate = database.create_work_order_candidate(
            123456, "courier", "a" * 64, {"status": "completed", "gross_payment_amount_kopeks": 12345}, 441,
        )
        self.assertTrue(candidate["candidate_id"])
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(
                """INSERT INTO work_orders (user_id, work_type, status, gross_payment_amount_kopeks,
                                            verification_status, registered_at, work_date)
                   VALUES (123456, 'courier', ?, ?, 'confirmed', ?, ?)""",
                [(status, gross, today.isoformat(), today.isoformat())
                 for status, gross in (("unknown", 10000), ("completed", 0))],
            )
        self.assertEqual(await snapshot(), empty)

        async def submit(index):
            payload = {"request_key": str(uuid.uuid4()), "completed": True,
                       "work_type": "taxi" if index % 2 == 0 else "courier",
                       "entered_work_date": (today - timedelta(days=index)).isoformat(),
                       "gross_payment_amount_kopeks": 10000 + index}
            response = await self.client.post("/api/orders/manual", headers=headers, json=payload)
            self.assertEqual(response.status, 200, await response.text())
            return payload, (await response.json())["order"]

        records = [await submit(index) for index in range(15)]
        self.assertEqual((await snapshot())["count"], 14)
        hold = await self.client.post(endpoint + "/claim", headers=headers)
        self.assertEqual(hold.status, 409)
        self.assertEqual(await hold.json(), {"reason": "not_enough_orders"})
        path = f"/api/orders/{records[0][1]['id']}"
        response = await self.client.post(path + "/reconcile", headers=headers,
                                          json={"mode": "included", "shift_id": shift_id, "revision": 0})
        self.assertEqual(response.status, 200)
        retry = await self.client.post("/api/orders/manual", headers=headers, json=records[0][0])
        self.assertEqual((await retry.json())["order"]["id"], records[0][1]["id"])
        self.assertEqual((await snapshot())["count"], 15)
        self.assertEqual((await self.client.post(endpoint + "/redeem", headers=headers)).status, 409)

        async def repeat(action):
            responses = await asyncio.gather(*(
                self.client.post(endpoint + "/" + action, headers=headers) for _ in range(3)
            ))
            self.assertTrue(all(response.status == 200 for response in responses))
            results = [await response.json() for response in responses]
            self.assertTrue(all(result == results[0] for result in results))
            return results[0]

        claimed = await repeat("claim")
        self.assertEqual(claimed["balance"], 1000)
        self.assertIsNotNone(datetime.fromisoformat(claimed["claimed_at"]).utcoffset())
        redeemed = await repeat("redeem")
        self.assertEqual(redeemed["claimed_at"], claimed["claimed_at"])
        self.assertIsNotNone(datetime.fromisoformat(redeemed["redeemed_at"]).utcoffset())
        self.assertEqual(redeemed["balance"], 0)
        self.assertTrue(redeemed["frame_enabled"])
        self.assertEqual(await snapshot(), redeemed)

        async def set_frame(enabled):
            response = await self.client.post(endpoint + "/frame", headers=headers, json={"enabled": enabled})
            self.assertEqual(response.status, 200)
            self.assertIs((await response.json())["frame_enabled"], enabled)

        await set_frame(False)
        self.assertFalse((await repeat("redeem"))["frame_enabled"])
        await set_frame(True)

        payload, order = records[1]
        path = f"/api/orders/{order['id']}"
        edited = await self.client.patch(path, headers=headers,
                                         json={**payload, "revision": 0, "gross_payment_amount_kopeks": 9999})
        self.assertEqual(edited.status, 200)
        self.assertEqual(await snapshot(), redeemed)
        for _ in range(2):
            cancelled = await self.client.delete(path, headers=headers, json={"confirm": True, "revision": 1})
            self.assertEqual(cancelled.status, 200)
        suspended = {**redeemed, "count": 14, "suspended": True, "frame_enabled": False}
        self.assertEqual(await snapshot(), suspended)
        self.assertEqual((await self.client.post(endpoint + "/frame", headers=headers, json={"enabled": True})).status, 409)
        self.assertEqual((await self.client.post(endpoint + "/claim", headers=headers)).status, 409)
        await submit(15)
        self.assertEqual(await snapshot(), redeemed)

        other_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": 654321}, config.BOT_TOKEN, int(time.time())
        )}
        await self.complete_onboarding(headers=other_headers, work_type="courier")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE user_subscriptions SET plan_id = ?, paid_until = ? WHERE user_id = ?",
                         ("premium", int(time.time()) + 86400, 654321))
        response = await self.client.get(endpoint + "?user_id=123456", headers=other_headers)
        self.assertEqual(await response.json(), empty)
        response = await self.client.post(endpoint + "/claim", headers=other_headers, json={"user_id": 123456})
        self.assertEqual(response.status, 409)
        path = "/api/privacy/export"
        response = await self.client.get(path, headers=other_headers)
        self.assertEqual((await response.json())["order_rewards"], [])
        response = await self.client.get(path, headers=headers)
        exported = (await response.json())["order_rewards"]
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["claimed_at"], redeemed["claimed_at"])
        self.assertEqual(exported[0]["redeemed_at"], redeemed["redeemed_at"])
        response = await self.client.post("/api/privacy/delete", headers=headers, json={"confirm": True})
        self.assertEqual(response.status, 200)
        await self.complete_onboarding()
        self.assertEqual(await snapshot(), empty)
        response = await self.client.get(path, headers=headers)
        self.assertEqual((await response.json())["order_rewards"], [])

    async def test_rewards_recheck_account_after_concurrent_deletion(self):
        import database

        await self.complete_onboarding()
        headers = {"X-Telegram-Init-Data": self.init_data}
        original = database.order_reward_snapshot

        def delete_before_write(user_id, action, enabled):
            database.delete_user_data(user_id)
            return original(user_id, action, enabled)

        with patch.object(database, "order_reward_snapshot", side_effect=delete_before_write):
            response = await self.client.post("/api/rewards/frame", headers=headers, json={"enabled": False})
        self.assertEqual(response.status, 403)
        data = database.export_user_data(123456)
        self.assertEqual(data["order_rewards"], [])
        self.assertIsNone(data["user"])

    async def test_order_candidate_editor_reviews_matches_and_keeps_order_private(self):
        from pathlib import Path
        import database
        import uuid

        await self.complete_onboarding(work_type="taxi")
        headers = {"X-Telegram-Init-Data": self.init_data}
        other_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": 654321}, config.BOT_TOKEN, int(time.time())
        )}
        await self.complete_onboarding(headers=other_headers, work_type="taxi")
        today = database.get_moscow_time().date().isoformat()
        manual = {"work_type": "taxi", "completed": True, "request_key": str(uuid.uuid4()),
                  "entered_work_date": today, "gross_payment_amount_kopeks": 9200,
                  "distance_km": 4}
        original = await self.client.post("/api/orders/manual", headers=headers, json=manual)
        original_id = (await original.json())["order"]["id"]
        candidate = database.create_work_order_candidate(
            123456, "taxi", "9" * 64, {"status": "completed", "ocr_text": "PRIVATE SYNTHETIC"}, 441,
        )
        candidate_id = candidate["candidate_id"]
        path = f"/api/order-candidates/{candidate_id}"
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "LEGAL_DOCUMENTS_DIR", directory):
            Path(directory, "ocr.json").write_text(json.dumps({
                "approved": True, "title": "Synthetic OCR", "version": "1",
                "effective_date": "2020-01-01", "text": "Synthetic test document",
            }), encoding="utf-8")
            self.assertEqual((await self.client.get(path, headers=headers)).status, 403)
            for caller in (headers, other_headers):
                accepted = await self.client.post("/api/privacy/consents", headers=caller, json={
                    "document": "ocr", "version": "1", "action": "accepted",
                })
                self.assertEqual(accepted.status, 200)
            self.assertEqual((await self.client.get(path, headers=other_headers)).status, 404)
            self.assertEqual((await self.client.patch(path, headers=other_headers,
                                                       json={**manual, "revision": 0})).status, 404)
            fetched = await (await self.client.get(path, headers=headers)).json()
            self.assertIsNone(fetched["gross_payment_amount_kopeks"])
            self.assertNotIn("ocr_text", fetched)
            change = await self.client.patch(path, headers=headers, json={**manual, "revision": 0})
            self.assertEqual(change.status, 200)
            self.assertEqual((await self.client.post(path, headers=headers,
                                                      json={"completed": True, "revision": 0})).status, 409)
            revision = (await change.json())["revision"]
            conflict = await self.client.post(path, headers=headers, json={"completed": True, "revision": revision})
            self.assertEqual(conflict.status, 409)
            self.assertEqual([row["id"] for row in (await conflict.json())["matches"]], [original_id])
            confirmed = await self.client.post(path, headers=headers, json={"completed": True, "revision": revision,
                                                                             "reviewed_matches": [original_id]})
            saved = (await confirmed.json())["order"]
            self.assertEqual(saved["gross_payment_amount_kopeks"], 9200)
            self.assertNotEqual(saved["id"], original_id)
            retry = await self.client.post(path, headers=headers, json={"completed": True, "revision": revision})
            self.assertEqual((await retry.json())["order"]["id"], saved["id"])
            draft = database.create_work_order_candidate(123456, "taxi", "c" * 64, manual, 442)
            draft_path = f"/api/order-candidates/{draft['candidate_id']}"
            discard = await self.client.delete(draft_path, headers=headers,
                                              json={"confirm": True, "revision": 0})
            self.assertEqual(discard.status, 200)
            self.assertEqual((await self.client.get(draft_path, headers=headers)).status, 404)
            self.assertEqual(len(database.get_work_orders(123456)), 2)
            cancelled = await self.client.delete(f"/api/orders/{saved['id']}", headers=headers,
                                                json={"confirm": True, "revision": 0})
            self.assertEqual(cancelled.status, 200)
            result = await self.client.post(path, headers=headers, json={"completed": True, "revision": revision})
            self.assertEqual((await result.json())["reason"], "original_cancelled")

    async def test_cancelling_included_order_keeps_manual_shift_total(self):
        import database
        import uuid

        await self.complete_onboarding(work_type="taxi")
        now = database.get_moscow_time()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        shift = database.add_work_shift(123456, "taxi", None, 200, 0, 25, 0, 0, 0, 1,
                                        orders_count=1, orders_count_known=True, cash_expenses_known=True)
        headers = {"X-Telegram-Init-Data": self.init_data}
        created = await self.client.post("/api/orders/manual", headers=headers, json={
            "work_type": "taxi", "completed": True, "request_key": str(uuid.uuid4()),
            "entered_work_date": now.date().isoformat(), "gross_payment_amount_kopeks": 20000,
        })
        order = (await created.json())["order"]
        self.assertEqual(order["accounting_status"], "needs_reconciliation")
        path = f"/api/orders/{order['id']}"
        response = await self.client.post(path + "/reconcile", headers=headers,
                                          json={"mode": "included", "shift_id": shift, "revision": 0})
        self.assertEqual(response.status, 200)
        response = await self.client.delete(path, headers=headers, json={"confirm": True, "revision": 1})
        self.assertEqual(response.status, 200)
        summary = database.get_work_summary(123456, "taxi", start)
        self.assertEqual((summary["gross_income"], summary["net_income"], summary["orders_count"]), (200, 175, 1))

    async def test_first_onboarding_accepts_only_current_approved_versions(self):
        from pathlib import Path

        headers = {"X-Telegram-Init-Data": self.init_data}
        payload = {"name": "Synthetic", "work_type": "courier"}
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "LEGAL_DOCUMENTS_DIR", directory):
            def write(name, version):
                record = {"approved": True, "title": name, "version": version,
                          "effective_date": "2020-01-01", "text": "Synthetic document"}
                Path(directory, name + ".json").write_text(json.dumps(record), encoding="utf-8")

            write("terms", "terms-1")
            write("privacy", "privacy-1")
            endpoint = "/api/onboarding"
            docs = (await (await self.client.get(endpoint + "/documents", headers=headers)).json())["documents"]
            self.assertEqual(docs, {"terms_version": "terms-1", "privacy_version": "privacy-1"})
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 409)
            write("privacy", "privacy-2")
            payload["acceptance"] = {**docs, "accepted": True}
            stale = await self.client.post(endpoint, headers=headers, json=payload)
            self.assertEqual(stale.status, 409)
            payload["acceptance"].update((await stale.json())["documents"])
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 409)
            payload["acceptance"]["policy_acknowledged"] = True
            for _ in range(2):
                self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 200)
            with sqlite3.connect(config.DB_PATH) as conn:
                self.assertEqual(conn.execute(
                    "SELECT document_type, version, action, source, privacy_version FROM consent_events"
                ).fetchall(), [("terms", "terms-1", "accepted", "onboarding", "privacy-2")])

    async def test_legal_drafts_fail_closed_and_revocation_survives_document_removal(self):
        import database
        from pathlib import Path

        await self.complete_onboarding()
        headers = {"X-Telegram-Init-Data": self.init_data}
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "LEGAL_DOCUMENTS_DIR", directory):
            path = Path(directory, "ocr.json")
            document = {"approved": False, "title": "OCR", "version": "test1",
                        "effective_date": "2020-01-01", "text": "SYNTHETIC PRIVATE DRAFT"}
            path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual((await self.client.get("/legal")).status, 200)
            public = await self.client.get("/legal/ocr")
            self.assertEqual(public.status, 503)
            self.assertNotIn("SYNTHETIC", await public.text())
            payload = {"document": "ocr", "action": "accepted", "version": "test1"}
            endpoint = "/api/privacy/consents"
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 409)
            document["approved"] = True
            document["text"] = "Адрес оператора [адрес для обращений]"
            path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual((await self.client.get("/legal/ocr")).status, 503)
            document["text"] = "Synthetic approved text"
            path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 200)
            draft = database.create_work_order_candidate(123456, "taxi", "b"*64, {"status": "completed"}, 411)
            path.unlink()
            payload["action"] = "revoked"
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=payload)).status, 200)
            self.assertIsNone(database.get_work_order_candidate(draft["candidate_id"], 123456))
            status = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertTrue(status["ocr"]["revoked"])
            self.assertFalse(status["ocr"]["accepted"])

    async def test_support_request_status_is_private_and_available_with_active_subscription(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(plan_id="premium")
        staff_id = 777700
        staff = {"X-Telegram-Init-Data": signed_init_data({"id": staff_id}, config.BOT_TOKEN, int(time.time()))}
        other = {"X-Telegram-Init-Data": signed_init_data({"id": 777701}, config.BOT_TOKEN, int(time.time()))}
        endpoint = "/api/support/requests"
        staff_endpoint = "/api/admin/support/requests"
        with patch.object(config, "LEGAL_SUPPORT_IDS", (staff_id,)):
            denied = await self.client.post("/api/privacy/delete", headers=headers, json={"confirm": True})
            self.assertEqual(denied.status, 409)
            created = await self.client.post(endpoint, headers=headers, json={"category": "deletion"})
            case_id = (await created.json())["id"]
            replay = await self.client.post(endpoint, headers=headers, json={"category": "deletion"})
            self.assertEqual((await replay.json())["id"], case_id)
            self.assertEqual((await (await self.client.get(endpoint, headers=other)).json())["requests"], [])
            self.assertEqual((await self.client.get(staff_endpoint, headers=other)).status, 403)
            changed = await self.client.patch(f"{staff_endpoint}/{case_id}", headers=staff,
                                              json={"status": "in_review"})
            self.assertEqual(changed.status, 200)
            receipt = await (await self.client.get(endpoint, headers=headers)).json()
            self.assertEqual(receipt["requests"][0]["status"], "in_review")
            exported = await (await self.client.get("/api/privacy/export", headers=headers)).json()
            self.assertNotIn("staff_id", exported["support_status_history"][0])

    async def test_registration_can_require_approved_documents(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        with patch.object(config, "LEGAL_REQUIRE_DOCUMENTS", True), patch.object(config, "LEGAL_DOCUMENTS_DIR", ""):
            response = await self.client.post("/api/onboarding", headers=headers,
                                              json={"name": "Synthetic", "work_type": "taxi"})
            self.assertEqual(response.status, 503)
            with sqlite3.connect(config.DB_PATH) as conn:
                self.assertIsNone(conn.execute("SELECT user_id FROM users WHERE user_id = 123456").fetchone())

    async def test_pilot_activity_activation_and_completed_week_goal(self):
        import database
        from datetime import date

        as_of = date(2026, 12, 23)
        user_ids = range(100000, 101000)
        with sqlite3.connect(config.DB_PATH) as conn:
            conn.execute("UPDATE product_tracking SET start_date = '2026-11-01'")
            conn.executemany(
                "INSERT INTO users (user_id, joined_at) VALUES (?, '2026-11-22 00:00:00')",
                [(user_id,) for user_id in user_ids],
            )
            conn.execute("UPDATE users SET joined_at = '2026-12-15 12:00:00' WHERE user_id >= 100998")
            conn.execute(
                """INSERT INTO product_events VALUES
                   (100998, 'order_confirmed', '1', '2026-12-16 11:59:00', '2026-12-16'),
                   (100999, 'shift_saved', '2', '2026-12-16 12:00:00', '2026-12-16')"""
            )
            conn.executemany(
                "INSERT INTO user_activity_days VALUES (?, ?)",
                [(user_id, day) for user_id in user_ids for day in
                 ("2026-11-22", "2026-11-23", "2026-12-01", "2026-12-07", "2026-12-20")],
            )
        metrics = database.get_activity_metrics(as_of)
        self.assertEqual(metrics["activation_24h"]["activated"], 1)
        self.assertEqual(metrics["activation_24h"]["eligible"], 2)
        self.assertTrue(metrics["goal_1000_wau_four_weeks"])
        self.assertEqual([row["wau"] for row in metrics["completed_week_wau"]], [1000] * 4)

    async def test_bot_confirmation_redirects_to_editor_after_candidate_revision(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import database
        with patch("logging.basicConfig"):
            import bot

        await self.complete_onboarding(work_type="taxi")
        candidate = database.create_work_order_candidate(
            123456, "taxi", "7" * 64, {"status": "completed", "gross_payment_amount_kopeks": 1100}, 773,
        )
        candidate_id = candidate["candidate_id"]
        details = dict.fromkeys(database.ORDER_EDIT_FIELDS)
        details["gross_payment_amount_kopeks"] = 1200
        self.assertTrue(database.update_order_candidate(123456, candidate_id, 0, details))
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123456), data=f"order_confirm:{candidate_id}",
            answer=AsyncMock(), message=SimpleNamespace(edit_reply_markup=AsyncMock()),
        )
        database.save_consent(123456, "ocr", "test", "accepted")
        with patch.object(bot, "_has_ocr_consent", AsyncMock(return_value=True)), patch.object(
            bot.legal_documents, "load_document", return_value={"version": "test"}
        ):
            await bot.handle_work_order_confirmation(callback)
        callback.answer.assert_awaited_once()
        markup = callback.message.edit_reply_markup.await_args.kwargs["reply_markup"]
        self.assertIn(f"order_candidate={candidate_id}", markup.inline_keyboard[0][0].web_app.url)
        self.assertEqual(database.get_work_orders(123456), [])

    async def test_launch_activity_windows_and_exclusions(self):
        import database

        now = database.get_moscow_time().date()
        users = [123456, 222222, 333333, 444444, config.ADMIN_IDS[0]]
        for user_id in users:
            database.add_user(user_id, "", "", "")
        with sqlite3.connect(config.DB_PATH) as conn:
            conn.execute("DELETE FROM user_activity_days")
            for user_id, offsets in zip(users, ([0, 1, 2], [5], [15], [31], [0])):
                for offset in offsets:
                    day = (now - timedelta(days=offset)).isoformat()
                    conn.execute("INSERT INTO user_activity_days VALUES (?, ?)", (user_id, day))
                    conn.execute(
                        "INSERT INTO product_events VALUES (?, 'shift_saved', ?, ?, ?)",
                        (user_id, day, day + " 12:00:00", day),
                    )
        metrics = database.get_activity_metrics(now)
        self.assertEqual(
            tuple(metrics[key] for key in ("dau", "wau", "mau", "active_3_days_7d")),
            (1, 2, 3, 1),
        )

    async def test_screenshot_order_requires_confirmed_payment(self):
        import database

        await self.complete_onboarding(work_type="taxi")
        parsed = screenshot_orders.parse_order_text(
            "Расстояние: 1 км\nВес: 0,3 кг\nСтатус: Завершён"
        )
        candidate = await asyncio.to_thread(
            database.create_work_order_candidate,
            123456,
            "taxi",
            "b" * 64,
            parsed,
            1002,
        )
        result = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            candidate["candidate_id"],
            123456,
        )
        self.assertFalse(result["saved"])
        self.assertEqual(result["reason"], "missing_payment")

    async def test_dashboard_requires_valid_telegram_auth(self):
        response = await self.client.get("/api/dashboard")
        self.assertEqual(response.status, 401)

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.client.get("/api/profile", headers=headers)
        response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=week",
            headers=headers,
        )
        self.assertEqual(response.status, 403)
        await self.complete_onboarding(headers, plan_id="premium")
        # Empty history alone does not exclude an available POI baseline or live factors.
        with patch("external_factors.load_live_factors", return_value={}):
            response = await self.client.get(
                "/api/dashboard?work_type=taxi&period=week",
                headers=headers,
            )
        self.assertEqual(response.status, 200)
        dashboard = await response.json()
        self.assertEqual(dashboard["user"]["first_name"], "Driver")
        self.assertEqual(dashboard["weekly_goal"], {"target": 0, "net_income": 0})
        self.assertEqual(dashboard["forecast"]["work_type"], "taxi")
        self.assertEqual(dashboard["forecast"]["status"], "insufficient_data")
        self.assertEqual(len(dashboard["district_groups"]), 12)
        self.assertEqual(
            sum(len(group["districts"]) for group in dashboard["district_groups"]),
            132,
        )

    async def test_taxi_nearby_horizons_follow_plan_on_dashboard(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        timestamp = config.get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
        districts = list(config.MOSCOW_DISTRICTS)[:8]
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany("INSERT INTO coefficients (work_type, user_id,district,coefficient,timestamp) VALUES ('taxi', ?,?,?,?)",
                             [(uid, district, 4 - idx * 0.2, timestamp)
                              for idx, district in enumerate(districts) for uid in (10, 11, 12)])
            conn.commit()
        for plan in ("premium", "pro", "legacy"):
            expected = {"30", "60", "120"}
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute("UPDATE user_subscriptions SET plan_id=? WHERE user_id=?", (plan,123456))
                conn.commit()
            with patch("external_factors.load_live_factors", return_value={}):
                response = await self.client.get("/api/dashboard?work_type=taxi&period=week", headers=headers)
            self.assertEqual(response.status, 200)
            forecast = (await response.json())["forecast"]
            self.assertEqual(forecast["status"], "available")
            self.assertEqual(set(forecast["horizons_minutes"]), {int(value) for value in expected})
            candidates = {item["district"]: item for item in forecast["after_delivery_candidates"]}
            self.assertEqual(set(candidates), set(districts))
            for item in list(candidates.values()) + forecast["items"]:
                self.assertEqual(set(item["horizons"]), expected)
            for item in forecast["items"]:
                self.assertEqual(item["horizons"], candidates[item["district"]]["horizons"])

    async def test_dashboard_forecast_scopes_courier_data_to_current_user(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        import database

        district = config.MOSCOW_DISTRICTS[0]
        other_district = config.MOSCOW_DISTRICTS[1]
        timestamp = database.get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO coefficients (work_type, user_id, district, coefficient, timestamp)
                VALUES ('taxi', ?, ?, ?, ?)
                """,
                [
                    (123456, district, 2.8, timestamp),
                    (987654, district, 3.2, timestamp),
                ],
            )
            conn.executemany(
                """
                INSERT INTO work_shifts (
                    user_id, work_type, district, gross_income, hours_worked, timestamp, cash_expenses_known
                )
                VALUES (?, 'courier', ?, ?, 10, ?, 1)
                """,
                [
                    (123456, district, 900, timestamp),
                    (987654, other_district, 5000, timestamp),
                ],
            )
            conn.commit()

        taxi_response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=week",
            headers=headers,
        )
        taxi_forecast = (await taxi_response.json())["forecast"]
        self.assertEqual(taxi_forecast["items"][0]["district"], district)
        self.assertEqual(taxi_forecast["items"][0]["sample_count"], 2)

        courier_response = await self.client.get(
            "/api/dashboard?work_type=courier&period=week",
            headers=headers,
        )
        courier_forecast = (await courier_response.json())["forecast"]
        # Личных районов ровно один — смена второго пользователя не должна
        # попасть в расчёт. Остальные пункты — публичная стартовая оценка
        # по плотности заведений, она добавляется намеренно.
        personal = [
            item for item in courier_forecast["items"]
            if item.get("method") != "poi_baseline"
        ]
        self.assertEqual(len(personal), 1)
        self.assertEqual(personal[0]["district"], district)
        self.assertEqual(personal[0]["net_income_per_hour"], 90)
        self.assertNotIn(
            500,
            [item.get("net_income_per_hour") for item in courier_forecast["items"]],
        )

    async def test_driver_reports_expire_and_are_rate_limited(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        district = config.MOSCOW_DISTRICTS[0]
        payload = {
            "work_type": "taxi",
            "category": "high_demand",
            "district": district,
            "details": "Много заказов",
        }

        response = await self.client.post(
            "/api/reports",
            headers=headers,
            json=payload,
        )
        self.assertEqual(response.status, 200)
        report_id = (await response.json())["report_id"]
        response = await self.client.get(
            "/api/reports?work_type=taxi",
            headers=headers,
        )
        reports = (await response.json())["reports"]
        self.assertEqual(reports[0]["id"], report_id)
        self.assertEqual(reports[0]["confidence"], "single")
        self.assertNotIn("user_id", reports[0])

        catalog_response = await self.client.get(
            "/api/districts?work_type=taxi",
            headers=headers,
        )
        self.assertEqual(catalog_response.status, 200)
        catalog = await catalog_response.json()
        districts = [
            item
            for group in catalog["district_groups"]
            for item in group["districts"]
        ]
        reported_district = next(
            item for item in districts if item["name"] == district
        )
        self.assertEqual(reported_district["report_count"], 1)

        duplicate = await self.client.post(
            "/api/reports",
            headers=headers,
            json=payload,
        )
        self.assertEqual(duplicate.status, 409)

        categories = [
            "low_demand", "airport_queue", "few_cars", "traffic", "accident",
        ]
        for index, category in enumerate(categories, start=1):
            limited = await self.client.post(
                "/api/reports",
                headers=headers,
                json={
                    **payload,
                    "category": category,
                    "district": config.MOSCOW_DISTRICTS[index],
                },
            )
            expected_status = 429 if index == len(categories) else 200
            self.assertEqual(limited.status, expected_status)

    async def test_pickup_delay_reports_are_courier_only_private_and_expire(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(
            headers, work_type="courier", plan_id="premium"
        )
        district = config.MOSCOW_DISTRICTS[0]
        payload = {
            "work_type": "courier",
            "category": "pickup_delay",
            "district": district,
            "details": "Очередь на выдаче",
        }
        response = await self.client.post(
            "/api/reports", headers=headers, json=payload
        )
        self.assertEqual(response.status, 200)
        import database

        database.add_driver_report(
            987654, "courier", "pickup_delay", district, "Подтверждаю"
        )
        public = database.get_active_driver_reports("courier")
        self.assertEqual(public[0]["confidence"], "corroborated")
        self.assertNotIn("user_id", public[0])
        stats = database.get_driver_report_district_stats("courier")
        self.assertEqual(
            stats[district]["category_details"]["pickup_delay"]["reporters"], 2
        )
        self.assertEqual(
            stats[district]["category_details"]["pickup_delay"]["recent_reporters"],
            2,
        )
        later = database.get_moscow_time() + timedelta(minutes=46)
        self.assertEqual(
            database.get_driver_report_district_stats("courier", now=later), {}
        )
        taxi_payload = {**payload, "work_type": "taxi"}
        invalid = await self.client.post(
            "/api/reports", headers=headers, json=taxi_payload
        )
        self.assertEqual(invalid.status, 400)

    async def test_driver_reports_are_corroborated_and_admin_can_moderate(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        district = config.MOSCOW_DISTRICTS[0]
        first = database.add_driver_report(
            123456, "taxi", "high_demand", district, "Большой спрос"
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            unconfirmed_rewards = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE action = 'confirmed_map_mark'
                """
            ).fetchone()[0]
        self.assertEqual(unconfirmed_rewards, 0)
        second = database.add_driver_report(
            987654, "taxi", "high_demand", district, "Есть заказы"
        )
        public_reports = database.get_active_driver_reports("taxi")
        self.assertEqual(public_reports[0]["id"], second["report_id"])
        self.assertEqual(public_reports[0]["confidence"], "corroborated")
        self.assertEqual(public_reports[0]["corroborating_reporters"], 2)
        with closing(sqlite3.connect(self.db_path)) as conn:
            confirmed_rewards = conn.execute(
                """
                SELECT user_id, COUNT(*) FROM xp_events
                WHERE action = 'confirmed_map_mark'
                GROUP BY user_id ORDER BY user_id
                """
            ).fetchall()
            explorer_progress = conn.execute(
                """
                SELECT user_id, progress FROM user_achievements
                WHERE slug = 'explorer' ORDER BY user_id
                """
            ).fetchall()
        self.assertEqual(confirmed_rewards, [(123456, 1), (987654, 1)])
        self.assertEqual(explorer_progress, [(123456, 1), (987654, 1)])

        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[0], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        summary_response = await self.client.get(
            "/api/admin/summary",
            headers=admin_headers,
        )
        self.assertEqual(summary_response.status, 200)
        summary = await summary_response.json()
        self.assertEqual(summary["active_reports"], 2)
        self.assertIn("data_sources", summary)
        self.assertTrue(summary["data_sources"])

        users_response = await self.client.get(
            "/api/admin/users?user_id=123456",
            headers=admin_headers,
        )
        self.assertEqual(users_response.status, 200)
        users = (await users_response.json())["users"]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["user_id"], 123456)
        self.assertEqual(users[0]["directions"], ["taxi"])
        self.assertNotIn("first_name", users[0])

        invalid_search = await self.client.get(
            "/api/admin/users?user_id=not-a-number",
            headers=admin_headers,
        )
        self.assertEqual(invalid_search.status, 400)
        denied_users = await self.client.get(
            "/api/admin/users",
            headers={"X-Telegram-Init-Data": self.init_data},
        )
        self.assertEqual(denied_users.status, 403)

        blocked = await self.client.patch(
            "/api/admin/users/123456",
            headers=admin_headers,
            json={"is_active": False, "reason": "Проверка доступа"},
        )
        self.assertEqual(blocked.status, 200)
        self.assertEqual((await blocked.json())["is_active"], False)
        self.assertEqual(
            (await self.client.get("/api/profile", headers=headers)).status,
            403,
        )
        self.assertFalse(
            any(
                item["user_id"] == 123456
                for item in database.get_notification_recipients()
            )
        )

        protected_admin = await self.client.patch(
            f"/api/admin/users/{config.ADMIN_IDS[0]}",
            headers=admin_headers,
            json={"is_active": False, "reason": "Проверка"},
        )
        self.assertEqual(protected_admin.status, 400)
        reactivated = await self.client.patch(
            "/api/admin/users/123456",
            headers=admin_headers,
            json={"is_active": True, "reason": "Доступ восстановлен"},
        )
        self.assertEqual(reactivated.status, 200)
        with closing(sqlite3.connect(self.db_path)) as conn:
            actions = conn.execute(
                """
                SELECT was_active, is_active FROM user_admin_actions
                WHERE user_id = ? ORDER BY id
                """,
                (123456,),
            ).fetchall()
        self.assertEqual(actions, [(1, 0), (0, 1)])
        self.assertEqual(
            len(database.export_user_data(123456)["account_admin_actions"]),
            2,
        )

        moderation_response = await self.client.patch(
            f"/api/admin/reports/{first['report_id']}",
            headers=admin_headers,
            json={"status": "hidden"},
        )
        self.assertEqual(moderation_response.status, 200)
        self.assertEqual(len(database.get_active_driver_reports("taxi")), 1)

    async def test_gamification_settings_are_admin_only_validated_and_audited(self):
        import database

        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[0], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        config_response = await self.client.get(
            "/api/admin/gamification",
            headers=admin_headers,
        )
        self.assertEqual(config_response.status, 200)
        config_data = await config_response.json()
        self.assertTrue(config_data["xp_settings"])
        self.assertTrue(config_data["levels"])
        self.assertTrue(config_data["achievements"])
        self.assertTrue(config_data["tasks"])

        ordinary_headers = {"X-Telegram-Init-Data": self.init_data}
        forbidden = await self.client.get(
            "/api/admin/gamification",
            headers=ordinary_headers,
        )
        self.assertEqual(forbidden.status, 403)
        forbidden_save = await self.client.post(
            "/api/admin/gamification",
            headers=ordinary_headers,
            json={"action": "save_level", "level": 1},
        )
        self.assertEqual(forbidden_save.status, 403)

        xp_setting = config_data["xp_settings"][0]
        updated_xp = xp_setting["xp"] + 1
        save_response = await self.client.post(
            "/api/admin/gamification",
            headers=admin_headers,
            json={
                "action": "save_xp_setting",
                "event_action": xp_setting["action"],
                "xp": updated_xp,
                "daily_limit": xp_setting["daily_limit"],
                "active": bool(xp_setting["active"]),
            },
        )
        self.assertEqual(save_response.status, 200)
        saved = await save_response.json()
        self.assertEqual(saved["item"]["xp"], updated_xp)
        with closing(sqlite3.connect(self.db_path)) as conn:
            audit_count = conn.execute(
                "SELECT COUNT(*) FROM gamification_admin_actions"
            ).fetchone()[0]
        self.assertEqual(audit_count, 1)

        achievement = config_data["achievements"][0]
        invalid_work_type = await self.client.post(
            "/api/admin/gamification",
            headers=admin_headers,
            json={
                "action": "save_achievement",
                "slug": achievement["slug"],
                "title": achievement["title"],
                "description": achievement["description"],
                "work_type": [],
                "target_count": achievement["target_count"],
                "xp_reward": achievement["xp_reward"],
                "hidden": bool(achievement["hidden"]),
                "active": bool(achievement["active"]),
            },
        )
        self.assertEqual(invalid_work_type.status, 400)

        task = config_data["tasks"][0]
        invalid_period = await self.client.post(
            "/api/admin/gamification",
            headers=admin_headers,
            json={
                "action": "save_task",
                "task_id": task["id"],
                "title": task["title"],
                "description": task["description"],
                "work_type": task["work_type"],
                "period": [],
                "event_action": task["action"],
                "target_count": task["target_count"],
                "xp_reward": task["xp_reward"],
                "active": bool(task["active"]),
            },
        )
        self.assertEqual(invalid_period.status, 400)

        invalid_level = await self.client.post(
            "/api/admin/gamification",
            headers=admin_headers,
            json={
                "action": "save_level",
                "level": 2,
                "title": "Уровень 2",
                "min_xp": 0,
            },
        )
        self.assertEqual(invalid_level.status, 400)

    async def test_forecast_runs_are_deduplicated_and_evaluated_against_observations(self):
        import database

        district = config.MOSCOW_DISTRICTS[0]
        generated_at = database.get_moscow_time().replace(
            year=2026, month=1, day=1, hour=10, minute=0, second=0, microsecond=0
        )
        taxi_forecast = {
            "items": [{
                "district": district,
                "score": 70,
                "confidence": 60,
                "current_coefficient": 2.0,
            }]
        }
        taxi_run = database.record_forecast_snapshot(
            123456, "taxi", taxi_forecast, generated_at
        )
        duplicate_run = database.record_forecast_snapshot(
            123456,
            "taxi",
            taxi_forecast,
            generated_at + timedelta(minutes=5),
        )
        self.assertEqual(duplicate_run, taxi_run)

        courier_run = database.record_forecast_snapshot(
            123456,
            "courier",
            {
                "items": [{
                    "district": district,
                    "score": 80,
                    "confidence": 70,
                    "net_income_per_hour": 100,
                }]
            },
            generated_at,
        )
        self.assertNotEqual(courier_run, taxi_run)
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO coefficients (work_type,
                        user_id, district, coefficient, timestamp
                    )
                    VALUES ('taxi', ?, ?, ?, ?)
                    """,
                    (
                        123456,
                        district,
                        3.0,
                        (generated_at + timedelta(minutes=65)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO work_shifts (
                        user_id, work_type, district, gross_income, hours_worked,
                        timestamp, cash_expenses_known
                    )
                    VALUES (?, 'courier', ?, ?, ?, ?, 1)
                    """,
                    (
                        123456,
                        district,
                        800,
                        10,
                        (generated_at + timedelta(days=2)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                )

        database.evaluate_forecast_snapshots(
            generated_at + timedelta(days=8, hours=1)
        )
        quality = database.get_forecast_quality_summary()
        self.assertEqual(quality["taxi"]["evaluated"], 1)
        self.assertEqual(quality["taxi"]["mean_absolute_error"], 1)
        self.assertEqual(quality["courier"]["evaluated"], 1)
        self.assertEqual(quality["courier"]["mean_absolute_error"], 20)

    async def test_order_forecast_quality_uses_only_shifts_with_known_order_counts(self):
        import database

        district = config.MOSCOW_DISTRICTS[0]
        generated_at = database.get_moscow_time().replace(
            year=2026, month=1, day=1, hour=10, minute=0, second=0, microsecond=0
        )
        run_id = database.record_forecast_snapshot(
            123456,
            "courier",
            {
                "items": [{
                    "district": district,
                    "score": 80,
                    "confidence": 70,
                    "metric_type": "orders_per_hour",
                    "orders_per_hour": 3,
                    "net_income_per_hour": 100,
                }]
            },
            generated_at,
        )
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.executemany(
                """
                INSERT INTO work_shifts (
                    user_id, work_type, district, orders_count, orders_count_known,
                    hours_worked, timestamp
                )
                VALUES (123456, 'courier', ?, ?, ?, ?, ?)
                """,
                [
                    (
                        district,
                        4,
                        1,
                        2,
                        (generated_at + timedelta(days=2)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                    (
                        district,
                        100,
                        0,
                        5,
                        (generated_at + timedelta(days=3)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                ],
            )

        database.evaluate_forecast_snapshots(
            generated_at + timedelta(days=8, hours=1)
        )
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            evaluation = conn.execute(
                """
                SELECT metric_type, observed_metric, absolute_error
                FROM forecast_evaluations WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        self.assertEqual(evaluation[0], "orders_per_hour")
        self.assertEqual(evaluation[1], 2)
        self.assertEqual(evaluation[2], 1)
        quality = database.get_forecast_quality_summary()
        self.assertEqual(
            quality["courier"]["metrics"]["orders_per_hour"]["evaluated"], 1
        )

    async def test_district_catalog_requires_paid_map_entitlement(self):
        response = await self.client.get("/api/districts")
        self.assertEqual(response.status, 401)

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.get("/api/districts", headers=headers)
        self.assertEqual(response.status, 402)

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                UPDATE user_subscriptions
                SET plan_id = 'premium', paid_until = ?
                WHERE user_id = ?
                """,
                (int(time.time()) + 3600, 123456),
            )
            conn.commit()
        response = await self.client.get("/api/districts", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        catalog = await response.json()
        self.assertEqual(len(catalog["district_groups"]), 12)
        self.assertEqual(
            sum(len(group["districts"]) for group in catalog["district_groups"]),
            132,
        )

    async def test_free_plan_allows_basic_stats_and_gates_forecast(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "free")
        self.assertEqual(access["plan_id"], "free")
        self.assertTrue(access["active"])
        profile_response = await self.client.get("/api/profile", headers=headers)
        profile = await profile_response.json()
        self.assertEqual(profile["subscription"]["status"], "free")

        dashboard_response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=week",
            headers=headers,
        )
        self.assertEqual(dashboard_response.status, 200)
        dashboard = await dashboard_response.json()
        self.assertIsNone(dashboard["forecast"])
        self.assertEqual(dashboard["district_groups"], [])
        districts_response = await self.client.get("/api/districts", headers=headers)
        self.assertEqual(districts_response.status, 402)

    async def test_news_feed_and_user_submission_require_moderation(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        response = await self.client.get(
            "/api/news?kind=news&work_type=taxi",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        initial = await response.json()
        self.assertIn("categories", initial)
        self.assertIn("posts", initial)

        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/news/submissions",
            headers=headers,
            json={
                "title": "Изменение работы аэропорта",
                "summary": "Проверенная информация об изменении очереди в аэропорту.",
                "category_slug": "taxi",
                "source_url": "https://example.com/source",
                "image_url": "",
            },
        )
        self.assertEqual(response.status, 200)
        submission = (await response.json())["submission"]
        self.assertEqual(submission["status"], "pending")

        response = await self.client.get(
            "/api/news?kind=news&work_type=taxi",
            headers=headers,
        )
        posts = (await response.json())["posts"]
        self.assertFalse(
            any(post["title"] == "Изменение работы аэропорта" for post in posts)
        )

    async def test_news_links_only_allow_http_schemes(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        base_submission = {
            "title": "Проверка ссылки",
            "summary": "Проверочная информация для безопасности публикаций.",
            "category_slug": "general",
            "source_url": "",
            "image_url": "",
        }
        for field, url in (
            ("source_url", "javascript:alert(1)"),
            ("image_url", "data:image/svg+xml,<svg/>"),
            ("image_url", "http://example.com/insecure.jpg"),
        ):
            payload = {**base_submission, field: url}
            response = await self.client.post(
                "/api/news/submissions",
                headers=headers,
                json=payload,
            )
            self.assertEqual(response.status, 400)

        admin_id = config.ADMIN_IDS[-1]
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.get(
            "/api/admin/news",
            headers=admin_headers,
        )
        self.assertEqual(response.status, 200)
        admin_news = await response.json()
        self.assertIn("categories", admin_news)
        self.assertIn("submissions", admin_news)

        response = await self.client.post(
            "/api/admin/news",
            headers=admin_headers,
            json={
                "action": "create_post",
                "kind": "news",
                "title": "Недопустимая ссылка",
                "image_url": "javascript:alert(1)",
                "publish": True,
            },
        )
        self.assertEqual(response.status, 400)

    async def test_admin_can_publish_official_update(self):
        admin_id = config.ADMIN_IDS[-1]
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.post(
            "/api/admin/news",
            headers=admin_headers,
            json={
                "action": "create_post",
                "kind": "update",
                "title": "Добавлен раздел Дневник",
                "summary": "В приложении появился личный дневник смен.",
                "body": "Доступны цели и управление сменой.",
                "category_slug": "general",
                "source_name": "MOVENTA",
                "source_url": "",
                "image_url": "https://example.com/moventa-update.jpg",
                "relevant_profiles": ["taxi", "courier"],
                "publish": True,
            },
        )
        self.assertEqual(response.status, 200)
        response = await self.client.get(
            "/api/news?kind=update",
        )
        posts = (await response.json())["posts"]
        self.assertTrue(
            any(post["title"] == "Добавлен раздел Дневник" for post in posts)
        )
        published = next(
            post for post in posts
            if post["title"] == "Добавлен раздел Дневник"
        )
        self.assertEqual(
            published["image_url"],
            "https://example.com/moventa-update.jpg",
        )

    async def test_admin_can_approve_news_submission(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        submission = database.submit_news(
            123456,
            "Новая зона ожидания",
            "Установлена проверенная зона ожидания для курьеров.",
            "courier",
            "https://example.com/source",
            "",
        )
        admin_id = config.ADMIN_IDS[-1]
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.post(
            "/api/admin/news",
            headers=admin_headers,
            json={
                "submission_id": submission["id"],
                "status": "approved",
                "moderator_comment": "Источник проверен",
            },
        )
        self.assertEqual(response.status, 200)

        response = await self.client.get(
            "/api/news?kind=news&work_type=courier",
        )
        posts = (await response.json())["posts"]
        self.assertTrue(
            any(post["title"] == "Новая зона ожидания" for post in posts)
        )

    async def test_partner_promo_preview_blocks_self_and_records_accrual_once(self):
        import database

        ambassador_id = 987654
        database.assign_ambassador(ambassador_id, config.ADMIN_IDS[0], True)
        database.create_partner_promo_code(
            ambassador_id,
            "PARTNER15",
            15,
            config.ADMIN_IDS[0],
        )
        preview = database.get_partner_promo_preview("partner15", 123456)
        self.assertTrue(preview["valid"])
        self.assertEqual(preview["discount_percent"], 15)
        self.assertFalse(
            database.get_partner_promo_preview("partner15", ambassador_id)["valid"]
        )

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO driver_profiles
                        (user_id, work_type, city, updated_at)
                    VALUES (?, 'taxi', 'Москва', ?)
                    ON CONFLICT(user_id, work_type) DO UPDATE SET
                        city = excluded.city,
                        updated_at = excluded.updated_at
                    """,
                    (
                        123456,
                        database.get_moscow_time().strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                )
        admin_id = config.ADMIN_IDS[-1]
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "save_reward_rule",
                "ambassador_user_id": ambassador_id,
                "city": "Москва",
                "discount_percent": 15,
                "reward_kopeks": 25000,
                "first_payment_only": True,
                "renewal_reward": False,
                "reason": "Тестовое правило",
            },
        )
        self.assertEqual(response.status, 200)
        rule = (await response.json())["reward_rule"]
        self.assertEqual(rule["city"], "Москва")
        with closing(sqlite3.connect(self.db_path)) as conn:
            profile_city = conn.execute(
                """
                SELECT city FROM driver_profiles
                WHERE user_id = ? AND TRIM(city) <> ''
                ORDER BY updated_at DESC LIMIT 1
                """,
                (123456,),
            ).fetchone()
        self.assertEqual(profile_city, ("Москва",))
        response = await self.client.get(
            "/api/admin/partners",
            headers=admin_headers,
        )
        self.assertEqual(response.status, 200)
        overview = await response.json()
        self.assertIn(rule["id"], [item["id"] for item in overview["reward_rules"]])
        forbidden = await self.client.get(
            "/api/admin/partners",
            headers=headers,
        )
        self.assertEqual(forbidden.status, 403)

        database.save_yookassa_terms(123456)
        payment = database.start_yookassa_payment(
            123456,
            promo_code="PARTNER15",
        )
        recorded = database.record_partner_accrual(
            payment["payment_ref"],
            "provider-payment-1",
            payment["amount_kopeks"],
            "initial",
        )
        self.assertTrue(recorded)
        self.assertTrue(database.record_partner_accrual(
            payment["payment_ref"],
            "provider-payment-1",
            payment["amount_kopeks"],
            "initial",
        ))
        dashboard = database.get_partner_dashboard(ambassador_id)
        self.assertEqual(len(dashboard["attributions"]), 1)
        self.assertEqual(dashboard["attributions"][0]["status"], "available")
        self.assertEqual(dashboard["attributions"][0]["reward_kopeks"], 25000)

    async def test_admin_can_manage_partner_and_promo_statuses(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[-1], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        added = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "assign_ambassador",
                "user_id": 987654,
                "active": True,
            },
        )
        self.assertEqual(added.status, 200)
        endpoint = "/api/admin/partners"
        promo = {
            "action": "create_promo", "ambassador_user_id": 987654,
            "code": "MANAGE15", "discount_percent": 15,
        }
        unauthorized = await self.client.post(endpoint, json=promo)
        self.assertEqual(unauthorized.status, 401)
        forbidden = await self.client.post(endpoint, headers=headers, json=promo)
        self.assertEqual(forbidden.status, 403)
        for changes, reason in (
            ({"ambassador_user_id": 987655}, "inactive_partner"),
            ({"code": " a "}, "invalid_promo"),
            ({"discount_percent": 101}, "invalid_promo"),
        ):
            rejected = await self.client.post(endpoint, headers=admin_headers, json={**promo, **changes})
            self.assertEqual(rejected.status, 400)
            self.assertEqual((await rejected.json())["error"], reason)

        created = await self.client.post(endpoint, headers=admin_headers, json=promo)
        self.assertEqual(created.status, 200)
        duplicate = await self.client.post(endpoint, headers=admin_headers, json={
            **promo, "code": " manage15 ", "discount_percent": 20,
        })
        self.assertEqual(duplicate.status, 409)
        self.assertEqual((await duplicate.json())["error"], "duplicate_promo")
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT code, discount_percent FROM partner_promo_codes"
            ).fetchall(), [("MANAGE15", 15)])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM partner_admin_actions WHERE entity_type = 'promo_code'"
            ).fetchone(), (1,))

        response = await self.client.get(
            "/api/admin/partners",
            headers=admin_headers,
        )
        overview = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(overview["ambassadors"][0]["user_id"], 987654)
        self.assertEqual(overview["promo_codes"][0]["code"], "MANAGE15")

        updated = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "update_promo",
                "code": "MANAGE15",
                "discount_percent": 20,
                "active": False,
                "reason": "Промоакция завершена",
            },
        )
        self.assertEqual(updated.status, 200)
        self.assertFalse((await updated.json())["promo"]["active"])
        deactivated = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "assign_ambassador",
                "user_id": 987654,
                "active": False,
                "reason": "Партнёрство завершено",
            },
        )
        self.assertEqual(deactivated.status, 200)
        self.assertFalse((await deactivated.json())["ambassador"]["active"])
        self.assertFalse(
            database.get_partner_promo_preview("MANAGE15", 123456)["valid"]
        )

        with closing(sqlite3.connect(self.db_path)) as conn:
            audit_reason = conn.execute(
                """
                SELECT reason FROM partner_admin_actions
                WHERE entity_type = 'promo_code' AND entity_id = 'MANAGE15'
                  AND action = 'update'
                """
            ).fetchone()
        self.assertEqual(audit_reason, ("Промоакция завершена",))

        forbidden = await self.client.post(
            "/api/admin/partners",
            headers=headers,
            json={
                "action": "assign_ambassador",
                "user_id": 987654,
                "active": True,
            },
        )
        self.assertEqual(forbidden.status, 403)

    async def test_pending_payment_keeps_promo_snapshot_after_deactivation(self):
        import database

        ambassador_id = 987654
        database.assign_ambassador(ambassador_id, config.ADMIN_IDS[0], True)
        database.create_partner_promo_code(
            ambassador_id,
            "SNAPSHOT15",
            15,
            config.ADMIN_IDS[0],
        )
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        database.save_yookassa_terms(123456)
        payment = database.start_yookassa_payment(
            123456,
            promo_code="SNAPSHOT15",
        )
        self.assertEqual(payment["promo_ambassador_user_id"], ambassador_id)
        self.assertEqual(payment["promo_discount_percent"], 15)

        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[-1], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        updated = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "update_promo",
                "code": "SNAPSHOT15",
                "discount_percent": 25,
                "active": False,
                "reason": "Акция завершена",
            },
        )
        self.assertEqual(updated.status, 200)
        database.assign_ambassador(
            ambassador_id,
            config.ADMIN_IDS[-1],
            False,
            "Партнёр отключён",
        )
        self.assertTrue(database.record_partner_accrual(
            payment["payment_ref"],
            "provider-snapshot-payment",
            25415,
            "initial",
        ))
        attribution = database.get_partner_dashboard(ambassador_id)["attributions"][0]
        self.assertEqual(attribution["discount_amount_kopeks"], 4485)
        self.assertEqual(attribution["status"], "waiting_confirmation")
        with closing(sqlite3.connect(self.db_path)) as conn:
            owner_id = conn.execute(
                """
                SELECT ambassador_user_id FROM partner_attributions
                WHERE payment_ref = ?
                """,
                (payment["payment_ref"],),
            ).fetchone()[0]
        self.assertEqual(owner_id, ambassador_id)

    async def test_partner_accrual_without_rule_waits_for_manual_review(self):
        import database

        ambassador_id = 987654
        database.assign_ambassador(ambassador_id, config.ADMIN_IDS[0], True)
        database.create_partner_promo_code(
            ambassador_id,
            "NO-RULE",
            15,
            config.ADMIN_IDS[0],
        )
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO driver_profiles
                        (user_id, work_type, city, updated_at)
                    VALUES (?, 'taxi', 'Москва', ?)
                    ON CONFLICT(user_id, work_type) DO UPDATE SET
                        city = excluded.city,
                        updated_at = excluded.updated_at
                    """,
                    (
                        123456,
                        database.get_moscow_time().strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    ),
                )
        database.save_yookassa_terms(123456)
        payment = database.start_yookassa_payment(
            123456,
            promo_code="NO-RULE",
        )
        self.assertTrue(database.record_partner_accrual(
            payment["payment_ref"],
            "provider-payment-no-rule",
            payment["amount_kopeks"],
            "initial",
        ))

        dashboard = database.get_partner_dashboard(ambassador_id)
        attribution = dashboard["attributions"][0]
        self.assertEqual(attribution["status"], "waiting_confirmation")
        self.assertEqual(attribution["reward_kopeks"], 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            snapshot = conn.execute(
                "SELECT rules_snapshot FROM partner_attributions WHERE payment_ref = ?",
                (payment["payment_ref"],),
            ).fetchone()[0]
        self.assertTrue(json.loads(snapshot)["missing_rule"])
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[-1], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.get(
            "/api/admin/partners",
            headers=admin_headers,
        )
        self.assertEqual(response.status, 200)
        overview = await response.json()
        self.assertIn(
            payment["payment_ref"],
            [item["payment_ref"] for item in overview["manual_review"]],
        )

    async def test_partner_payout_request_can_be_rejected_or_paid_once(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        database.assign_ambassador(123456, config.ADMIN_IDS[-1], True)
        now = int(time.time())
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO partner_attributions (
                        payment_ref, user_id, ambassador_user_id, promo_code,
                        city, tariff, reward_kopeks, status, provider_payment_id,
                        created_at, updated_at
                    ) VALUES (
                        'partner-payout-payment', 123456, 123456, 'PARTNER',
                        'Москва', 'subscription_30', 35000, 'available',
                        'provider-payout-payment', ?, ?
                    )
                    """,
                    (now, now),
                )

        response = await self.client.post(
            "/api/partner/payout",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        first_request = (await response.json())["payout"]
        response = await self.client.post(
            "/api/partner/payout",
            headers=headers,
        )
        duplicate_request = (await response.json())["payout"]
        self.assertEqual(duplicate_request["id"], first_request["id"])
        dashboard = database.get_partner_dashboard(123456)
        self.assertEqual(dashboard["available_balance_kopeks"], 0)
        self.assertEqual(dashboard["processing_balance_kopeks"], 35000)

        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[-1], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "resolve_payout",
                "payout_id": first_request["id"],
                "status": "rejected",
            },
        )
        self.assertEqual(response.status, 200)
        dashboard = database.get_partner_dashboard(123456)
        self.assertEqual(dashboard["available_balance_kopeks"], 35000)
        self.assertEqual(dashboard["processing_balance_kopeks"], 0)

        second_request = database.request_partner_payout(123456)
        response = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={
                "action": "resolve_payout",
                "payout_id": second_request["id"],
                "status": "paid",
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            database.resolve_partner_payout(
                second_request["id"],
                "paid",
                config.ADMIN_IDS[-1],
            )["status"],
            "paid",
        )
        dashboard = database.get_partner_dashboard(123456)
        self.assertEqual(dashboard["available_balance_kopeks"], 0)
        self.assertEqual(dashboard["paid_balance_kopeks"], 35000)

    async def test_admin_partner_weekly_register_contains_only_msk_week_paid_payouts(self):
        week_start = datetime(2024, 1, 1, tzinfo=config.MOSCOW_TZ)
        next_week = datetime(2024, 1, 8, tzinfo=config.MOSCOW_TZ)
        start_at = int(week_start.timestamp())
        end_at = int(next_week.timestamp())
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO partner_payouts (
                        id, ambassador_user_id, amount_kopeks, status, paid_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (10, 123456, 1000, "paid", start_at, start_at, start_at),
                        (11, 987654, 5000, "paid", end_at - 1, start_at, end_at),
                        (12, 123456, 7000, "processing", start_at + 1, start_at, start_at),
                        (13, 123456, 9000, "paid", end_at, end_at, end_at),
                    ),
                )
                conn.executemany(
                    """
                    INSERT INTO partner_payout_items (
                        payout_id, payment_ref, amount_kopeks
                    ) VALUES (?, ?, ?)
                    """,
                    (
                        (10, "register-payment-10", 1000),
                        (11, "register-payment-11", 5000),
                        (12, "register-payment-12", 7000),
                        (13, "register-payment-13", 9000),
                    ),
                )

        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": config.ADMIN_IDS[-1], "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        response = await self.client.get(
            "/api/admin/partners/register?week_start=2024-01-01",
            headers=admin_headers,
        )
        self.assertEqual(response.status, 200)
        register = await response.json()
        self.assertEqual(register["week_start"], "2024-01-01")
        self.assertEqual(register["week_end"], "2024-01-07")
        self.assertEqual(register["timezone"], "Europe/Moscow")
        self.assertEqual(register["total_kopeks"], 6000)
        self.assertEqual(register["payout_count"], 2)
        self.assertEqual(register["partner_count"], 2)
        self.assertEqual([item["id"] for item in register["payouts"]], [10, 11])
        self.assertEqual(register["payouts"][0]["items"][0]["payment_ref"], "register-payment-10")

        ordinary_headers = {"X-Telegram-Init-Data": self.init_data}
        forbidden = await self.client.get(
            "/api/admin/partners/register?week_start=2024-01-01",
            headers=ordinary_headers,
        )
        self.assertEqual(forbidden.status, 403)
        invalid_week = await self.client.get(
            "/api/admin/partners/register?week_start=2024-01-02",
            headers=admin_headers,
        )
        self.assertEqual(invalid_week.status, 400)

    async def test_admin_can_correct_only_unpaid_unreserved_partner_accruals(self):
        import database

        admin_id = config.ADMIN_IDS[-1]
        ambassador_id = 987654
        database.assign_ambassador(ambassador_id, admin_id, True)
        now = int(time.time())
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO partner_attributions (
                        payment_ref, user_id, ambassador_user_id, promo_code,
                        city, reward_kopeks, status, provider_payment_id,
                        created_at, updated_at
                    ) VALUES (?, 123456, ?, 'PARTNER', 'Москва', ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            "correctable-payment",
                            ambassador_id,
                            10000,
                            "available",
                            "provider-correctable",
                            now,
                            now,
                        ),
                        (
                            "paid-payment",
                            ambassador_id,
                            8000,
                            "paid",
                            "provider-paid",
                            now,
                            now,
                        ),
                    ],
                )
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        ordinary_headers = {"X-Telegram-Init-Data": self.init_data}
        overview = await self.client.get(
            "/api/admin/partners",
            headers=admin_headers,
        )
        self.assertEqual(overview.status, 200)
        correctable = (await overview.json())["correctable_accruals"]
        self.assertEqual([item["payment_ref"] for item in correctable], [
            "correctable-payment",
        ])

        payload = {
            "action": "correct_accrual",
            "payment_ref": "correctable-payment",
            "reward_kopeks": 12500,
            "reason": "Сверка начислений",
        }
        forbidden = await self.client.post(
            "/api/admin/partners",
            headers=ordinary_headers,
            json=payload,
        )
        self.assertEqual(forbidden.status, 403)

        corrected = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json=payload,
        )
        self.assertEqual(corrected.status, 200)
        result = await corrected.json()
        self.assertTrue(result["corrected"])
        self.assertEqual(result["attribution"]["reward_kopeks"], 12500)
        dashboard = database.get_partner_dashboard(ambassador_id)
        self.assertEqual(dashboard["available_balance_kopeks"], 12500)

        repeated = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json=payload,
        )
        self.assertEqual(repeated.status, 200)
        self.assertFalse((await repeated.json())["corrected"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            audit_count = conn.execute(
                """
                SELECT COUNT(*) FROM partner_admin_actions
                WHERE action = 'correct_accrual'
                """
            ).fetchone()[0]
            old_value, new_value, reason = conn.execute(
                """
                SELECT old_value, new_value, reason
                FROM partner_admin_actions
                WHERE action = 'correct_accrual'
                """
            ).fetchone()
        self.assertEqual(audit_count, 1)
        self.assertEqual(json.loads(old_value)["reward_kopeks"], 10000)
        self.assertEqual(json.loads(new_value)["reward_kopeks"], 12500)
        self.assertEqual(reason, "Сверка начислений")

        paid_correction = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json={**payload, "payment_ref": "paid-payment"},
        )
        self.assertEqual(paid_correction.status, 409)

    async def test_admin_can_apply_a_later_matching_rule_to_manual_review(self):
        import database

        admin_id = config.ADMIN_IDS[-1]
        ambassador_id = 987654
        database.assign_ambassador(ambassador_id, admin_id, True)
        now = int(time.time())
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO partner_attributions (
                        payment_ref, user_id, ambassador_user_id, promo_code,
                        city, tariff, discount_amount_kopeks, reward_kopeks,
                        status, rules_snapshot, provider_payment_id,
                        created_at, updated_at
                    ) VALUES (
                        'manual-review-payment', 123456, ?, 'PARTNER',
                        'Москва', 'subscription_30', 7500, 0,
                        'waiting_confirmation', ?, 'provider-manual-review',
                        ?, ?
                    )
                    """,
                    (
                        ambassador_id,
                        json.dumps({
                            "missing_rule": True,
                            "city": "Москва",
                            "tariff": "subscription_30",
                            "payment_kind": "initial",
                        }),
                        now,
                        now,
                    ),
                )
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        request_payload = {
            "action": "reprocess_accrual",
            "payment_ref": "manual-review-payment",
        }
        no_rule = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json=request_payload,
        )
        self.assertEqual(no_rule.status, 200)
        self.assertFalse((await no_rule.json())["applied"])
        self.assertEqual(
            database.get_partner_admin_overview()["manual_review"][0]["status"],
            "waiting_confirmation",
        )

        database.save_partner_reward_rule(
            None,
            ambassador_id,
            "Москва",
            "subscription_30",
            15,
            4500,
            True,
            False,
            None,
            None,
            True,
            admin_id,
            "Правило для ручной проверки",
        )
        applied = await self.client.post(
            "/api/admin/partners",
            headers=admin_headers,
            json=request_payload,
        )
        self.assertEqual(applied.status, 200)
        result = await applied.json()
        self.assertTrue(result["applied"])
        self.assertEqual(result["attribution"]["status"], "available")
        self.assertEqual(result["attribution"]["reward_kopeks"], 4500)
        self.assertEqual(result["attribution"]["discount_amount_kopeks"], 7500)
        self.assertEqual(database.get_partner_dashboard(
            ambassador_id
        )["available_balance_kopeks"], 4500)
        with closing(sqlite3.connect(self.db_path)) as conn:
            old_value, new_value, reason = conn.execute(
                """
                SELECT old_value, new_value, reason
                FROM partner_admin_actions
                WHERE action = 'apply_rule'
                """
            ).fetchone()
        self.assertEqual(
            json.loads(old_value)["status"],
            "waiting_confirmation",
        )
        self.assertEqual(
            json.loads(new_value)["status"],
            "available",
        )
        self.assertEqual(reason, "Applied configured reward rule 1")

    async def test_gamification_events_are_server_verified_and_idempotent(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        response = await self.client.post(
            "/api/gamification/action",
            headers=headers,
            json={
                "action": "training_complete",
                "event_key": "training:first:123456",
                "work_type": "taxi",
            },
        )
        self.assertEqual(response.status, 400)

        for _ in range(2):
            dashboard = await self.client.get(
                "/api/dashboard?work_type=taxi&period=week",
                headers=headers,
            )
            self.assertEqual(dashboard.status, 200)

        with closing(sqlite3.connect(self.db_path)) as conn:
            forecast_events = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND action = 'forecast_view'
                """,
                (123456,),
            ).fetchone()[0]
            training_events = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND action = 'training_complete'
                """,
                (123456,),
            ).fetchone()[0]
            task_progress = conn.execute(
                """
                SELECT progress FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = 'daily-analysis'
                """,
                (123456,),
            ).fetchone()[0]
        self.assertEqual(forecast_events, 1)
        self.assertEqual(training_events, 0)
        self.assertEqual(task_progress, 1)

    async def test_onboarding_does_not_count_as_goal_and_goal_save_is_idempotent(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with closing(sqlite3.connect(self.db_path)) as conn:
            initial_progress = conn.execute(
                """
                SELECT progress FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = 'taxi-goal'
                """,
                (123456,),
            ).fetchone()
        self.assertIsNone(initial_progress)

        payload = {
            "work_type": "taxi",
            "period_type": "week",
            "metric_type": "net_profit",
            "target_value": 12000,
        }
        for _ in range(2):
            response = await self.client.put(
                "/api/goals",
                headers=headers,
                json=payload,
            )
            self.assertEqual(response.status, 200)
        with closing(sqlite3.connect(self.db_path)) as conn:
            goal_progress = conn.execute(
                """
                SELECT progress FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = 'taxi-goal'
                """,
                (123456,),
            ).fetchone()[0]
            goal_rewards = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND action IN ('goal_set', 'first_goal')
                """,
                (123456,),
            ).fetchone()[0]
        self.assertEqual(goal_progress, 1)
        self.assertEqual(goal_rewards, 2)

    async def test_shift_submission_awards_report_and_expense_events(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "district": config.MOSCOW_DISTRICTS[0],
                "gross_income": 5000,
                "tips": 0,
                "fuel_cost": 500,
                "commission_cost": 0,
                "maintenance_cost": 0,
                "other_cost": 0,
                "hours_worked": 4,
            },
        )
        self.assertEqual(response.status, 200)
        with closing(sqlite3.connect(self.db_path)) as conn:
            shift_rewards = conn.execute(
                """
                SELECT action, COUNT(*) FROM xp_events
                WHERE user_id = ? AND action IN ('shift_report', 'expense_added')
                GROUP BY action ORDER BY action
                """,
                (123456,),
            ).fetchall()
            progress = conn.execute(
                """
                SELECT task_slug, progress FROM gamification_task_progress
                WHERE user_id = ? AND task_slug IN ('weekly-shifts', 'daily-expenses')
                ORDER BY task_slug
                """,
                (123456,),
            ).fetchall()
        self.assertEqual(shift_rewards, [("expense_added", 1), ("shift_report", 1)])
        self.assertEqual(progress, [("daily-expenses", 1), ("weekly-shifts", 1)])

    async def test_gamification_task_progress_ignores_duplicate_events(self):
        import database

        current = database.get_moscow_time()
        week_key = (current - timedelta(days=current.weekday())).strftime("%Y-%m-%d")
        for event_key in ("shift:one", "shift:one", "shift:two"):
            database.update_gamification_task(
                123456,
                "shift_report",
                "taxi",
                event_key,
                now=current,
            )

        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                """
                SELECT progress, completed_at FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = 'weekly-shifts' AND period_key = ?
                """,
                (123456, week_key),
            ).fetchone()
        self.assertEqual(row, (2, None))

        database.update_gamification_task(
            123456,
            "shift_report",
            "taxi",
            "shift:three",
            now=current,
        )
        database.update_gamification_task(
            123456,
            "shift_report",
            "taxi",
            "shift:three",
            now=current,
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                """
                SELECT progress, completed_at FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = 'weekly-shifts' AND period_key = ?
                """,
                (123456, week_key),
            ).fetchone()
            reward_count = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND event_key = ?
                """,
                (123456, f"task:weekly-shifts:{week_key}"),
            ).fetchone()[0]
        self.assertEqual(row[0], 3)
        self.assertIsNotNone(row[1])
        self.assertEqual(reward_count, 1)

    async def test_unlocked_achievement_awards_xp_only_once(self):
        import database

        await self.complete_onboarding()
        unlocked_at = database.get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO user_achievements (user_id, slug, progress, unlocked_at)
                VALUES (?, 'first_start', 1, ?)
                ON CONFLICT(user_id, slug) DO UPDATE SET
                    progress = excluded.progress,
                    unlocked_at = excluded.unlocked_at
                """,
                (123456, unlocked_at),
            )
            conn.execute(
                """
                DELETE FROM xp_events
                WHERE user_id = ? AND event_key = 'achievement:first_start'
                """,
                (123456,),
            )
        database.unlock_gamification_achievements(123456)
        database.unlock_gamification_achievements(123456)

        with closing(sqlite3.connect(self.db_path)) as conn:
            reward = conn.execute(
                """
                SELECT xp FROM xp_events
                WHERE user_id = ? AND event_key = 'achievement:first_start'
                """,
                (123456,),
            ).fetchone()
            reward_count = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND action = 'achievement_reward'
                """,
                (123456,),
            ).fetchone()[0]
        self.assertEqual(reward, (50,))
        self.assertEqual(reward_count, 1)

    async def test_active_work_profile_is_persisted_and_restored(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/profile/directions",
            headers=headers,
            json={"work_type": "courier"},
        )
        self.assertEqual(response.status, 200)
        response = await self.client.put(
            "/api/profile/active",
            headers=headers,
            json={"work_type": "courier"},
        )
        self.assertEqual(response.status, 200)
        response = await self.client.get("/api/profile", headers=headers)
        profile = await response.json()
        self.assertEqual(profile["work_type"], "courier")
        self.assertEqual(database.get_active_work_profile(123456), "courier")

    async def test_work_goals_are_profile_separated_and_calculate_progress(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.put(
            "/api/goals",
            headers=headers,
            json={
                "work_type": "taxi",
                "period_type": "week",
                "metric_type": "net_profit",
                "target_value": 8000,
            },
        )
        self.assertEqual(response.status, 200)
        shift_id = database.add_work_shift(
            123456,
            "taxi",
            "Арбат",
            10000,
            0,
            1000,
            0,
            0,
            0,
            8,
            tax_cost=200,
            cash_expenses_known=True,
        )
        self.assertGreater(shift_id, 0)
        response = await self.client.get(
            "/api/goals?work_type=taxi",
            headers=headers,
        )
        goals = (await response.json())["goals"]
        taxi_goal = next(
            goal for goal in goals
            if goal["metric_type"] == "net_profit"
        )
        self.assertEqual(taxi_goal["current_value"], 8800)
        self.assertEqual(taxi_goal["progress_percent"], 100)
        with closing(sqlite3.connect(self.db_path)) as conn:
            achievement = conn.execute(
                """
                SELECT progress, unlocked_at FROM user_achievements
                WHERE user_id = ? AND slug = 'goal_seeker'
                """,
                (123456,),
            ).fetchone()
        self.assertEqual(achievement[0], 1)
        self.assertIsNone(achievement[1])

    async def test_active_shift_can_pause_resume_and_complete(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/shifts/start",
            headers=headers,
            json={"work_type": "taxi", "district": "Арбат"},
        )
        self.assertEqual(response.status, 200)
        shift = (await response.json())["shift"]
        self.assertEqual(shift["work_type"], "taxi")

        response = await self.client.post(
            f"/api/shifts/{shift['id']}/active",
            headers=headers,
            json={"action": "pause"},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["shift"]["status"], "paused")

        response = await self.client.post(
            f"/api/shifts/{shift['id']}/active",
            headers=headers,
            json={"action": "resume"},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["shift"]["status"], "active")

        response = await self.client.post(
            f"/api/shifts/{shift['id']}/complete",
            headers=headers,
            json={
                "gross_income": 5000,
                "tips": 500,
                "fuel_cost": 600,
                "commission_cost": 300,
                "maintenance_cost": 0,
                "other_cost": 0,
                "rental_cost": 0,
                "insurance_cost": 0,
                "tax_cost": 0,
                "depreciation_cost": 0,
                "charging_cost": 0,
                "connectivity_cost": 0,
                "hours_worked": 4,
                "distance_km": 50,
                "orders_count": 8,
                "orders_count_known": True,
            },
        )
        self.assertEqual(response.status, 200)
        completed = await response.json()
        self.assertTrue(completed["saved"])
        self.assertGreater(completed["completed_shift_id"], 0)

        response = await self.client.get(
            "/api/shifts/active?work_type=taxi",
            headers=headers,
        )
        self.assertIsNone((await response.json())["shift"])

    async def test_active_shift_duration_excludes_accumulated_and_current_pauses(self):
        await self.complete_onboarding(
            {"X-Telegram-Init-Data": self.init_data}
        )
        import database

        started = datetime(2026, 12, 16, 8, 0)
        with patch("database.get_moscow_time", return_value=started):
            shift = database.start_active_work_shift(123456, "taxi")
        with patch(
            "database.get_moscow_time",
            return_value=started + timedelta(hours=1),
        ):
            database.set_active_work_shift_status(
                123456,
                shift["id"],
                "paused",
            )
        with patch(
            "database.get_moscow_time",
            return_value=started + timedelta(hours=2),
        ):
            database.set_active_work_shift_status(
                123456,
                shift["id"],
                "active",
            )
        with patch(
            "database.get_moscow_time",
            return_value=started + timedelta(hours=3),
        ):
            database.set_active_work_shift_status(
                123456,
                shift["id"],
                "paused",
            )

        with patch(
            "database.get_moscow_time",
            return_value=started + timedelta(hours=4),
        ):
            completed = database.complete_active_work_shift(
                123456,
                shift["id"],
                {"hours_worked": 8},
            )

        self.assertEqual(completed["hours_worked"], 2)
        saved = database.get_work_shift(123456, completed["completed_shift_id"])
        self.assertEqual(saved["hours_worked"], 2)

    async def test_configured_admin_has_access_without_subscription(self):
        import database

        admin_id = config.ADMIN_IDS[-1]
        admin_headers = {
            "X-Telegram-Init-Data": signed_init_data(
                {"id": admin_id, "first_name": "Admin"},
                config.BOT_TOKEN,
                int(time.time()),
            )
        }
        await self.complete_onboarding(admin_headers)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE user_subscriptions SET trial_expires_at = 0 WHERE user_id = ?",
                (admin_id,),
            )
            conn.commit()

        profile_response = await self.client.get(
            "/api/profile", headers=admin_headers
        )
        profile = await profile_response.json()
        self.assertEqual(profile["subscription"]["status"], "admin")
        self.assertTrue(profile["subscription"]["active"])

        dashboard_response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=week",
            headers=admin_headers,
        )
        self.assertEqual(dashboard_response.status, 200)

    async def test_yookassa_payment_requires_terms_and_persists_selected_plan(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        self.assertEqual(
            database.get_subscription_access(123456)["status"], "free"
        )

        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-payment-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/checkout",
                },
            },
        ) as create_payment:
            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": False},
            )
            self.assertEqual(response.status, 400)
            create_payment.assert_not_called()

            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": []},
            )
            self.assertEqual(response.status, 400)
            create_payment.assert_not_called()

            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )

        self.assertEqual(response.status, 200)
        payment_response = await response.json()
        self.assertEqual(
            payment_response["confirmation_url"],
            "https://yookassa.example/checkout",
        )
        create_payment.assert_called_once()
        self.assertEqual(create_payment.call_args.args[1], 123456)
        self.assertEqual(create_payment.call_args.args[4], "premium")
        self.assertEqual(
            database.get_yookassa_payment(payment_response["payment_ref"])["status"],
            "pending",
        )
        self.assertEqual(
            database.get_yookassa_payment(payment_response["payment_ref"])["plan_id"],
            "premium",
        )
        self.assertEqual(database.get_subscription_access(123456)["status"], "free")

    def seed_pro_invoice(self, provider_id, amount=49900, promo="", partner=None):
        """Synthetic snapshot as stored before the one-plan rollout."""
        import database
        database.save_yookassa_terms(123456)
        now = int(time.time())
        ref = "ref-" + provider_id
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO yookassa_payments (payment_ref,user_id,kind,idempotence_key,"
                "provider_payment_id,period_start,plan_id,confirmation_url,amount_kopeks,"
                "list_price_kopeks,promo_code,promo_ambassador_user_id,promo_discount_percent,"
                "created_at,updated_at) VALUES (?,123456,'initial',?,?,?,'pro',?,?,?,?,?,?,?,?)",
                (ref, "key-" + ref, provider_id, now, "https://example.invalid/old", amount,
                 49900 if amount is not None else None, promo, partner, 15 if promo else None, now, now))
        return database.get_yookassa_payment(ref)

    async def test_retired_plan_rejected_before_provider_or_terms(self):
        import database
        import yookassa
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        with patch("yookassa.is_configured", return_value=True), patch("yookassa._request") as send:
            for plan in ("pro", "legacy"):
                for path in ("payment", "promo-preview"):
                    response = await self.client.post("/api/subscription/" + path, headers=headers,
                        json={"accept_terms": True, "plan_id": plan, "expected_amount_kopeks": 49900})
                    self.assertEqual(response.status, 409)
                    self.assertIn("Premium", await response.text())
                with self.assertRaises(ValueError):
                    database.start_yookassa_payment(123456, plan_id=plan)
                with self.assertRaises(ValueError):
                    yookassa.create_subscription_payment("ref", 123456, "url", "key", plan)
            send.assert_not_called()
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertIsNone(conn.execute("SELECT terms_accepted_at FROM user_subscriptions WHERE user_id=123456").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM yookassa_payments").fetchone()[0], 0)

    async def test_single_catalog_and_old_access_without_rewriting_subscription(self):
        import database
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        until = int(time.time()) + 6000
        with closing(sqlite3.connect(self.db_path)) as conn:
            for raw in ("legacy", "pro", "premium"):
                conn.execute("UPDATE user_subscriptions SET plan_id=?, paid_until=? WHERE user_id=123456", (raw, until))
                conn.commit()
                database.init_db()
                response = await self.client.get("/api/profile", headers=headers)
                sub = (await response.json())["subscription"]
                self.assertEqual([(p["id"], p["price_rub"]) for p in sub["plans"]], [("free", 0), ("premium", 299)])
                self.assertEqual((sub["plan_id"], sub["status"], sub["paid_until"]), ("premium", "paid", until))
                self.assertTrue({"long_forecast", "advanced_analytics", "notifications"} <= set(sub["features"]))
                self.assertEqual(conn.execute("SELECT plan_id, paid_until FROM user_subscriptions WHERE user_id=123456").fetchone(), (raw, until))
                self.assertEqual(database.get_subscription_access(123456, now=until)["plan_id"], "free")

    async def test_pre_rollout_pro_invoice_migration_and_exact_webhook(self):
        import database
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        snapshot = self.seed_pro_invoice("old-pro", amount=None)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("ALTER TABLE yookassa_payments DROP COLUMN had_paid_period")
        database.init_db()
        database.init_db()
        self.assertEqual(database.get_yookassa_payment(snapshot["payment_ref"]), snapshot)
        self.assertEqual(subscriptions.payment_amount_kopeks(snapshot), 49900)
        self.assertEqual(subscriptions.payment_amount_kopeks({"plan_id": "legacy"}), 50000)
        pay = {"id": "old-pro", "status": "succeeded", "paid": True,
               "metadata": {"user_id": "123456", "plan_id": "pro", "purpose": "subscription",
                            "payment_ref": snapshot["payment_ref"]},
               "amount": {"currency": "RUB", "value": "299.00"}}
        notice = {"event": "payment.succeeded", "object": {"id": pay["id"]}}
        with patch("yookassa.is_configured", return_value=True), patch("yookassa.get_payment", return_value=pay):
            async def notify():
                return (await self.client.post("/api/yookassa/webhook", json=notice)).status

            self.assertEqual(await notify(), 502)
            self.assertEqual(database.get_subscription_access(123456)["status"], "free")
            pay["amount"]["value"] = "499.00"
            self.assertEqual(await notify(), 200)
            sub = database.get_subscription_access(123456)
            self.assertEqual((sub["status"], sub["plan_id"]), ("paid", "premium"))
            self.assertEqual(await notify(), 200)
            self.assertEqual(database.get_subscription_access(123456)["paid_until"], sub["paid_until"])
            self.assertEqual(database.get_yookassa_payment(snapshot["payment_ref"])["plan_id"], "pro")
            # A refund notice is not evidence of a successful charge.
            refund = await self.client.post("/api/yookassa/webhook", json={
                "event": "refund.succeeded", "object": {"id": "synthetic-refund", "payment_id": pay["id"]}})
            self.assertEqual(refund.status, 200)
            self.assertEqual(database.get_subscription_access(123456)["paid_until"], sub["paid_until"])

    async def test_pro_promo_then_premium_extension_one_partner_reward(self):
        import database
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        partner, admin = 99119, config.ADMIN_IDS[0]
        database.assign_ambassador(partner, admin)
        database.create_partner_promo_code(partner, "ONCE15", 15, admin)
        database.save_partner_reward_rule(None, partner, "Москва", "subscription_30",
                                          15, 25000, True, False, None, None, True, admin)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO driver_profiles(user_id,work_type,city,updated_at) "
                         "VALUES(123456,'taxi','Москва','2026-12-29')")
        old = self.seed_pro_invoice("pro15", 42415, "ONCE15", partner)
        provider = {"id": "pro15", "status": "succeeded", "paid": True,
                    "amount": {"currency": "RUB", "value": "424.15"},
                    "metadata": {"user_id": "123456", "payment_ref": old["payment_ref"],
                                 "purpose": "subscription", "plan_id": "pro"}}

        async def notify_twice():
            for _ in range(2):
                response = await self.client.post("/api/yookassa/webhook", json={
                    "event": "payment.succeeded", "object": {"id": provider["id"]}})
                self.assertEqual(response.status, 200)

        def send(method, path, *, payload=None, idempotence_key=None):
            if method == "POST":
                self.assertEqual(payload["metadata"]["plan_id"], "premium")
                self.assertEqual(payload["amount"], {"value": "254.15", "currency": "RUB"})
                provider.update(id="new15", status="pending", paid=False, metadata=payload["metadata"],
                                amount=payload["amount"], confirmation={"confirmation_url": "https://example.invalid/new"})
            return provider

        with patch("yookassa.is_configured", return_value=True), patch("yookassa._request", side_effect=send):
            await notify_twice()
            expiry = database.get_subscription_access(123456)["paid_until"]
            first = database.get_yookassa_payment(old["payment_ref"])
            new = await self.client.post("/api/subscription/payment", headers=headers,
                json={"accept_terms": True, "promo_code": "once15", "expected_amount_kopeks": 25415})
            self.assertEqual(new.status, 200)
            ref = (await new.json())["payment_ref"]
            self.assertEqual(database.get_yookassa_payment(ref)["period_start"], expiry)
            provider.update(status="succeeded", paid=True)
            await notify_twice()
            self.assertEqual(database.get_subscription_access(123456)["paid_until"],
                             expiry + subscriptions.SUBSCRIPTION_PERIOD_SECONDS)
            self.assertEqual(database.get_yookassa_payment(old["payment_ref"]), first)
            self.assertEqual(database.get_yookassa_payment(ref)["had_paid_period"], 1)
            with closing(sqlite3.connect(self.db_path)) as conn:
                self.assertEqual(conn.execute("SELECT payment_ref, discount_amount_kopeks, reward_kopeks "
                                              "FROM partner_attributions").fetchall(),
                                 [(old["payment_ref"], 7485, 25000)])

    async def test_prior_paid_period_without_yookassa_history_is_not_acquisition(self):
        import database
        admin = config.ADMIN_IDS[0]
        database.assign_ambassador(99120, admin)
        database.create_partner_promo_code(99120, "AGAIN", 15, admin)
        for uid, raw in enumerate(("legacy", "pro", "premium", "stars"), 99400):
            database.get_subscription_access(uid)
            database.save_yookassa_terms(uid)
            end = int(time.time()) + 1800
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                if raw == "stars":
                    conn.execute("INSERT INTO telegram_star_payments VALUES ('star',?,'','XTR',1,1,1)", (uid,))
                else:
                    conn.execute("UPDATE user_subscriptions SET plan_id=?, paid_until=? WHERE user_id=?", (raw,end,uid))
            pending = database.start_yookassa_payment(uid, promo_code="AGAIN")
            ref = pending["payment_ref"]
            self.assertEqual((pending["plan_id"], pending["amount_kopeks"]), ("premium", 25415))
            pay = {"id": "again-" + raw, "status": "succeeded", "paid": True,
                   "metadata": {"user_id": str(uid), "plan_id": "premium", "purpose": "subscription", "payment_ref": ref},
                   "amount": {"currency": "RUB", "value": "254.15"}}
            for _ in range(2):
                self.assertTrue(database.record_yookassa_payment(ref, pay))
            self.assertEqual(database.get_partner_dashboard(99120)["attributions"], [])

    async def test_yookassa_replaces_expired_confirmation_link(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        provider_payments = [
            {
                "id": "yk-expired-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/expired",
                },
            },
            {
                "id": "yk-replacement-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/replacement",
                },
            },
        ]
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            side_effect=provider_payments,
        ) as create_payment:
            first_response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )
            first_payment = await first_response.json()

            with patch(
                "yookassa.get_payment",
                return_value={
                    "id": "yk-expired-1",
                    "status": "canceled",
                    "amount": {"value": "299.00", "currency": "RUB"},
                    "metadata": {
                        "payment_ref": first_payment["payment_ref"],
                        "user_id": "123456",
                        "purpose": "subscription",
                        "plan_id": "premium",
                    },
                },
            ):
                second_response = await self.client.post(
                    "/api/subscription/payment",
                    headers=headers,
                    json={"accept_terms": True, "plan_id": "premium"},
                )

        self.assertEqual(second_response.status, 200)
        replacement = await second_response.json()
        self.assertEqual(
            replacement["confirmation_url"],
            "https://yookassa.example/replacement",
        )
        self.assertNotEqual(replacement["payment_ref"], first_payment["payment_ref"])
        self.assertEqual(
            database.get_yookassa_payment(first_payment["payment_ref"])["status"],
            "canceled",
        )
        self.assertEqual(create_payment.call_count, 2)
        self.assertEqual(create_payment.call_args.args[4], "premium")
        self.assertEqual(
            database.get_yookassa_payment(replacement["payment_ref"])["plan_id"],
            "premium",
        )

    async def test_yookassa_replaces_canceled_payment_when_switching_plans(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        provider_payments = [
            {
                "id": "yk-new-premium",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/new-premium",
                },
            },
        ]
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            side_effect=provider_payments,
        ) as create_payment, patch(
            "yookassa.get_payment",
            return_value={
                "id": "yk-old-pro",
                "status": "canceled",
                "amount": {"value": "499.00", "currency": "RUB"},
                "metadata": {
                    "user_id": "123456",
                    "purpose": "subscription",
                    "plan_id": "pro",
                },
            },
        ) as get_payment:
            first_payment = self.seed_pro_invoice("yk-old-pro")
            get_payment.return_value["metadata"]["payment_ref"] = (
                first_payment["payment_ref"]
            )

            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )

        self.assertEqual(response.status, 200)
        replacement = await response.json()
        self.assertEqual(
            replacement["confirmation_url"],
            "https://yookassa.example/new-premium",
        )
        self.assertEqual(create_payment.call_count, 1)
        self.assertEqual(create_payment.call_args.args[4], "premium")
        self.assertEqual(
            database.get_yookassa_payment(first_payment["payment_ref"])["status"],
            "canceled",
        )
        self.assertEqual(
            database.get_yookassa_payment(replacement["payment_ref"])["plan_id"],
            "premium",
        )

    async def test_yookassa_keeps_active_payment_conflict_when_switching_plans(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-active-pro",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/active-pro",
                },
            },
        ) as create_payment:
            first_payment = self.seed_pro_invoice("yk-active-pro")
            with patch(
                "yookassa.get_payment",
                return_value={
                    "id": "yk-active-pro",
                    "status": "pending",
                    "amount": {"value": "499.00", "currency": "RUB"},
                    "metadata": {
                        "payment_ref": first_payment["payment_ref"],
                        "user_id": "123456",
                        "purpose": "subscription",
                        "plan_id": "pro",
                    },
                },
            ):
                response = await self.client.post(
                    "/api/subscription/payment",
                    headers=headers,
                    json={"accept_terms": True, "plan_id": "premium"},
                )

        self.assertEqual(response.status, 409)
        self.assertEqual(create_payment.call_count, 0)
        self.assertEqual(
            database.get_yookassa_payment(first_payment["payment_ref"])["status"],
            "pending",
        )

    async def test_yookassa_replaces_pending_payment_after_expiration_time(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        provider_payments = [
            {
                "id": "yk-expired-time-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/expired",
                },
            },
            {
                "id": "yk-replacement-time-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/replacement",
                },
            },
        ]
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            side_effect=provider_payments,
        ) as create_payment:
            first_response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True},
            )
            first_payment = await first_response.json()
            with patch(
                "yookassa.get_payment",
                return_value={
                    "id": "yk-expired-time-1",
                    "status": "pending",
                    "expires_at": "2000-01-01T00:00:00+00:00",
                    "amount": {"value": "299.00", "currency": "RUB"},
                    "metadata": {
                        "payment_ref": first_payment["payment_ref"],
                        "user_id": "123456",
                        "purpose": "subscription",
                        "plan_id": "premium",
                    },
                },
            ):
                response = await self.client.post(
                    "/api/subscription/payment",
                    headers=headers,
                    json={"accept_terms": True},
                )

        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertEqual(
            result["confirmation_url"],
            "https://yookassa.example/replacement",
        )
        self.assertEqual(create_payment.call_count, 2)

    async def test_yookassa_status_refresh_rejects_mismatched_amount(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-wrong-amount",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/checkout",
                },
            },
        ) as create_payment:
            first_response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )
            first_payment = await first_response.json()
            provider_payment = {
                "id": "yk-wrong-amount",
                "status": "pending",
                "amount": {"value": "500.00", "currency": "RUB"},
                "metadata": {
                    "payment_ref": first_payment["payment_ref"],
                    "user_id": "123456",
                    "purpose": "subscription",
                    "plan_id": "premium",
                },
            }
            with patch("yookassa.get_payment", return_value=provider_payment):
                response = await self.client.post(
                    "/api/subscription/payment",
                    headers=headers,
                    json={"accept_terms": True, "plan_id": "premium"},
                )

        self.assertEqual(response.status, 502)
        self.assertEqual(create_payment.call_count, 1)
        self.assertEqual(
            database.get_subscription_access(123456)["status"],
            "free",
        )

    async def test_yookassa_one_time_payment_does_not_save_payment_method(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch("config.YOOKASSA_RECURRING_ENABLED", False), patch(
            "yookassa.is_configured", return_value=True
        ), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-one-time-1",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/checkout",
                },
            },
        ):
            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True},
            )
        self.assertEqual(response.status, 200)
        provider_payment = {
            "id": "yk-one-time-1",
            "status": "succeeded",
            "paid": True,
            "amount": {"value": "299.00", "currency": "RUB"},
            "currency": "RUB",
            "metadata": {
                "payment_ref": (await response.json())["payment_ref"],
                "user_id": "123456",
                "purpose": "subscription",
                "plan_id": "premium",
            },
            "payment_method": {"id": "pm-must-not-be-saved", "saved": True},
        }
        with patch("config.YOOKASSA_RECURRING_ENABLED", False), patch(
            "yookassa.is_configured", return_value=True
        ), patch("yookassa.get_payment", return_value=provider_payment):
            response = await self.client.post(
                "/api/yookassa/webhook",
                json={
                    "event": "payment.succeeded",
                    "object": {"id": "yk-one-time-1"},
                },
            )
        self.assertEqual(response.status, 200)
        access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "paid")
        self.assertFalse(access["auto_renew"])
        self.assertFalse(access["payment_method_saved"])
        self.assertFalse(access["auto_renew_available"])
        self.assertEqual(database.get_due_yookassa_subscriptions(), [])

    async def test_discounted_checkout_snapshot_provider_and_activation(self):
        import database
        import yookassa

        admin = config.ADMIN_IDS[0]
        partner = 867520
        database.assign_ambassador(partner, admin)
        for code, percent in (("ТЕСТ15", 15), ("НОЛЬ", 0), ("ПОЛНЫЙ", 100)):
            database.create_partner_promo_code(partner, code, percent, admin)
        database.save_partner_reward_rule(None, partner, "Москва", "subscription_30",
                                          20, 7000, True, False, None, None, True, admin)
        partner_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": partner}, config.BOT_TOKEN, int(time.time())
        )}
        await self.complete_onboarding(partner_headers)
        endpoint = "/api/subscription/payment"
        preview = "/api/subscription/promo-preview"
        webhook = "/api/yookassa/webhook"
        for user_id, plan, kopeks, rubles, discount in (
            (867521, "premium", 25415, "254.15", 4485),
            (867522, "premium", 25415, "254.15", 4485),
        ):
            headers = {"X-Telegram-Init-Data": signed_init_data(
                {"id": user_id}, config.BOT_TOKEN, int(time.time())
            )}
            await self.complete_onboarding(headers)
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute(
                    "INSERT INTO driver_profiles (user_id, work_type, city, updated_at) "
                    "VALUES (?, 'taxi', 'Москва', '2027-01-01') "
                    "ON CONFLICT(user_id, work_type) DO UPDATE SET city = excluded.city",
                    (user_id,),
                )
            # A second synthetic acquisition uses the same price and a different rule.
            reward = 25000 if user_id == 867522 else 7000
            if user_id == 867522:
                database.save_partner_reward_rule(None, partner, "Москва", "subscription_30",
                                                  15, reward, True, False, None, None, True, admin)
            quote = await self.client.post(preview, headers=headers, json={"plan_id": plan, "promo_code": " тест15 "})
            self.assertEqual((await quote.json())["amount_kopeks"], kopeks)
            zero = await self.client.post(preview, headers=headers, json={"plan_id": plan, "promo_code": "НОЛЬ"})
            self.assertEqual((await zero.json())["amount_kopeks"], subscriptions.plan_price(plan) * 100)
            free = await self.client.post(preview, headers=headers, json={"plan_id": plan, "promo_code": "ПОЛНЫЙ"})
            self.assertFalse((await free.json())["valid"])
            provider_id = f"synthetic-{user_id}"
            attempts = []
            provider_payment = {}

            def send(method, path, *, payload=None, idempotence_key=None):
                if method == "GET":
                    return provider_payment
                self.assertEqual((method, path), ("POST", "/payments"))
                attempts.append((idempotence_key, payload))
                if len(attempts) == 1:
                    raise yookassa.YooKassaError("Synthetic timeout")
                provider_payment.update(
                    id=provider_id, status="pending", amount=payload["amount"], metadata=payload["metadata"],
                    confirmation={"confirmation_url": "https://example.invalid/checkout"},
                )
                if len(attempts) == 2:
                    return {**provider_payment, "amount": {"value": "299.00", "currency": "RUB"}}
                return provider_payment

            body = {"accept_terms": True, "plan_id": plan, "promo_code": " тест15 ",
                    "expected_amount_kopeks": kopeks}
            with patch("yookassa.is_configured", return_value=True), patch("yookassa._request", side_effect=send):
                for promo, status in (("UNKNOWN", 400), ("ПОЛНЫЙ", 400)):
                    response = await self.client.post(endpoint, headers=headers, json={**body, "promo_code": promo})
                    self.assertEqual(response.status, status)
                stale = await self.client.post(endpoint, headers=headers, json={**body, "expected_amount_kopeks": kopeks + 1})
                self.assertEqual(stale.status, 409)
                self.assertEqual(attempts, [])
                for _ in range(2):
                    failed = await self.client.post(endpoint, headers=headers, json=body)
                    self.assertEqual(failed.status, 502)
                self.assertIsNone(database.get_pending_yookassa_payment(user_id)["provider_payment_id"])
                created = await self.client.post(endpoint, headers=headers, json=body)
                self.assertEqual(created.status, 200)
                payment_ref = (await created.json())["payment_ref"]
                repeated = await self.client.post(endpoint, headers=headers, json=body)
                self.assertEqual((await repeated.json())["payment_ref"], payment_ref)
                self.assertEqual(len(attempts), 3)
                self.assertEqual(attempts[0], attempts[1])
                self.assertEqual(attempts[1], attempts[2])
                self.assertEqual(attempts[0][1]["amount"], {"value": rubles, "currency": "RUB"})
                snapshot = database.get_yookassa_payment(payment_ref)
                self.assertEqual((snapshot["amount_kopeks"], snapshot["promo_code"]), (kopeks, "ТЕСТ15"))
                self.assertEqual(snapshot["list_price_kopeks"], kopeks + discount)
                self.assertFalse(database.record_yookassa_payment(payment_ref, {
                    **provider_payment, "status": "succeeded", "paid": True,
                    "amount": {"value": "299.00", "currency": "RUB"},
                }))

                notification = {"event": "payment.succeeded", "object": {"id": provider_id}}
                provider_payment.update(status="succeeded", paid=True)
                actual = provider_payment["amount"]
                provider_payment["amount"] = {"value": "299.00", "currency": "RUB"}
                mismatch = await self.client.post(webhook, json=notification)
                self.assertEqual(mismatch.status, 502)
                self.assertNotEqual(database.get_subscription_access(user_id)["status"], "paid")
                provider_payment["amount"] = actual
                # Confirmation must use the original list price even if the catalogue changed.
                with patch.dict(subscriptions.PLANS[plan], {"price_rub": 999}):
                    activated = await self.client.post(webhook, json=notification)
                self.assertEqual(activated.status, 200)
                paid_until = database.get_subscription_access(user_id)["paid_until"]
                repeat = await self.client.post(webhook, json=notification)
                self.assertEqual(repeat.status, 200)
                self.assertEqual(database.get_subscription_access(user_id)["paid_until"], paid_until)
                with closing(sqlite3.connect(self.db_path)) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT discount_amount_kopeks, reward_kopeks FROM partner_attributions WHERE payment_ref = ?",
                        (payment_ref,),
                    ).fetchall(), [(discount, reward)])
                report = await self.client.get("/api/partner/dashboard", headers=partner_headers)
                self.assertEqual(report.status, 200)
                attribution = next(
                    row for row in (await report.json())["attributions"] if row["payment_ref"] == payment_ref
                )
                self.assertEqual(attribution["discount_amount_kopeks"], discount)
                self.assertEqual(attribution["discount_verified"], 1)
                self.assertEqual(attribution["reward_kopeks"], reward)
                if reward == 25000:
                    self.assertEqual(snapshot["amount_kopeks"] - reward, 415)

    async def test_partner_report_keeps_history_and_marks_missing_discount_unknown(self):
        import database

        admin = config.ADMIN_IDS[0]
        partner = 867535
        database.assign_ambassador(partner, admin)
        database.create_partner_promo_code(partner, "REPORT15", 15, admin)
        partner_headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": partner}, config.BOT_TOKEN, int(time.time()),
        )}
        await self.complete_onboarding(partner_headers)
        for buyer, reason in ((867536, "missing_base"), (867537, "mismatched_amount"), (867538, "historical")):
            headers = {"X-Telegram-Init-Data": signed_init_data(
                {"id": buyer}, config.BOT_TOKEN, int(time.time()),
            )}
            await self.complete_onboarding(headers)
            database.save_yookassa_terms(buyer)
            order = database.start_yookassa_payment(buyer, promo_code="REPORT15", plan_id="premium")
            ref = order["payment_ref"]
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                if reason == "missing_base":
                    conn.execute("UPDATE yookassa_payments SET list_price_kopeks = NULL WHERE payment_ref = ?", (ref,))
                elif reason == "historical":
                    conn.execute(
                        "INSERT INTO partner_attributions (payment_ref,user_id,ambassador_user_id,promo_code,"
                        "discount_amount_kopeks,reward_kopeks,status,provider_payment_id,created_at,updated_at) "
                        "VALUES (?,?,?,'REPORT15',3812,7000,'paid','synthetic-historical',1,1)",
                        (ref, buyer, partner),
                    )
            actual = 25400 if reason == "mismatched_amount" else 25415
            self.assertTrue(database.record_partner_accrual(ref, f"synthetic-{buyer}", actual, "initial"))
            response = await self.client.get("/api/partner/dashboard", headers=partner_headers)
            self.assertEqual(response.status, 200)
            item = next(row for row in (await response.json())["attributions"] if row["payment_ref"] == ref)
            if reason == "historical":
                self.assertEqual((item["discount_amount_kopeks"], item["reward_kopeks"], item["status"]),
                                 (3812, 7000, "paid"))
                self.assertIsNone(item["discount_verified"])
                with closing(sqlite3.connect(self.db_path)) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT discount_amount_kopeks,reward_kopeks,status,updated_at FROM partner_attributions "
                        "WHERE payment_ref = ?", (ref,),
                    ).fetchone(), (3812, 7000, "paid", 1))
            else:
                self.assertIsNone(item["discount_amount_kopeks"])
                self.assertEqual(item["discount_verified"], 0)
                reviewed = next(
                    row for row in database.get_partner_admin_overview()["manual_review"] if row["payment_ref"] == ref
                )
                self.assertIsNone(reviewed["discount_amount_kopeks"])

    async def test_zero_percent_promo_checks_current_status_and_parallel_checkout(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        admin = config.ADMIN_IDS[0]
        partner = 867525
        database.assign_ambassador(partner, admin)
        database.create_partner_promo_code(partner, "ZERO", 0, admin)
        body = {"accept_terms": True, "plan_id": "premium", "promo_code": "zero",
                "expected_amount_kopeks": 29900}
        endpoint = "/api/subscription/payment"
        quote = await self.client.post("/api/subscription/promo-preview", headers=headers, json=body)
        self.assertTrue((await quote.json())["valid"])

        provider_calls = []

        def provider(method, path, *, payload=None, idempotence_key=None):
            if method == "POST":
                provider_calls.append((idempotence_key, payload))
            _, sent = provider_calls[0]
            return {"id": "synthetic-zero", "status": "pending", "metadata": sent["metadata"],
                    "amount": sent["amount"],
                    "confirmation": {"confirmation_url": "https://example.invalid/checkout"}}

        with patch("yookassa.is_configured", return_value=True), patch("yookassa._request", side_effect=provider):
            database.update_partner_promo_code("ZERO", 0, False, admin, "Synthetic disabled code")
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=body)).status, 400)
            database.update_partner_promo_code("ZERO", 0, True, admin, "Synthetic enabled code")
            database.assign_ambassador(partner, admin, False)
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=body)).status, 400)
            self.assertEqual(provider_calls, [])
            database.assign_ambassador(partner, admin, True)
            responses = await asyncio.gather(*(
                self.client.post(endpoint, headers=headers, json=body) for _ in range(2)
            ))
            self.assertEqual([response.status for response in responses], [200, 200])
            refs = [(await response.json())["payment_ref"] for response in responses]
            self.assertEqual(len(set(refs)), 1)
            self.assertTrue(all(call == provider_calls[0] for call in provider_calls))
            self.assertEqual(provider_calls[0][1]["amount"], {"value": "299.00", "currency": "RUB"})
            row = database.get_yookassa_payment(refs[0])
            self.assertEqual((row["amount_kopeks"], row["promo_discount_percent"]), (29900, 0))

    async def test_legacy_pending_promo_keeps_its_original_amount(self):
        import database

        user_id = 123456
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        admin = config.ADMIN_IDS[0]
        database.assign_ambassador(867530, admin)
        database.create_partner_promo_code(867530, "OLD15", 15, admin)
        database.save_yookassa_terms(user_id)
        old = database.start_yookassa_payment(user_id, promo_code="OLD15", plan_id="premium")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE yookassa_payments SET amount_kopeks = NULL, list_price_kopeks = NULL WHERE payment_ref = ?", (old["payment_ref"],))
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa._request",
        ) as provider_request:
            response = await self.client.post("/api/subscription/payment", headers=headers, json={
                "accept_terms": True, "plan_id": "premium", "promo_code": "OLD15", "expected_amount_kopeks": 25415,
            })
            self.assertEqual(response.status, 409)
            self.assertEqual(await response.text(), "A previous payment requires support verification")
            provider_request.assert_not_called()
            self.assertIsNone(database.get_yookassa_payment(old["payment_ref"])["provider_payment_id"])
        database.update_yookassa_payment(old["payment_ref"], "old-test-payment", "pending",
                                        "https://example.invalid/old-checkout")
        provider = {
            "id": "old-test-payment", "status": "pending", "paid": False,
            "metadata": {"payment_ref": old["payment_ref"], "user_id": str(user_id),
                         "purpose": "subscription", "plan_id": "premium"},
            "amount": {"value": "299.00", "currency": "RUB"},
        }
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.get_payment", return_value=provider,
        ), patch("yookassa.create_subscription_payment") as create:
            response = await self.client.post("/api/subscription/payment", headers=headers, json={
                "accept_terms": True, "plan_id": "premium", "promo_code": "OLD15", "expected_amount_kopeks": 25415,
            })
            self.assertEqual(response.status, 409)
            create.assert_not_called()
            snapshot = database.get_yookassa_payment(old["payment_ref"])
            self.assertEqual((snapshot["amount_kopeks"], snapshot["status"]), (None, "pending"))
            provider.update(status="succeeded", paid=True)
            existing = await self.client.post("/api/yookassa/webhook", json={
                "event": "payment.succeeded", "object": {"id": provider["id"]},
            })
            self.assertEqual(existing.status, 200)
            self.assertEqual(database.get_subscription_access(user_id)["status"], "paid")
            attribution = database.get_partner_dashboard(867530)["attributions"][0]
            self.assertIsNone(attribution["discount_amount_kopeks"])
            self.assertEqual(attribution["discount_verified"], 0)

    def test_yookassa_initial_payment_does_not_request_method_saving(self):
        import yookassa

        with patch("config.YOOKASSA_RECURRING_ENABLED", False), patch(
            "yookassa._request", return_value={}
        ) as request:
            yookassa.create_subscription_payment(
                "payment-ref",
                123456,
                "https://moventa.example/return",
                "idempotence-key",
            )
        self.assertFalse(request.call_args.kwargs["payload"]["save_payment_method"])

    def test_yookassa_payment_amount_matches_selected_plan(self):
        import yookassa

        for plan_id, amount in (("premium", "299.00"),):
            with self.subTest(plan_id=plan_id):
                with patch("yookassa._request", return_value={}) as request:
                    yookassa.create_subscription_payment(
                        "payment-ref",
                        123456,
                        "https://moventa.example/return",
                        "idempotence-key",
                        plan_id,
                    )

                payload = request.call_args.kwargs["payload"]
                self.assertEqual(
                    payload["amount"],
                    {"value": amount, "currency": "RUB"},
                )
                self.assertEqual(
                    payload["confirmation"],
                    {
                        "type": "redirect",
                        "return_url": "https://moventa.example/return",
                    },
                )
                self.assertEqual(payload["metadata"]["plan_id"], plan_id)

    async def test_yookassa_webhook_verifies_payment_and_can_cancel_auto_renewal(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-payment-2",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/checkout",
                },
            },
        ):
            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True},
            )
        self.assertEqual(response.status, 200)
        payment_ref = (await response.json())["payment_ref"]
        provider_payment = {
            "id": "yk-payment-2",
            "status": "succeeded",
            "paid": True,
            "amount": {"value": "299.00", "currency": "RUB"},
            "currency": "RUB",
            "metadata": {
                "payment_ref": payment_ref,
                "user_id": "123456",
                "purpose": "subscription",
                "plan_id": "premium",
            },
            "payment_method": {"id": "pm-saved", "saved": True},
        }
        with patch("config.YOOKASSA_RECURRING_ENABLED", True), patch(
            "yookassa.is_configured", return_value=True
        ), patch("yookassa.get_payment", return_value=provider_payment):
            response = await self.client.post(
                "/api/yookassa/webhook",
                json={
                    "event": "payment.succeeded",
                    "object": {"id": "yk-payment-2"},
                },
            )
        self.assertEqual(response.status, 200)
        with patch("config.YOOKASSA_RECURRING_ENABLED", True):
            access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "paid")
        self.assertTrue(access["auto_renew"])
        self.assertTrue(access["payment_method_saved"])
        first_paid_until = access["paid_until"]

        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.get_payment", return_value=provider_payment
        ):
            duplicate = await self.client.post(
                "/api/yookassa/webhook",
                json={
                    "event": "payment.succeeded",
                    "object": {"id": "yk-payment-2"},
                },
            )
        self.assertEqual(duplicate.status, 200)
        self.assertEqual(
            database.get_subscription_access(123456)["paid_until"],
            first_paid_until,
        )

        response = await self.client.post(
            "/api/subscription/cancel-renewal",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "paid")
        self.assertFalse(access["auto_renew"])
        self.assertFalse(access["payment_method_saved"])

    async def test_yookassa_canceled_and_pending_payments_do_not_activate_subscription(
        self,
    ):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        provider_payments = [
            {
                "id": "yk-canceled-one",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/one",
                },
            },
            {
                "id": "yk-pending-premium",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/premium",
                },
            },
        ]
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            side_effect=provider_payments,
        ):
            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )
            canceled_ref = (await response.json())["payment_ref"]
            canceled_payment = {
                "id": "yk-canceled-one",
                "status": "canceled",
                "amount": {"value": "299.00", "currency": "RUB"},
                "metadata": {
                    "payment_ref": canceled_ref,
                    "user_id": "123456",
                    "purpose": "subscription",
                    "plan_id": "premium",
                },
            }
            with patch("yookassa.get_payment", return_value=canceled_payment):
                canceled_response = await self.client.post(
                    "/api/yookassa/webhook",
                    json={
                        "event": "payment.canceled",
                        "object": {"id": "yk-canceled-one"},
                    },
                )

            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True, "plan_id": "premium"},
            )
            pending_ref = (await response.json())["payment_ref"]
            pending_payment = {
                "id": "yk-pending-premium",
                "status": "pending",
                "amount": {"value": "299.00", "currency": "RUB"},
                "metadata": {
                    "payment_ref": pending_ref,
                    "user_id": "123456",
                    "purpose": "subscription",
                    "plan_id": "premium",
                },
            }
            with patch("yookassa.get_payment", return_value=pending_payment):
                pending_response = await self.client.post(
                    "/api/yookassa/webhook",
                    json={
                        "event": "payment.succeeded",
                        "object": {"id": "yk-pending-premium"},
                    },
                )

        self.assertEqual(canceled_response.status, 200)
        self.assertEqual(pending_response.status, 502)
        self.assertEqual(
            database.get_yookassa_payment(canceled_ref)["status"],
            "canceled",
        )
        self.assertEqual(
            database.get_yookassa_payment(pending_ref)["status"],
            "pending",
        )
        access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "free")
        self.assertEqual(access["paid_until"], 0)

    async def test_yookassa_webhook_rejects_wrong_amount(self):
        import database

        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.create_subscription_payment",
            return_value={
                "id": "yk-payment-3",
                "status": "pending",
                "confirmation": {
                    "confirmation_url": "https://yookassa.example/checkout",
                },
            },
        ):
            response = await self.client.post(
                "/api/subscription/payment",
                headers=headers,
                json={"accept_terms": True},
            )
        payment_ref = (await response.json())["payment_ref"]
        provider_payment = {
            "id": "yk-payment-3",
            "status": "succeeded",
            "paid": True,
            "amount": {"value": "500.00", "currency": "RUB"},
            "currency": "RUB",
            "metadata": {
                "payment_ref": payment_ref,
                "user_id": "123456",
                "purpose": "subscription",
                "plan_id": "premium",
            },
        }
        with patch("yookassa.is_configured", return_value=True), patch(
            "yookassa.get_payment", return_value=provider_payment
        ):
            response = await self.client.post(
                "/api/yookassa/webhook",
                json={
                    "event": "payment.succeeded",
                    "object": {"id": "yk-payment-3"},
                },
            )
        self.assertEqual(response.status, 502)
        access = database.get_subscription_access(123456)
        self.assertEqual(access["status"], "free")
        self.assertEqual(access["paid_until"], 0)

    async def test_yookassa_renewal_is_not_charged_before_paid_period_ends(self):
        import database

        now = int(time.time())
        database.get_subscription_access(123456, now=now)
        database.save_yookassa_terms(123456, now=now)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                UPDATE user_subscriptions
                SET paid_until = ?, plan_id = 'legacy', yookassa_payment_method_id = ?,
                    auto_renew = 1
                WHERE user_id = ?
                """,
                (now + 120, "pm-saved", 123456),
            )
            conn.commit()

        self.assertEqual(database.get_due_yookassa_subscriptions(now=now), [])
        with patch("config.YOOKASSA_RECURRING_ENABLED", True):
            sub = database.get_subscription_access(123456, now=now)
            self.assertEqual((sub["plan_id"], sub["price_rub"], sub["renewal_price_rub"]), ("premium", 299, 500))
            due = database.get_due_yookassa_subscriptions(now=now + 120)
            self.assertEqual([item["user_id"] for item in due], [123456])
            payment = database.start_yookassa_payment(
                123456,
                "renewal",
                now=now + 120,
            )
        provider_payment = {
            "id": "yk-renewal-1",
            "status": "succeeded",
            "paid": True,
            "amount": {"value": "500.00", "currency": "RUB"},
            "currency": "RUB",
            "metadata": {
                "payment_ref": payment["payment_ref"],
                "user_id": "123456",
                "purpose": "subscription_renewal",
                "plan_id": "legacy",
            },
        }
        self.assertTrue(database.update_yookassa_payment(
            payment["payment_ref"],
            "yk-renewal-1",
            "succeeded",
            now=now + 120,
        ))
        with patch("config.YOOKASSA_RECURRING_ENABLED", True):
            self.assertTrue(database.record_yookassa_payment(
                payment["payment_ref"],
                provider_payment,
                now=now + 120,
            ))
        renewed_until = database.get_subscription_access(123456)["paid_until"]
        self.assertEqual(
            renewed_until,
            now + 120 + subscriptions.SUBSCRIPTION_PERIOD_SECONDS,
        )
        with patch("config.YOOKASSA_RECURRING_ENABLED", True):
            self.assertTrue(database.record_yookassa_payment(
                payment["payment_ref"],
                provider_payment,
                now=now + 240,
            ))
        self.assertEqual(
            database.get_subscription_access(123456)["paid_until"],
            renewed_until,
        )

    async def test_serves_mini_app_assets(self):
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        html = await response.text()
        self.assertIn("MOVENTA", html)
        self.assertIn("299 ₽", html)
        self.assertNotIn("499 ₽", html)
        self.assertIn('name="city_events"></label>', html)
        self.assertIn("ЮKassa", html)
        self.assertIn("продление вручную", html)
        self.assertNotIn("PremiumBot", html)
        self.assertNotIn("leaflet", html.lower())

        response = await self.client.get("/static/app.js")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        script = await response.text()
        self.assertIn("Telegram.WebApp", script)
        self.assertIn("api-maps.yandex.ru/2.1/", script)
        self.assertIn("/api/subscription/cancel-renewal", script)
        self.assertNotIn("/api/subscription/invoice", script)

        response = await self.client.get("/static/district-centers.json")
        self.assertEqual(response.status, 200)
        map_data = await response.json()
        self.assertEqual(map_data["license"], "ODbL 1.0")
        self.assertEqual(len(map_data["districts"]), 132)

        response = await self.client.get("/static/district-boundaries.json")
        self.assertEqual(response.status, 200)
        boundaries = await response.json()
        self.assertEqual(boundaries["license"], "ODbL 1.0")
        self.assertEqual(set(boundaries["districts"]), set(config.MOSCOW_DISTRICTS))
        self.assertTrue(all(
            geometry["type"] in {"Polygon", "MultiPolygon"}
            for geometry in boundaries["districts"].values()
        ))

    async def test_market_coefficients_expire_after_two_hours_but_remain_in_history(self):
        import database

        district = config.MOSCOW_DISTRICTS[0]
        expired_at = config.moscow_time_str(timedelta(hours=-2, seconds=-1))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO coefficients (work_type, user_id, district, coefficient, timestamp)
                VALUES ('taxi', ?, ?, ?, ?)
                """,
                (987654, district, 4.5, expired_at),
            )
            conn.commit()
        self.assertTrue(database.add_coefficient(123456, "driver", district, 1.7))

        stats = database.get_market_district_stats()[district]
        self.assertEqual(stats["records"], 1)
        self.assertEqual(stats["avg_coefficient"], 1.7)
        self.assertEqual(len(database.get_stats_by_district(district)), 2)

    async def test_yandex_maps_config_requires_map_entitlement(self):
        previous_api_key = config.YANDEX_MAPS_API_KEY
        config.YANDEX_MAPS_API_KEY = "browser-restricted-test-key"
        try:
            headers = {"X-Telegram-Init-Data": self.init_data}
            await self.complete_onboarding(headers)
            response = await self.client.get("/api/map-config", headers=headers)
            self.assertEqual(response.status, 402)

            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    """
                    UPDATE user_subscriptions
                    SET plan_id = 'premium', paid_until = ?
                    WHERE user_id = ?
                    """,
                    (int(time.time()) + 30 * 24 * 60 * 60, 123456),
                )
                conn.commit()
            response = await self.client.get("/api/map-config", headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(
                (await response.json())["yandex_maps_api_key"],
                "browser-restricted-test-key",
            )
        finally:
            config.YANDEX_MAPS_API_KEY = previous_api_key

    async def test_profile_requires_auth_and_saves_document_dates(self):
        response = await self.client.get("/api/profile")
        self.assertEqual(response.status, 401)

        headers = {"X-Telegram-Init-Data": self.init_data}
        response = await self.client.get("/api/profile", headers=headers)
        self.assertEqual(response.status, 200)
        profile = await response.json()
        self.assertEqual(profile["work_type"], "taxi")
        self.assertEqual(profile["base_bonus_level"], "")
        self.assertTrue(profile["reminders_enabled"])
        self.assertFalse(profile["onboarding_complete"])
        with sqlite3.connect(self.db_path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM users WHERE user_id = 123456").fetchone())
        await self.complete_onboarding(headers, name="Анна", work_type="courier")

        import database

        today = database.get_moscow_time().date()
        expiry_week = (today + timedelta(days=7)).isoformat()
        expiry_tomorrow = (today + timedelta(days=1)).isoformat()
        payload = {
            "work_type": "courier",
            "vehicle_type": "bicycle",
            "base_bonus_level": "gold",
            "vehicle_make": "Test",
            "vehicle_model": "Bike",
            "city": "Москва",
            "vehicle_year": None,
            "fuel_type": "",
            "weekly_income_goal": 45000,
            "reminders_enabled": True,
            "medical_book_expiry": expiry_week,
            "license_expiry": expiry_tomorrow,
            "osago_expiry": today.isoformat(),
            "inspection_expiry": "",
            "taxi_permit_expiry": "",
        }
        response = await self.client.put(
            "/api/profile", headers=headers, json=payload
        )
        self.assertEqual(response.status, 200)

        response = await self.client.get("/api/profile", headers=headers)
        saved = await response.json()
        self.assertEqual(saved["work_type"], "courier")
        self.assertEqual(saved["medical_book_expiry"], expiry_week)
        self.assertEqual(saved["weekly_income_goal"], 45000)
        self.assertEqual(saved["base_bonus_level"], "gold")

        due = database.get_due_document_reminders(today)
        self.assertEqual({reminder["days_left"] for reminder in due}, {0, 1, 7})
        self.assertEqual(
            {reminder["document_key"] for reminder in due},
            {"medical_book", "license", "osago"},
        )
        for reminder in due:
            self.assertTrue(database.log_document_reminder(reminder))
        self.assertEqual(database.get_due_document_reminders(today), [])

    async def test_profile_can_store_both_work_directions_independently(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, work_type="taxi")

        profile_response = await self.client.get("/api/profile", headers=headers)
        profile = await profile_response.json()
        self.assertEqual(profile["directions"], ["taxi"])

        missing_direction = await self.client.get(
            "/api/profile?work_type=courier",
            headers=headers,
        )
        self.assertEqual(missing_direction.status, 404)

        added = await self.client.post(
            "/api/profile/directions",
            headers=headers,
            json={"work_type": "courier"},
        )
        self.assertEqual(added.status, 200)
        self.assertEqual((await added.json())["directions"], ["taxi", "courier"])

        courier_profile = {
            "work_type": "courier",
            "vehicle_type": "bicycle",
            "base_bonus_level": "silver",
            "vehicle_make": "Test",
            "vehicle_model": "Bike",
            "city": "Москва",
            "vehicle_year": None,
            "fuel_type": "",
            "weekly_income_goal": 25000,
            "reminders_enabled": True,
            "medical_book_expiry": "",
            "license_expiry": "",
            "osago_expiry": "",
            "inspection_expiry": "",
            "taxi_permit_expiry": "",
        }
        saved = await self.client.put(
            "/api/profile",
            headers=headers,
            json=courier_profile,
        )
        self.assertEqual(saved.status, 200)

        taxi = await (
            await self.client.get(
                "/api/profile?work_type=taxi",
                headers=headers,
            )
        ).json()
        courier = await (
            await self.client.get(
                "/api/profile?work_type=courier",
                headers=headers,
            )
        ).json()
        self.assertEqual(taxi["vehicle_type"], "")
        self.assertEqual(taxi["base_bonus_level"], "")
        self.assertEqual(courier["vehicle_type"], "bicycle")
        self.assertEqual(courier["base_bonus_level"], "silver")
        self.assertEqual(courier["weekly_income_goal"], 25000)

    async def test_notification_preferences_validate_and_disable_document_reminders(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="pro")
        profile = await (
            await self.client.get("/api/profile", headers=headers)
        ).json()
        self.assertTrue(profile["notifications"]["financial_reminders"])
        self.assertFalse(profile["notifications"]["city_events"])
        import database

        profile_data = database.get_driver_profile(123456)
        profile_data["medical_book_expiry"] = (
            database.get_moscow_time().date() + timedelta(days=7)
        ).isoformat()
        database.save_driver_profile(123456, profile_data)
        self.assertEqual(len(database.get_due_document_reminders(
            database.get_moscow_time().date()
        )), 1)

        payload = {
            "demand_changes": True,
            "promising_areas": False,
            "weather_changes": True,
            "city_events": True,
            "traffic_events": True,
            "personal_recommendations": True,
            "financial_reminders": False,
            "frequency": "hourly",
            "quiet_start": "22:00",
            "quiet_end": "07:00",
            "watched_districts": [config.MOSCOW_DISTRICTS[0]],
            "work_start": "08:00",
            "work_end": "20:00",
        }
        response = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json=payload,
        )
        self.assertEqual(response.status, 200)
        saved = await (
            await self.client.get("/api/profile", headers=headers)
        ).json()
        self.assertFalse(saved["notifications"]["financial_reminders"])
        self.assertTrue(saved["notifications"]["city_events"])
        self.assertEqual(saved["notifications"]["frequency"], "hourly")
        self.assertEqual(
            saved["notifications"]["watched_districts"],
            [config.MOSCOW_DISTRICTS[0]],
        )
        self.assertEqual(saved["notifications"]["work_start"], "08:00")
        import database

        recipient = next(
            item for item in database.get_notification_recipients()
            if item["user_id"] == 123456 and item["work_type"] == "taxi"
        )
        self.assertEqual(
            recipient["watched_districts"], [config.MOSCOW_DISTRICTS[0]]
        )

        legacy_payload = {
            key: value for key, value in payload.items()
            if key not in {"watched_districts", "work_start", "work_end"}
        }
        legacy_response = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json=legacy_payload,
        )
        self.assertEqual(legacy_response.status, 200)
        preserved = await (
            await self.client.get("/api/profile", headers=headers)
        ).json()
        self.assertEqual(
            preserved["notifications"]["watched_districts"],
            [config.MOSCOW_DISTRICTS[0]],
        )
        self.assertEqual(
            database.get_due_document_reminders(database.get_moscow_time().date()),
            [],
        )

        invalid = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json={**payload, "quiet_start": "24:00"},
        )
        self.assertEqual(invalid.status, 400)
        invalid_boolean = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json={**payload, "financial_reminders": "no"},
        )
        self.assertEqual(invalid_boolean.status, 400)
        invalid_district = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json={**payload, "watched_districts": ["Unknown"]},
        )
        self.assertEqual(invalid_district.status, 400)
        invalid_hours = await self.client.put(
            "/api/notifications/preferences",
            headers=headers,
            json={**payload, "work_end": ""},
        )
        self.assertEqual(invalid_hours.status, 400)

    async def test_event_notification_deduplication_is_scoped_to_event_key(self):
        import database

        database.log_notification(
            123456,
            "city_events",
            "Событие рядом",
            "2026-01-07 12:00:00",
            "event-key-1",
        )

        self.assertTrue(
            database.notification_was_sent(123456, "city_events", "event-key-1")
        )
        self.assertFalse(
            database.notification_was_sent(123456, "city_events", "event-key-2")
        )

    async def test_notification_preferences_migrate_legacy_sqlite_schema(self):
        import database

        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute("DROP TABLE notification_preferences")
                conn.execute("""
                    CREATE TABLE notification_preferences (
                        user_id INTEGER PRIMARY KEY,
                        demand_changes INTEGER NOT NULL DEFAULT 1,
                        promising_areas INTEGER NOT NULL DEFAULT 1,
                        weather_changes INTEGER NOT NULL DEFAULT 1,
                        city_events INTEGER NOT NULL DEFAULT 1,
                        traffic_events INTEGER NOT NULL DEFAULT 1,
                        personal_recommendations INTEGER NOT NULL DEFAULT 1,
                        financial_reminders INTEGER NOT NULL DEFAULT 1,
                        frequency TEXT NOT NULL DEFAULT 'daily',
                        quiet_start TEXT NOT NULL DEFAULT '',
                        quiet_end TEXT NOT NULL DEFAULT ''
                    )
                """)
                conn.execute(
                    "INSERT INTO notification_preferences (user_id, city_events) "
                    "VALUES (123456, 1)"
                )
                conn.execute("PRAGMA user_version = 0")
        database.init_db()
        preferences = database.get_notification_preferences(123456)
        self.assertFalse(preferences["city_events"])
        self.assertFalse(database.get_notification_preferences(654321)["city_events"])
        self.assertEqual(preferences["watched_districts"], [])
        self.assertEqual(preferences["work_start"], "")
        self.assertEqual(preferences["work_end"], "")

    async def test_weather_endpoint_marks_real_source_status(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        with patch(
            "mini_app.weather.get_weather",
            return_value={
                "text": "☀️ Ясно, +20°C",
                "condition": "☀️ Ясно",
                "temp": "+20°C",
                "source": "wttr.in",
                "ok": True,
            },
        ):
            response = await self.client.get("/api/weather", headers=headers)
        self.assertEqual(response.status, 200)
        weather_data = await response.json()
        self.assertTrue(weather_data["ok"])
        self.assertEqual(weather_data["source"], "wttr.in")

    async def test_legacy_single_direction_profile_is_migrated(self):
        import database

        database.add_user(123456, "driver", "Driver", "")
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute("DROP TABLE driver_profiles")
                conn.execute("""
                    CREATE TABLE driver_profiles (
                        user_id INTEGER PRIMARY KEY,
                        work_type TEXT NOT NULL DEFAULT 'taxi',
                        vehicle_type TEXT NOT NULL DEFAULT '',
                        vehicle_make TEXT NOT NULL DEFAULT '',
                        vehicle_model TEXT NOT NULL DEFAULT '',
                        vehicle_year INTEGER,
                        fuel_type TEXT NOT NULL DEFAULT '',
                        weekly_income_goal REAL NOT NULL DEFAULT 0,
                        reminders_enabled INTEGER NOT NULL DEFAULT 1,
                        medical_book_expiry TEXT,
                        license_expiry TEXT,
                        osago_expiry TEXT,
                        inspection_expiry TEXT,
                        taxi_permit_expiry TEXT,
                        updated_at DATETIME NOT NULL
                    )
                """)
                conn.execute(
                    """
                    INSERT INTO driver_profiles (
                        user_id, work_type, vehicle_type, vehicle_make, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        123456,
                        "courier",
                        "bicycle",
                        "Example",
                        "2024-01-01 12:00:00",
                    ),
                )

        database.init_db()
        self.assertEqual(database.get_driver_directions(123456), ["courier"])
        profile = database.get_driver_profile(123456, "courier")
        self.assertEqual(profile["vehicle_type"], "bicycle")
        self.assertEqual(profile["vehicle_make"], "Example")
        self.assertEqual(profile["base_bonus_level"], "")

    async def test_profile_rejects_invalid_document_dates_and_flags(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        payload = {
            "work_type": "taxi",
            "vehicle_type": "",
            "base_bonus_level": "",
            "vehicle_make": "",
            "vehicle_model": "",
            "city": "",
            "vehicle_year": None,
            "fuel_type": "",
            "weekly_income_goal": 0,
            "reminders_enabled": True,
            "medical_book_expiry": "not-a-date",
            "license_expiry": "",
            "osago_expiry": "",
            "inspection_expiry": "",
            "taxi_permit_expiry": "",
        }
        response = await self.client.put(
            "/api/profile", headers=headers, json=payload
        )
        self.assertEqual(response.status, 400)
        payload["medical_book_expiry"] = ""
        payload["reminders_enabled"] = True
        payload["base_bonus_level"] = "diamond"
        response = await self.client.put(
            "/api/profile", headers=headers, json=payload
        )
        self.assertEqual(response.status, 400)
        payload["reminders_enabled"] = 1
        response = await self.client.put(
            "/api/profile", headers=headers, json=payload
        )
        self.assertEqual(response.status, 400)

    async def test_submission_validates_district_and_saves_for_verified_user(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")
        response = await self.client.post(
            "/api/coefficients",
            headers=headers,
            json={"district": "not a district", "coefficient": 1.8},
        )
        self.assertEqual(response.status, 400)

        response = await self.client.post(
            "/api/coefficients",
            headers=headers,
            json={
                "work_type": "taxi",
                "district": config.MOSCOW_DISTRICTS[0],
                "coefficient": 1.8,
                "weather": "Ясно",
            },
        )
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.json())["saved"])

        import database

        self.assertEqual(database.get_user_stats(123456)["total_records"], 1)

    async def test_courier_coefficient_percentage_is_normalized_for_storage(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(
            headers,
            work_type="courier",
            plan_id="premium",
        )
        response = await self.client.post(
            "/api/coefficients",
            headers=headers,
            json={
                "district": config.MOSCOW_DISTRICTS[0],
                "work_type": "courier",
                "increase_percent": 80,
            },
        )
        self.assertEqual(response.status, 200)

        with closing(sqlite3.connect(self.db_path)) as conn:
            coefficient = conn.execute(
                "SELECT coefficient FROM coefficients WHERE user_id = ?",
                (123456,),
            ).fetchone()[0]
        self.assertAlmostEqual(coefficient, 1.8)

        invalid = await self.client.post(
            "/api/coefficients",
            headers=headers,
            json={
                "district": config.MOSCOW_DISTRICTS[0],
                "work_type": "courier",
                "increase_percent": 401,
            },
        )
        self.assertEqual(invalid.status, 400)

    async def test_shift_submission_and_period_totals(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="pro")
        payload = {
            "work_type": "taxi",
            "district": config.MOSCOW_DISTRICTS[0],
            "gross_income": 10000,
            "tips": 1200,
            "fuel_cost": 1500,
            "commission_cost": 1000,
            "maintenance_cost": 500,
            "other_cost": 100,
            "hours_worked": 8,
            "cash_expenses_known": True,
        }
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json=payload,
        )
        self.assertEqual(response.status, 200)

        import database

        profile = database.get_driver_profile(123456)
        profile["weekly_income_goal"] = 20000
        database.save_driver_profile(123456, profile)

        response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=day",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        dashboard = await response.json()
        summary = dashboard["summary"]
        self.assertEqual(summary["gross_income"], 10000)
        self.assertEqual(summary["total_expenses"], 3100)
        self.assertEqual(summary["net_income"], 8100)
        self.assertEqual(summary["average_per_hour"], 1012.5)
        self.assertEqual(summary["shifts"], 1)
        self.assertEqual(len(summary["chart"]), 7)
        self.assertEqual(
            dashboard["weekly_goal"],
            {"target": 20000, "net_income": 8100},
        )

        response = await self.client.get(
            "/api/dashboard?work_type=courier&period=week",
            headers=headers,
        )
        self.assertEqual((await response.json())["summary"]["shifts"], 0)

    async def test_selected_work_date_controls_periods_not_creation_time(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        work_date = (database.get_moscow_time().date() - timedelta(days=10)).isoformat()
        created = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 1000,
                "hours_worked": 4,
                "work_date": work_date,
            },
        )
        self.assertEqual(created.status, 200)
        with closing(sqlite3.connect(self.db_path)) as conn:
            timestamp, saved_work_date = conn.execute(
                "SELECT timestamp, work_date FROM work_shifts WHERE user_id = ?",
                (123456,),
            ).fetchone()
        self.assertNotEqual(timestamp[:10], work_date)
        self.assertEqual(saved_work_date, work_date)

        now = database.get_moscow_time()
        week_summary = database.get_work_summary(123456, "taxi", now - timedelta(days=7))
        month_summary = database.get_work_summary(123456, "taxi", now - timedelta(days=30))
        self.assertEqual(week_summary["shifts"], 0)
        self.assertEqual(month_summary["shifts"], 1)

    async def test_period_comparison_normalizes_net_income_by_worked_hours(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        now = database.get_moscow_time()
        database.add_work_shift(
            123456, "taxi", None, 1000, 0, 400, 0, 0, 0, 4,
            work_date=(now.date() - timedelta(days=1)).isoformat(), cash_expenses_known=True,
        )
        database.add_work_shift(
            123456, "taxi", None, 800, 0, 400, 0, 0, 0, 2,
            work_date=(now.date() - timedelta(days=8)).isoformat(), cash_expenses_known=True,
        )

        summary = database.get_work_summary(
            123456,
            "taxi",
            now - timedelta(days=7),
        )
        self.assertEqual(summary["average_per_hour"], 150)
        self.assertEqual(summary["previous_period_average_per_hour"], 200)
        self.assertEqual(summary["previous_period_hours_worked"], 2)
        self.assertEqual(summary["hourly_income_change"], -50)

    async def test_period_comparison_requires_hours_in_both_periods(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        now = database.get_moscow_time()
        database.add_work_shift(
            123456, "taxi", None, 1000, 0, 0, 0, 0, 0, 4,
            work_date=(now.date() - timedelta(days=1)).isoformat(), cash_expenses_known=True,
        )
        database.add_work_shift(
            123456, "taxi", None, 800, 0, 0, 0, 0, 0, 0,
            work_date=(now.date() - timedelta(days=8)).isoformat(), cash_expenses_known=True,
        )

        summary = database.get_work_summary(
            123456,
            "taxi",
            now - timedelta(days=7),
        )
        self.assertIsNone(summary["previous_period_average_per_hour"])
        self.assertIsNone(summary["hourly_income_change"])

    async def test_completed_shift_can_be_edited_and_change_is_audited(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        created = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 12000,
                "fuel_cost": 1000,
                "hours_worked": 8,
            },
        )
        self.assertEqual(created.status, 200)
        shift_id = (await created.json())["shift_id"]

        updated = await self.client.patch(
            f"/api/shifts/{shift_id}",
            headers=headers,
            json={
                "gross_income": 13500,
                "reason": "Уточнил сумму по отчёту",
            },
        )
        self.assertEqual(updated.status, 200)
        shift = (await updated.json())["shift"]
        self.assertEqual(shift["gross_income"], 13500)
        self.assertEqual(shift["fuel_cost"], 1000)

        with closing(sqlite3.connect(self.db_path)) as conn:
            audit = conn.execute(
                """
                SELECT old_values, new_values, reason
                FROM work_shift_edit_log
                WHERE shift_id = ?
                """,
                (shift_id,),
            ).fetchone()
        self.assertEqual(json.loads(audit[0]), {"gross_income": 12000.0})
        self.assertEqual(json.loads(audit[1]), {"gross_income": 13500.0})
        self.assertEqual(audit[2], "Уточнил сумму по отчёту")

        missing_reason = await self.client.patch(
            f"/api/shifts/{shift_id}",
            headers=headers,
            json={"tips": 500},
        )
        self.assertEqual(missing_reason.status, 400)

        invalid = await self.client.patch(
            f"/api/shifts/{shift_id}",
            headers=headers,
            json={"gross_income": -1, "reason": "Ошибочное значение"},
        )
        self.assertEqual(invalid.status, 400)

    async def test_api_limits_repeated_writes_per_user_and_route(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        for _ in range(20):
            response = await self.client.put(
                "/api/profile",
                headers=headers,
                json={},
            )
            self.assertEqual(response.status, 400)

        response = await self.client.put(
            "/api/profile",
            headers=headers,
            json={},
        )
        self.assertEqual(response.status, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    async def test_successful_authenticated_api_request_records_activity(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers, plan_id="premium")

        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute(
                "DELETE FROM user_activity_days WHERE user_id = 123456"
            )

        response = await self.client.get("/api/districts", headers=headers)
        self.assertEqual(response.status, 200)
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            activity_count = conn.execute(
                "SELECT COUNT(*) FROM user_activity_days WHERE user_id = 123456"
            ).fetchone()[0]
        self.assertEqual(activity_count, 1)

    async def test_courier_shift_stores_start_time_and_profile_transport(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(
            headers, work_type="courier", plan_id="pro"
        )
        import database

        profile = database.get_driver_profile(123456, "courier")
        profile["vehicle_type"] = "bicycle"
        database.save_driver_profile(123456, profile)
        shift_start = (
            database.get_moscow_time() - timedelta(hours=1)
        ).strftime("%Y-%m-%dT%H:%M")
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "courier",
                "district": config.MOSCOW_DISTRICTS[0],
                "gross_income": 1200,
                "hours_worked": 4,
                "orders_count": 0,
                "orders_count_known": True,
                "cash_expenses_known": True,
                "started_at": shift_start,
            },
        )
        self.assertEqual(response.status, 200)

        inputs = database.get_demand_forecast_inputs(123456, "courier")
        self.assertEqual(inputs["shifts"][0]["vehicle_type"], "bicycle")
        self.assertEqual(inputs["shifts"][0]["orders_count"], 0)
        self.assertEqual(inputs["shifts"][0]["orders_count_known"], 1)
        self.assertEqual(
            inputs["shifts"][0]["started_at"],
            shift_start.replace("T", " ") + ":00",
        )
        dashboard_response = await self.client.get(
            "/api/dashboard?work_type=courier&period=week",
            headers=headers,
        )
        dashboard_data = await dashboard_response.json()
        forecast = dashboard_data["forecast"]
        self.assertEqual(forecast["transport_basis"], "matched")
        self.assertEqual(forecast["transport_type"], "bicycle")
        summary = dashboard_data["summary"]
        insights = summary["courier_insights"]
        self.assertEqual(insights["recorded_net_per_hour"], 300)
        self.assertEqual(insights["orders_per_hour"], 0)
        self.assertIsNone(insights["recorded_net_per_order"])

    async def test_legacy_shift_schema_adds_forecast_fields(self):
        import database

        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute("DROP TABLE work_shifts")
                conn.execute("""
                    CREATE TABLE work_shifts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        work_type TEXT NOT NULL,
                        district TEXT,
                        gross_income REAL NOT NULL DEFAULT 0,
                        tips REAL NOT NULL DEFAULT 0,
                        fuel_cost REAL NOT NULL DEFAULT 0,
                        commission_cost REAL NOT NULL DEFAULT 0,
                        maintenance_cost REAL NOT NULL DEFAULT 0,
                        other_cost REAL NOT NULL DEFAULT 0,
                        hours_worked REAL NOT NULL DEFAULT 0,
                        timestamp DATETIME NOT NULL
                    )
                """)
                conn.execute(
                    """
                    INSERT INTO work_shifts (
                        user_id, work_type, district, gross_income, timestamp
                    )
                    VALUES (?, 'courier', ?, ?, ?)
                    """,
                    (
                        123456,
                        config.MOSCOW_DISTRICTS[0],
                        1000,
                        "2026-01-01 10:00:00",
                    ),
                )

        database.init_db()
        with closing(sqlite3.connect(self.db_path)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(work_shifts)")
            }
            started_at, vehicle_type, orders_count_known, source = conn.execute(
                """
                SELECT started_at, vehicle_type, orders_count_known, source
                FROM work_shifts WHERE user_id = ?
                """,
                (123456,),
            ).fetchone()
            rate_limit_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                ("api_rate_limits",),
            ).fetchone()
        self.assertIn("started_at", columns)
        self.assertIn("vehicle_type", columns)
        self.assertIn("orders_count_known", columns)
        self.assertIsNone(started_at)
        self.assertEqual(vehicle_type, "")
        self.assertEqual(orders_count_known, 0)
        self.assertEqual(source, "manual")
        self.assertIsNotNone(rate_limit_table)

    async def test_shift_rejects_invalid_values(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": -10,
                "hours_worked": 25,
            },
        )
        self.assertEqual(response.status, 400)
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 1000,
                "hours_worked": 4,
                "work_date": (
                    config.get_moscow_time().date() + timedelta(days=1)
                ).isoformat(),
            },
        )
        self.assertEqual(response.status, 400)
        future_start = (
            config.get_moscow_time() + timedelta(days=1)
        ).strftime("%Y-%m-%dT%H:%M")
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 1000,
                "hours_worked": 4,
                "started_at": future_start,
            },
        )
        self.assertEqual(response.status, 400)

    async def test_financial_summary_separates_cash_and_economic_profit(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        response = await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 10000,
                "tips": 0,
                "fuel_cost": 1000,
                "rental_cost": 500,
                "charging_cost": 100,
                "connectivity_cost": 50,
                "depreciation_cost": 200,
                "hours_worked": 10,
                "distance_km": 100,
                "orders_count": 5,
                "cash_expenses_known": True,
            },
        )
        self.assertEqual(response.status, 200)

        dashboard_response = await self.client.get(
            "/api/dashboard?work_type=taxi&period=week",
            headers=headers,
        )
        summary = (await dashboard_response.json())["summary"]
        self.assertEqual(summary["total_expenses"], 1650)
        self.assertEqual(summary["economic_expenses"], 1850)
        self.assertEqual(summary["net_income"], 8350)
        self.assertEqual(summary["economic_profit"], 8150)
        self.assertEqual(summary["expenses_per_km"], 16.5)
        self.assertEqual(summary["average_check"], 2000)
        self.assertEqual(summary["average_order_duration_minutes"], 120)

    async def test_personal_data_export_and_deletion_are_user_scoped(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        await self.client.post(
            "/api/shifts",
            headers=headers,
            json={
                "work_type": "taxi",
                "gross_income": 5000,
                "hours_worked": 5,
            },
        )
        now = int(time.time())
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO yookassa_payments (
                        payment_ref, user_id, kind, idempotence_key,
                        period_start, status, created_at, updated_at
                    ) VALUES (?, ?, 'initial', ?, ?, 'pending', ?, ?)
                    """,
                    ("export-test-payment", 123456, "export-test-key",
                     now, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO notifications (
                        user_id, kind, text, sent_at, payload
                    ) VALUES (?, 'test', 'export test', ?, '')
                    """,
                    (123456, database.get_moscow_time().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )),
                )
        database.add_user(987654, "other", "Other", "")
        database.add_work_shift(
            987654, "taxi", None, 1000, 0, 0, 0, 0, 0, 1
        )

        export_response = await self.client.get(
            "/api/privacy/export",
            headers=headers,
        )
        self.assertEqual(export_response.status, 200)
        exported = await export_response.json()
        self.assertEqual(exported["user"]["user_id"], 123456)
        self.assertEqual(len(exported["shifts"]), 1)
        self.assertEqual(len(exported["yookassa_payments"]), 1)
        self.assertEqual(len(exported["notifications"]), 1)

        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute(
                    "UPDATE user_subscriptions SET paid_until = ? WHERE user_id = ?",
                    (int(time.time()) + 3600, 123456),
                )
        blocked = await self.client.post(
            "/api/privacy/delete",
            headers=headers,
            json={"confirm": True},
        )
        self.assertEqual(blocked.status, 409)
        self.assertTrue(database.is_user_onboarded(123456))

        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            with conn:
                conn.execute(
                    "UPDATE user_subscriptions SET paid_until = 0 WHERE user_id = ?",
                    (123456,),
                )
        deleted = await self.client.post(
            "/api/privacy/delete",
            headers=headers,
            json={"confirm": True},
        )
        self.assertEqual(deleted.status, 200)
        self.assertFalse(database.is_user_onboarded(123456))
        self.assertEqual(database.get_work_summary(
            123456,
            "taxi",
            database.get_moscow_time() - timedelta(days=30),
        )["shifts"], 0)
        self.assertEqual(
            database.get_work_summary(
                987654,
                "taxi",
                database.get_moscow_time() - timedelta(days=30),
            )["shifts"],
            1,
        )
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            for table in ("yookassa_payments", "notifications"):
                remaining = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE user_id = ?",
                    (123456,),
                ).fetchone()[0]
                self.assertEqual(remaining, 0)

    async def test_backdated_shift_uses_started_at_for_period_totals(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        await self.complete_onboarding(headers)
        import database

        now = database.get_moscow_time()
        old_start = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        shift_id = database.add_work_shift(
            123456, "taxi", None, 1000, 0, 0, 0, 0, 0, 5,
            started_at=old_start,
        )
        self.assertGreater(shift_id, 0)

        week_summary = database.get_work_summary(
            123456,
            "taxi",
            now - timedelta(days=7),
        )
        month_summary = database.get_work_summary(
            123456,
            "taxi",
            now - timedelta(days=30),
        )
        self.assertEqual(week_summary["shifts"], 0)
        self.assertEqual(month_summary["shifts"], 1)
        self.assertEqual(month_summary["gross_income"], 1000)

    async def test_onboarding_saves_name_and_work_type_only_once(self):
        headers = {"X-Telegram-Init-Data": self.init_data}
        response = await self.client.get("/api/profile", headers=headers)
        self.assertFalse((await response.json())["onboarding_complete"])

        response = await self.client.post(
            "/api/onboarding",
            headers=headers,
            json={"name": " ", "work_type": "taxi"},
        )
        self.assertEqual(response.status, 400)

        await self.complete_onboarding(headers, name="Аня", work_type="courier")
        response = await self.client.post(
            "/api/onboarding",
            headers=headers,
            json={"name": "Другое имя", "work_type": "taxi"},
        )
        self.assertEqual(response.status, 200)

        response = await self.client.get("/api/profile", headers=headers)
        profile = await response.json()
        self.assertTrue(profile["onboarding_complete"])
        self.assertEqual(profile["preferred_name"], "Аня")
        self.assertEqual(profile["work_type"], "courier")

        response = await self.client.get(
            "/api/dashboard?work_type=courier&period=week",
            headers=headers,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["user"]["first_name"], "Аня")

    async def test_legacy_users_are_prompted_after_onboarding_migration(self):
        import database

        legacy_path = os.path.join(self.temp_dir.name, "legacy.db")
        previous_db_path = config.DB_PATH
        try:
            config.DB_PATH = legacy_path
            with closing(sqlite3.connect(legacy_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        last_name TEXT,
                        joined_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        is_active INTEGER DEFAULT 1
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO users (user_id, first_name) VALUES (?, ?)",
                    (789, "Existing"),
                )
                conn.commit()
            database.init_db()
            self.assertFalse(database.is_user_onboarded(789))
            self.assertTrue(database.complete_onboarding(789, "Existing", "taxi"))
            self.assertTrue(database.is_user_onboarded(789))
        finally:
            config.DB_PATH = previous_db_path


if __name__ == "__main__":
    unittest.main()
