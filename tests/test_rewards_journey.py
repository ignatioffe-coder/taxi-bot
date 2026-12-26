import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import date, timedelta
from urllib.parse import urlencode
from uuid import uuid4
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:synthetic-test-token")

import config
import database
from mini_app import create_app
from rewards_journey import MISSIONS, journal_progress


def auth_headers(user_id):
    values = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id})}
    message = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data": urlencode(values)}


class JourneyTests(unittest.IsolatedAsyncioTestCase):
    endpoint = "/api/rewards/journey"

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        db = patch.object(config, "DB_PATH", os.path.join(self.folder.name, "rewards.db"))
        db.start()
        self.addCleanup(db.stop)
        database.init_db()
        self.client = TestClient(TestServer(create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.day = database.get_moscow_time().date()
        self.headers = auth_headers(130001)
        await self.onboard(self.headers, "taxi")

    async def onboard(self, headers, role):
        async with self.client.get("/api/profile", headers=headers) as response:
            self.assertEqual(response.status, 200, await response.text())
        async with self.client.post("/api/onboarding", headers=headers, json={
            "name": "Synthetic", "work_type": role,
        }) as response:
            self.assertEqual(response.status, 200, await response.text())

    async def snapshot(self, headers=None):
        async with self.client.get(self.endpoint, headers=headers or self.headers) as response:
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def action(self, action, mission, status=200, headers=None):
        async with self.client.post(f"{self.endpoint}/{action}", headers=headers or self.headers,
                                    json={"id": mission}) as response:
            self.assertEqual(response.status, status, await response.text())
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def manual(self, *, day=None, cost=None, headers=None, amount=30000, role="taxi", body=None):
        payload = body or {
            "request_key": str(uuid4()), "completed": True, "work_type": role,
            "entered_work_date": (day or self.day).isoformat(),
            "cash_cost_kopeks": cost, "gross_payment_amount_kopeks": amount,
            "distance_km": 4,
        }
        async with self.client.post("/api/orders/manual", headers=headers or self.headers, json=payload) as response:
            self.assertEqual(response.status, 200, await response.text())
            return payload, (await response.json())["order"]

    @staticmethod
    def missions(snapshot):
        return {row["id"]: row for row in snapshot["missions"]}

    async def test_empty_catalog_auth_and_strict_input(self):
        data = await self.snapshot()
        self.assertEqual(len(data["missions"]), 24)
        self.assertEqual(len(self.missions(data)), 24)
        self.assertEqual({row["state"] for row in data["missions"]}, {"progress"})
        self.assertEqual(data["weekly"], {"days": 0, "net": None})
        self.assertEqual(len(data["frames"]), 4)
        self.assertTrue(all(not row["unlocked"] for row in data["frames"]))
        self.assertIsNone(data["frame_id"])
        self.assertIsNone(data["selected_id"])
        async with self.client.get(self.endpoint) as response:
            self.assertEqual(response.status, 401)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        for body in ('{"id":"first_entry","id":"by_hand"}', '["first_entry"]', '{"id":1}',
                     '{"id":"first_entry","user_id":1}', '{"id":"first_entry","extra":NaN}', '{'):
            async with self.client.post(self.endpoint + "/claim", headers={
                **self.headers, "Content-Type": "application/json",
            }, data=body) as response:
                self.assertEqual(response.status, 400, await response.text())
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        await self.action("claim", "first_entry", 409)
        await self.action("select", "courier_zone", 409)
        self.assertFalse(self.missions(data)["courier_zone"]["selectable"])
        self.assertTrue(self.missions(data)["taxi_district"]["selectable"])
        await self.action("equip", "income", 409)

    async def test_concurrent_claim_cancel_restore_frame_and_delete(self):
        saved = await self.action("select", "first_entry")
        self.assertEqual(saved["selected_id"], "first_entry")
        self.assertIsNone((await self.action("select", "default"))["selected_id"])
        await self.action("select", "first_entry")
        payload, order = await self.manual(cost=0)
        _replayed, replay = await self.manual(body=payload)
        self.assertEqual(replay["id"], order["id"])
        results = await asyncio.gather(*(self.action("claim", "first_entry") for _ in range(3)))
        self.assertTrue(all(data == results[0] for data in results))
        original_time = self.missions(results[0])["first_entry"]["claimed_at"]
        await self.action("claim", "by_hand")
        self.assertEqual((await self.action("equip", "start"))["frame_id"], "start")
        self.assertEqual((await self.snapshot())["weekly"], {"days": 1, "net": 300.0})

        order_url = f"/api/orders/{order['id']}"
        async with self.client.patch(order_url, headers=self.headers, json={
            **payload, "revision": 0, "cash_cost_kopeks": None,
        }) as response:
            self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.snapshot())["weekly"], {"days": 0, "net": None})
        async with self.client.delete(order_url, headers=self.headers, json={"revision": 1, "confirm": True}) as response:
            self.assertEqual(response.status, 200, await response.text())
        held = await self.snapshot()
        self.assertIsNone(held["frame_id"])
        self.assertEqual(self.missions(held)["first_entry"]["state"], "suspended")
        self.assertEqual(self.missions(held)["first_entry"]["claimed_at"], original_time)
        await self.action("claim", "first_entry", 409)
        await self.action("equip", "start", 409)

        await self.manual(cost=30509, amount=30001)
        self.assertEqual((await self.snapshot())["weekly"], {"days": 1, "net": -5.08})
        restored = await self.action("claim", "first_entry")
        self.assertEqual(self.missions(restored)["first_entry"]["claimed_at"], original_time)
        self.assertEqual(restored["frame_id"], "start")
        self.assertIsNone((await self.action("equip", "default"))["frame_id"])

        other_headers = auth_headers(130002)
        await self.onboard(other_headers, "courier")
        self.assertIsNone((await self.snapshot(other_headers))["selected_id"])
        self.assertEqual(self.missions(await self.snapshot(other_headers))["first_entry"]["progress"], 0)
        await self.action("claim", "first_entry", 409, headers=other_headers)
        async with self.client.get("/api/privacy/export", headers=self.headers) as response:
            exported = await response.json()
            self.assertEqual(len(exported["reward_journey_claims"]), 2)
            self.assertIsNone(exported["reward_journey_preferences"][0]["selected_id"])
        async with self.client.post("/api/privacy/delete", headers=self.headers, json={"confirm": True}) as response:
            self.assertEqual(response.status, 200, await response.text())
        await self.onboard(self.headers, "taxi")
        self.assertIsNone((await self.snapshot())["selected_id"])
        self.assertEqual(database.export_user_data(130001)["reward_journey_claims"], [])

    async def test_roles_planner_and_pending_order_reconciliation(self):
        headers = auth_headers(130002)
        await self.onboard(headers, "courier")
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute("UPDATE user_subscriptions SET plan_id = ?, paid_until = ? WHERE user_id = ?",
                         ("premium", int(time.time()) + 86400, 130002))
        pickup = next(iter(config.MOSCOW_DISTRICTS))
        with patch.object(config, "COURIER_PLANNER_ENABLED", True):
            async with self.client.put("/api/courier/shift-planner", headers=headers, json={
                "district": pickup, "vehicle_type": "bicycle", "start_hour": 12, "end_hour": 16,
            }) as response:
                self.assertEqual(response.status, 200, await response.text())
        courier = await self.action("claim", "courier_zone", headers=headers)
        self.assertEqual(self.missions(courier)["courier_zone"]["state"], "claimed")
        await self.action("claim", "taxi_district", 409, headers=headers)

        async with self.client.post("/api/shifts", headers=self.headers, json={
            "work_type": "taxi", "district": pickup, "hours_worked": 2, "gross_income": 500,
            "cash_expenses_known": True, "work_date": self.day.isoformat(), "orders_count": 1,
        }) as response:
            self.assertEqual(response.status, 200, await response.text())
            shift_id = (await response.json())["shift_id"]
        _, order = await self.manual(cost=0)
        data = await self.snapshot()
        self.assertEqual(self.missions(data)["first_entry"]["progress"], 0)
        self.assertEqual(self.missions(data)["taxi_district"]["state"], "ready")
        self.assertEqual(data["weekly"], {"days": 0, "net": None})
        async with self.client.post(f"/api/orders/{order['id']}/reconcile", headers=self.headers, json={
            "mode": "included", "shift_id": shift_id, "revision": 0,
        }) as response:
            self.assertEqual(response.status, 200, await response.text())
        data = await self.snapshot()
        self.assertEqual(self.missions(data)["first_entry"]["state"], "ready")
        self.assertEqual(data["weekly"], {"days": 1, "net": 500.0})
        self.assertEqual(self.missions(await self.snapshot(headers))["taxi_district"]["progress"], 0)

    async def test_role_locked_mission_and_explicit_zero_day(self):
        district = next(iter(config.MOSCOW_DISTRICTS))
        for offset in range(3):
            async with self.client.post("/api/shifts", headers=self.headers, json={
                "work_type": "courier", "district": district, "hours_worked": 1, "gross_income": 0,
                "orders_count": 0, "cash_expenses_known": True,
                "work_date": (self.day - timedelta(days=offset)).isoformat(),
            }) as response:
                self.assertEqual(response.status, 200, await response.text())
        data = await self.snapshot()
        values = self.missions(data)
        self.assertFalse(values["courier_rhythm"]["selectable"])
        self.assertEqual(values["courier_rhythm"]["progress"], 0)
        await self.action("claim", "courier_rhythm", 409)
        self.assertEqual(values["shift_orders"]["state"], "ready")
        self.assertEqual(values["shift_costs"]["state"], "ready")
        self.assertEqual(data["weekly"]["net"], 0)
        self.assertIn(district, data["districts"])

    async def test_amber_and_journey_frame_are_mutually_exclusive(self):
        for index in range(15):
            details = dict.fromkeys(database.ORDER_EDIT_FIELDS)
            details.update(entered_work_date=(self.day - timedelta(days=index)).isoformat(),
                           gross_payment_amount_kopeks=30000 + index, cash_cost_kopeks=0)
            result = database.save_manual_work_order(130001, "taxi", str(uuid4()), details)
            self.assertTrue(result["saved"])
        await self.action("claim", "first_entry")
        await self.action("claim", "by_hand")

        async def amber(action, payload=None):
            async with self.client.post("/api/rewards/" + action, headers=self.headers,
                                        json=payload or {}) as response:
                self.assertEqual(response.status, 200, await response.text())
                return await response.json()

        original = await amber("claim")
        await self.action("equip", "start")
        self.assertTrue((await amber("redeem"))["frame_enabled"])
        self.assertIsNone((await self.snapshot())["frame_id"])
        await self.action("equip", "start")
        replay = await amber("redeem")
        self.assertFalse(replay["frame_enabled"])
        self.assertEqual(replay["claimed_at"], original["claimed_at"])
        self.assertEqual(replay["balance"], 0)
        self.assertEqual((await self.snapshot())["frame_id"], "start")
        self.assertTrue((await amber("frame", {"enabled": True}))["frame_enabled"])
        self.assertIsNone((await self.snapshot())["frame_id"])

    async def test_account_removed_between_authentication_and_write(self):
        original = database.reward_journey_snapshot

        def delete_before_write(user_id, action, item_id):
            database.delete_user_data(user_id)
            return original(user_id, action, item_id)

        with patch.object(database, "reward_journey_snapshot", side_effect=delete_before_write):
            async with self.client.post(self.endpoint + "/select", headers=self.headers,
                                        json={"id": "first_entry"}) as response:
                self.assertEqual(response.status, 403)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(database.export_user_data(130001)["reward_journey_preferences"], [])


