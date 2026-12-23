"""Isolated release regression: personal data deletion and export of newer features."""
import os
import sqlite3
import time
import unittest
import tempfile
from contextlib import closing
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "test-bot-token")
import config
import database
from mini_app import create_app
from test_mini_app import signed_init_data

class LaunchPrivacyRegression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.before = config.DB_PATH
        self.tmp = tempfile.TemporaryDirectory()
        config.DB_PATH = os.path.join(self.tmp.name, "private-synthetic.db")
        database.init_db()
        self.client = TestClient(TestServer(create_app()))
        await self.client.start_server()
        self.uid = 170001
        self.other = 170002
        self.headers = {"X-Telegram-Init-Data": signed_init_data(
            {"id": self.uid, "first_name": "Synthetic"}, config.BOT_TOKEN, int(time.time())
        )}
        self.assertEqual((await self.client.get("/api/profile", headers=self.headers)).status, 200)
        self.assertEqual((await self.client.post("/api/onboarding", headers=self.headers,
            json={"name": "Synthetic", "work_type": "taxi"})).status, 200)
        database.add_user(self.other, "", "Another synthetic", "")
        with sqlite3.connect(config.DB_PATH) as c:
            for user_id in (self.uid,self.other):
                c.execute("INSERT INTO work_goals (user_id,work_type,period_type,metric_type,target_value,created_at,updated_at) VALUES (?,'taxi','week','net_profit',1000,'2026-12-23','2026-12-23')",(user_id,))
                c.execute("INSERT INTO active_work_shifts (user_id,work_type,started_at,created_at,updated_at) VALUES (?,'taxi','2026-12-23','2026-12-23','2026-12-23')",(user_id,))
                c.execute("INSERT OR IGNORE INTO activity_streaks (user_id,current_days,longest_days) VALUES (?,2,2)",(user_id,))
                c.execute("INSERT INTO xp_events (user_id,event_key,action,xp,created_at) VALUES (?,'synthetic-test','first_shift',10,'2026-12-23')",(user_id,))
                c.execute("INSERT OR IGNORE INTO user_achievements (user_id,slug,progress) VALUES (?,'synthetic-test',1)",(user_id,))
                c.execute("INSERT OR IGNORE INTO gamification_task_progress (user_id,task_slug,period_key,progress) VALUES (?,'synthetic-test','2026-12-23',1)",(user_id,))
                c.execute("INSERT OR IGNORE INTO gamification_task_events (user_id,task_slug,event_key,processed_at) VALUES (?,'synthetic-test','evt','2026-12-23')",(user_id,))
                c.execute("INSERT INTO work_shift_edit_log (shift_id,user_id,old_values,new_values,changed_at) VALUES (1,?,'{}','{}','2026-12-23')",(user_id,))
                c.execute("INSERT INTO locations (user_id,latitude,longitude) VALUES (?,55.7,37.6)",(user_id,))
                c.execute("INSERT INTO news_submissions (user_id,title,summary,category_slug,created_at,updated_at) VALUES (?,'synthetic','synthetic','general','2026-12-23','2026-12-23')",(user_id,))
    async def asyncTearDown(self):
        await self.client.close()
        config.DB_PATH = self.before
        self.tmp.cleanup()
    async def test_export_scoped_and_includes_newer_features(self):
        r=await self.client.get("/api/privacy/export",headers=self.headers)
        self.assertEqual(r.status,200)
        data=await r.json()
        for key in ("goals","active_shifts","activity_streaks","xp_events","achievements","task_progress","task_events","shift_edit_history","locations","news_submissions"):
            with self.subTest(key=key):
                self.assertIn(key,data)
                self.assertTrue(data[key])
                self.assertTrue(all(x["user_id"]==self.uid for x in data[key]))
    async def test_delete_erases_newer_features_and_does_not_record_activity(self):
        r=await self.client.post("/api/privacy/delete",headers=self.headers,json={"confirm":True})
        self.assertEqual(r.status,200)
        with sqlite3.connect(config.DB_PATH) as c:
            for t in ("users","user_activity_days","work_goals","active_work_shifts","activity_streaks","xp_events","user_achievements","gamification_task_progress","gamification_task_events","work_shift_edit_log","locations","news_submissions"):
                with self.subTest(table=t):
                    self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id=?",(self.uid,)).fetchone()[0],0)
                    self.assertGreater(c.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id=?",(self.other,)).fetchone()[0],0)