class JourneyCalendarTests(unittest.TestCase):
    def test_moscow_days_and_persistent_best_week(self):
        def shift(day, *, cost=0, known=1, work_type="taxi", district="Тверской"):
            return {"day": day, "work_type": work_type, "source": "manual", "district": district,
                    "gross": 100, "expenses": cost, "hours_worked": 1,
                    "vehicle_type": "car", "cash_expenses_known": known, "orders_count": 0,
                    "orders_count_known": 1}

        shifts = [shift(day) for day in ("2026-12-25", "2026-12-26", "2026-12-27")]
        shifts += [shift("2026-12-28", cost=150), shift("2026-12-29", known=0),
                   shift("2027-01-01", work_type="courier")]
        progress, weekly, districts = journal_progress(date(2026, 12, 29), [], shifts, False, False, {"Тверской"})
        self.assertEqual(set(progress), {mission.id for mission in MISSIONS})
        self.assertEqual(districts, ["Тверской"])
        self.assertEqual(progress["net_week"], 3)
        self.assertEqual(progress["net_month"], 4)
        self.assertEqual(progress["week_span"], 2)
        self.assertEqual(progress["month_span"], 1)
        self.assertEqual(progress["taxi_rhythm"], 4)
        self.assertEqual(progress["courier_rhythm"], 0)
        self.assertEqual(weekly, {"days": 1, "net": -50.0})
        new_progress, new_week, _districts = journal_progress(date(2027, 1, 4), [], shifts, False, False, {"Тверской"})
        self.assertEqual(new_progress["net_week"], 3)
        self.assertEqual(new_progress["month_span"], 2)
        self.assertEqual(new_week, {"days": 0, "net": None})


if __name__ == "__main__":
    unittest.main()
