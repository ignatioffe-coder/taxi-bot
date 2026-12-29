"""Работа с базой данных"""

import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from decimal import Decimal, InvalidOperation
from typing import List, Dict
import config
import courier_bonus
import rewards_journey
from statistics import median
import subscriptions

DOCUMENT_FIELDS = {
    "medical_book_expiry": ("medical_book", "Медицинская книжка"),
    "license_expiry": ("license", "Водительское удостоверение"),
    "osago_expiry": ("osago", "ОСАГО"),
    "inspection_expiry": ("inspection", "Техосмотр"),
    "taxi_permit_expiry": ("taxi_permit", "Разрешение такси"),
}
REMINDER_OFFSETS = (7, 1, 0)
ORDER_REWARD_TARGET = 15
ORDER_REWARD_POINTS = 1000
PROFILE_FRAME_COST = 1000
NOTIFICATION_BOOLEAN_FIELDS = (
    "demand_changes",
    "promising_areas",
    "weather_changes",
    "city_events",
    "traffic_events",
    "personal_recommendations",
    "financial_reminders",
)


def _sync_screenshot_order_shift(
    conn: sqlite3.Connection,
    user_id: int,
    work_type: str,
    work_date: str,
) -> None:
    totals = conn.execute(
        """
        SELECT
            COUNT(*),
            COALESCE(SUM(gross_payment_amount_kopeks), 0),
            COALESCE(SUM(distance_km), 0),
            COALESCE(SUM(duration_minutes), 0),
            MIN(started_at),
            MIN(registered_at)
        FROM work_orders
        WHERE user_id = ? AND work_type = ? AND work_date = ?
          AND verification_status = 'confirmed'
        """,
        (user_id, work_type, work_date),
    ).fetchone()
    order_count, gross_kopeks, distance_km, duration_minutes, started_at, registered_at = totals
    row = conn.execute(
        """
        SELECT id FROM work_shifts
        WHERE user_id = ? AND work_type = ? AND work_date = ?
          AND source = 'screenshot_orders'
        """,
        (user_id, work_type, work_date),
    ).fetchone()
    values = (
        float(gross_kopeks) / 100,
        float(duration_minutes or 0) / 60,
        float(distance_km or 0),
        int(order_count),
        started_at,
        registered_at or get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
    )
    if row:
        conn.execute(
            """
            UPDATE work_shifts
            SET gross_income = ?, hours_worked = ?, distance_km = ?,
                orders_count = ?, orders_count_known = 1, started_at = ?,
                timestamp = ?
            WHERE id = ?
            """,
            (*values, row[0]),
        )
    elif order_count:
        conn.execute(
            """
            INSERT INTO work_shifts (
                user_id, work_type, gross_income, hours_worked, distance_km,
                orders_count, orders_count_known, started_at, work_date,
                source, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 'screenshot_orders', ?)
            """,
            (
                user_id,
                work_type,
                *values[:5],
                work_date,
                values[5],
            ),
        )


def _order_work_date(parsed: Dict, registered_at: str) -> str:
    for value in (
        parsed.get("completed_at"),
        parsed.get("started_at"),
        parsed.get("entered_work_date"),
        registered_at,
    ):
        if isinstance(value, str) and len(value) >= 10:
            try:
                return date.fromisoformat(value[:10]).isoformat()
            except ValueError:
                continue
    return get_moscow_time().date().isoformat()


def _order_duration_minutes(parsed: Dict) -> float | None:
    formats = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")
    values = []
    for field in ("started_at", "completed_at"):
        value = parsed.get(field)
        if not isinstance(value, str):
            return None
        parsed_value = None
        for date_format in formats:
            try:
                parsed_value = datetime.strptime(value, date_format)
                break
            except ValueError:
                continue
        if parsed_value is None:
            return None
        values.append(parsed_value)
    minutes = (values[1] - values[0]).total_seconds() / 60
    return round(minutes, 2) if minutes > 0 else None


REPORT_EXPIRY_MINUTES = {
    "airport_queue": 60,
    "low_demand": 60,
    "low_activity": 60,
    "high_demand": 120,
    "many_orders": 120,
    "long_wait": 120,
    "restaurant_busy": 120,
    "pickup_delay": 45,
    "order_problem": 120,
    "delivery_problem": 120,
    "traffic": 180,
    "accident": 240,
    "road_closure": 360,
    "few_cars": 120,
}
FORECAST_SNAPSHOT_MIN_INTERVAL = timedelta(minutes=15)
TAXI_FORECAST_EVALUATION_DELAY = timedelta(hours=1)
TAXI_FORECAST_EVALUATION_WINDOW = timedelta(hours=1)
COURIER_FORECAST_EVALUATION_WINDOW = timedelta(days=7)
SHIFT_PERIOD_SQL = (
    "COALESCE(NULLIF(work_date, '') || ' 00:00:00', "
    "COALESCE(NULLIF(started_at, ''), timestamp))"
)


def get_moscow_time():
    """Возвращает текущее московское время (UTC+3)"""
    return config.get_moscow_time()


def init_db():
    """Создаёт таблицы, если их нет"""
    conn = sqlite3.connect(config.DB_PATH)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS coefficients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            district TEXT NOT NULL,
            coefficient REAL NOT NULL,
            weather TEXT DEFAULT '',
            day_of_week INTEGER,
            hour INTEGER,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            notes TEXT DEFAULT ''
        )
    """)

    # Never attribute pre-migration observations to a role based on the multiplier.
    if "work_type" not in {row[1] for row in cursor.execute("PRAGMA table_info(coefficients)")}:
        cursor.execute("ALTER TABLE coefficients ADD COLUMN work_type TEXT CHECK(work_type IN ('taxi', 'courier'))")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_coefficients_role_time ON coefficients(work_type, timestamp)")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            preferred_name TEXT NOT NULL DEFAULT '',
            active_work_type TEXT NOT NULL DEFAULT '',
            onboarding_complete INTEGER NOT NULL DEFAULT 1,
            joined_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_seen_at DATETIME,
            is_active INTEGER DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_activity_days (
            user_id INTEGER NOT NULL,
            activity_date TEXT NOT NULL,
            PRIMARY KEY (user_id, activity_date)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_user_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            was_active INTEGER NOT NULL,
            is_active INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_admin_actions_user
        ON user_admin_actions (user_id, created_at)
    """)
    cursor.execute(
        """
        INSERT OR IGNORE INTO app_settings (setting_key, setting_value)
        VALUES ('retention_tracking_started_at', ?)
        """,
        (get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),),
    )
    user_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(users)").fetchall()
    }
    if "preferred_name" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN preferred_name TEXT NOT NULL DEFAULT ''"
        )
    if "onboarding_complete" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN onboarding_complete INTEGER NOT NULL DEFAULT 1"
        )
    if "last_seen_at" not in user_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN last_seen_at DATETIME")
    if "active_work_type" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN active_work_type TEXT NOT NULL DEFAULT ''"
        )
    cursor.execute("""
        UPDATE users
        SET onboarding_complete = 0
        WHERE onboarding_complete = 1 AND trim(preferred_name) = ''
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            latitude REAL,
            longitude REAL,
            district TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            district TEXT,
            gross_income REAL NOT NULL DEFAULT 0,
            tips REAL NOT NULL DEFAULT 0,
            fuel_cost REAL NOT NULL DEFAULT 0,
            commission_cost REAL NOT NULL DEFAULT 0,
            maintenance_cost REAL NOT NULL DEFAULT 0,
            other_cost REAL NOT NULL DEFAULT 0,
            rental_cost REAL NOT NULL DEFAULT 0,
            insurance_cost REAL NOT NULL DEFAULT 0,
            tax_cost REAL NOT NULL DEFAULT 0,
            depreciation_cost REAL NOT NULL DEFAULT 0,
            charging_cost REAL NOT NULL DEFAULT 0,
            connectivity_cost REAL NOT NULL DEFAULT 0,
            hours_worked REAL NOT NULL DEFAULT 0,
            distance_km REAL NOT NULL DEFAULT 0,
            orders_count INTEGER NOT NULL DEFAULT 0,
            orders_count_known INTEGER NOT NULL DEFAULT 0,
            started_at TEXT,
            work_date TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            vehicle_type TEXT NOT NULL DEFAULT '',
            timestamp DATETIME NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS courier_planner_preferences (
            user_id INTEGER PRIMARY KEY, district TEXT NOT NULL, vehicle_type TEXT NOT NULL,
            start_hour INTEGER NOT NULL, end_hour INTEGER NOT NULL,
            CHECK (start_hour >= 0 AND end_hour <= 24 AND start_hour < end_hour)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS taxi_planner_preferences (
            user_id INTEGER PRIMARY KEY, district TEXT NOT NULL, vehicle_type TEXT NOT NULL,
            start_hour INTEGER NOT NULL, end_hour INTEGER NOT NULL,
            CHECK (start_hour >= 0 AND end_hour <= 24 AND start_hour < end_hour)
        )
    """)
    shift_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(work_shifts)").fetchall()
    }
    for column in (
        "rental_cost", "insurance_cost", "tax_cost", "depreciation_cost",
        "charging_cost", "connectivity_cost", "distance_km", "orders_count",
        "orders_count_known",
    ):
        if column not in shift_columns:
            column_type = (
                "INTEGER" if column in {"orders_count", "orders_count_known"}
                else "REAL"
            )
            cursor.execute(
                f"ALTER TABLE work_shifts ADD COLUMN {column} "
                f"{column_type} NOT NULL DEFAULT 0"
            )
    for name, kind in (("active_source_id", "INTEGER"), ("request_key", "TEXT"), ("cash_expenses_known", "INTEGER")):
        if name not in shift_columns:
            cursor.execute(f"ALTER TABLE work_shifts ADD COLUMN {name} {kind}")
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_shifts_active_source
        ON work_shifts (active_source_id) WHERE active_source_id IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_shifts_request
        ON work_shifts (user_id, request_key) WHERE request_key IS NOT NULL
    """)
    if "started_at" not in shift_columns:
        cursor.execute("ALTER TABLE work_shifts ADD COLUMN started_at TEXT")
    if "work_date" not in shift_columns:
        cursor.execute("ALTER TABLE work_shifts ADD COLUMN work_date TEXT")
    if "source" not in shift_columns:
        cursor.execute(
            "ALTER TABLE work_shifts ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'"
        )
    if "vehicle_type" not in shift_columns:
        cursor.execute(
            "ALTER TABLE work_shifts ADD COLUMN vehicle_type TEXT NOT NULL DEFAULT ''"
        )
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_work_shifts_user_time
        ON work_shifts (user_id, timestamp)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_work_shifts_user_start
        ON work_shifts (user_id, work_type, started_at)
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_screenshot_order_shift_day
        ON work_shifts (user_id, work_type, work_date)
        WHERE source = 'screenshot_orders'
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            external_order_number TEXT,
            status TEXT,
            origin_address TEXT,
            destination_address TEXT,
            distance_km REAL,
            weight_kg REAL,
            started_at TEXT,
            completed_at TEXT,
            gross_payment_amount_kopeks INTEGER,
            base_cost_kopeks INTEGER,
            paid_delivery_kopeks INTEGER,
            base_level_bonus_percent REAL,
            base_level_bonus_amount_kopeks INTEGER,
            high_demand_bonus_percent REAL,
            high_demand_bonus_amount_kopeks INTEGER,
            other_bonus_amount_kopeks INTEGER,
            unidentified_bonus_amount_kopeks INTEGER,
            unidentified_bonus_percent REAL,
            total_bonus_amount_kopeks INTEGER,
            user_level_at_order TEXT,
            source TEXT NOT NULL DEFAULT 'telegram_screenshot',
            image_sha256 TEXT,
            recognition_confidence REAL,
            field_confidence TEXT NOT NULL DEFAULT '{}',
            ocr_text TEXT NOT NULL DEFAULT '',
            verification_status TEXT NOT NULL DEFAULT 'pending'
                CHECK (verification_status IN ('pending', 'confirmed', 'cancelled')),
            registered_at TEXT NOT NULL,
            work_date TEXT,
            duration_minutes REAL,
            possible_duplicate INTEGER NOT NULL DEFAULT 0
        )
    """)
    work_order_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(work_orders)").fetchall()
    }
    if "unidentified_bonus_percent" not in work_order_columns:
        cursor.execute(
            "ALTER TABLE work_orders ADD COLUMN unidentified_bonus_percent REAL"
        )
    if "work_date" not in work_order_columns:
        cursor.execute("ALTER TABLE work_orders ADD COLUMN work_date TEXT")
    if "duration_minutes" not in work_order_columns:
        cursor.execute("ALTER TABLE work_orders ADD COLUMN duration_minutes REAL")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_orders_user ON work_orders (user_id, registered_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_orders_number ON work_orders (user_id, external_order_number)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_orders_hash ON work_orders (user_id, image_sha256)"
    )
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_work_orders_user_work_date
        ON work_orders (user_id, work_type, work_date, verification_status)
        """
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_order_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            image_sha256 TEXT NOT NULL,
            parsed_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'confirmed', 'cancelled')),
            telegram_message_id INTEGER,
            possible_duplicate INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)
    for table, columns in {
        "work_orders": {"candidate_id": "INTEGER", "telegram_message_id": "INTEGER",
                        "accounting_mode": "TEXT", "linked_shift_id": "INTEGER",
                        "order_identity": "TEXT", "xp_pending": "INTEGER NOT NULL DEFAULT 0",
                        "cash_cost_kopeks": "INTEGER", "manual_request_key": "TEXT",
                        "revision": "INTEGER NOT NULL DEFAULT 0", "entered_work_date": "TEXT",
                        "courier_demand": "TEXT", "pickup_district": "TEXT", "pickup_district_source": "TEXT"},
        "work_order_candidates": {
            "order_id": "INTEGER", "revision": "INTEGER NOT NULL DEFAULT 0",
            "telegram_album_key": "TEXT",
        },
    }.items():
        existing = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})")}
        for column, kind in columns.items():
            if column not in existing:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_order_candidate_album
        ON work_order_candidates(user_id, telegram_album_key) WHERE telegram_album_key IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_orders_candidate
        ON work_orders (candidate_id) WHERE candidate_id IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_orders_new_image
        ON work_orders (user_id, image_sha256) WHERE candidate_id IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_orders_message
        ON work_orders (user_id, telegram_message_id) WHERE telegram_message_id IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_orders_identity
        ON work_orders (user_id, order_identity) WHERE order_identity IS NOT NULL
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_work_orders_manual_request
        ON work_orders(user_id, manual_request_key) WHERE manual_request_key IS NOT NULL
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_order_history (
            order_id INTEGER NOT NULL, revision INTEGER NOT NULL, user_id INTEGER NOT NULL,
            action TEXT NOT NULL, changed_at TEXT NOT NULL,
            before_data TEXT NOT NULL, after_data TEXT NOT NULL,
            PRIMARY KEY(order_id, revision)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_work_order_history_user ON work_order_history(user_id)
    """)
    cursor.execute(f"""
        CREATE VIEW IF NOT EXISTS financial_orders AS
        SELECT o.*, CASE
            WHEN o.accounting_mode = 'included' THEN 'included'
            WHEN o.accounting_mode = 'additional' THEN 'counted'
            WHEN EXISTS (
                SELECT 1 FROM work_shifts s
                WHERE s.user_id = o.user_id AND s.work_type = o.work_type
                  AND s.source <> 'screenshot_orders'
                  AND substr({SHIFT_PERIOD_SQL}, 1, 10) = o.work_date
            ) THEN 'needs_reconciliation'
            ELSE 'counted' END AS accounting_status
        FROM work_orders o
        WHERE o.verification_status = 'confirmed'
    """)
    shift_columns = [row[1] for row in cursor.execute("PRAGMA table_info(work_shifts)")]
    projection = {
        "gross_income": "SUM(o.gross_payment_amount_kopeks) / 100.0",
        "hours_worked": "0",
        "other_cost": "SUM(COALESCE(o.cash_cost_kopeks, 0)) / 100.0",
        "distance_km": "COALESCE(SUM(o.distance_km), 0)",
        "orders_count": "COUNT(*)",
        "started_at": "MIN(o.started_at)",
        "cash_expenses_known": "MIN(o.cash_cost_kopeks IS NOT NULL)",
    }
    projection_sql = ", ".join(projection.get(col, f"s.{col}") for col in shift_columns)
    cursor.execute("DROP VIEW IF EXISTS financial_shifts")
    cursor.execute(f"""
        CREATE VIEW financial_shifts AS
        SELECT s.* FROM work_shifts s WHERE source <> 'screenshot_orders'
        UNION ALL
        SELECT {projection_sql}
        FROM work_shifts s JOIN financial_orders o
          ON o.user_id = s.user_id AND o.work_type = s.work_type
          AND o.work_date = s.work_date AND o.accounting_status = 'counted'
        WHERE s.source = 'screenshot_orders'
        GROUP BY s.id
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS consent_events (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, document_type TEXT NOT NULL,
            version TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('accepted', 'revoked')),
            utc_timestamp TEXT NOT NULL, source TEXT NOT NULL
        )
    """)
    if "privacy_version" not in {row[1] for row in cursor.execute("PRAGMA table_info(consent_events)")}:
        cursor.execute("ALTER TABLE consent_events ADD COLUMN privacy_version TEXT")
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_consent_user_type ON consent_events(user_id, document_type, id)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS policy_acknowledgements (
            user_id INTEGER NOT NULL, version TEXT NOT NULL,
            utc_timestamp TEXT NOT NULL, source TEXT NOT NULL,
            PRIMARY KEY (user_id, version)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS support_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            category TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'received',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_support_requests_owner ON support_requests(user_id, id)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS support_request_events (
            request_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            status TEXT NOT NULL, utc_timestamp TEXT NOT NULL, staff_id INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS product_events (
            user_id INTEGER NOT NULL, event_type TEXT NOT NULL, event_id TEXT NOT NULL,
            utc_timestamp TEXT NOT NULL, moscow_date TEXT NOT NULL,
            PRIMARY KEY(user_id, event_type, event_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS product_tracking (
            name TEXT PRIMARY KEY, start_date TEXT NOT NULL
        )
    """)
    cursor.execute(
        "INSERT OR IGNORE INTO product_tracking VALUES ('useful', ?)",
        (get_moscow_time().date().isoformat(),),
    )
    cursor.execute(
        "DELETE FROM work_order_candidates WHERE status <> 'confirmed' AND expires_at < ?",
        (config.moscow_time_str(),),
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS news_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            audience TEXT NOT NULL DEFAULT 'all'
                CHECK (audience IN ('all', 'taxi', 'courier')),
            sort_order INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS news_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL DEFAULT 'news'
                CHECK (kind IN ('news', 'update')),
            title TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            category_slug TEXT NOT NULL DEFAULT 'general',
            source_name TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            image_url TEXT NOT NULL DEFAULT '',
            relevant_profiles TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'published', 'archived')),
            published_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS news_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            category_slug TEXT NOT NULL,
            source_url TEXT NOT NULL DEFAULT '',
            image_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected', 'revision')),
            moderator_comment TEXT NOT NULL DEFAULT '',
            post_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS news_admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            old_value TEXT NOT NULL DEFAULT '',
            new_value TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    for slug, title, audience, sort_order in (
        ("general", "Общее", "all", 10),
        ("taxi", "Такси", "taxi", 20),
        ("courier", "Доставка", "courier", 30),
        ("rules", "Правила и документы", "all", 40),
        ("services", "Службы и агрегаторы", "all", 50),
    ):
        cursor.execute(
            """
            INSERT OR IGNORE INTO news_categories
                (slug, title, audience, sort_order, active)
            VALUES (?, ?, ?, ?, 1)
            """,
            (slug, title, audience, sort_order),
        )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS active_work_shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            district TEXT,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'paused')),
            started_at TEXT NOT NULL,
            paused_at TEXT,
            paused_seconds INTEGER NOT NULL DEFAULT 0,
            vehicle_type TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_active_work_shifts_user
        ON active_work_shifts (user_id, work_type, status)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS xp_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            event_key TEXT NOT NULL,
            work_type TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            xp INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (user_id, event_key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS xp_settings (
            action TEXT PRIMARY KEY,
            xp INTEGER NOT NULL,
            daily_limit INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS xp_level_settings (
            level INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            min_xp INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS achievements (
            slug TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            work_type TEXT NOT NULL DEFAULT 'all',
            target_count INTEGER NOT NULL DEFAULT 1,
            xp_reward INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        )
    """)
    achievement_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(achievements)")
    }
    if "target_count" not in achievement_columns:
        cursor.execute(
            "ALTER TABLE achievements ADD COLUMN target_count INTEGER NOT NULL DEFAULT 1"
        )
        cursor.execute(
            """
            UPDATE achievements SET target_count = CASE slug
                WHEN 'financier' THEN 5
                WHEN 'goal_seeker' THEN 3
                WHEN 'explorer' THEN 5
                WHEN 'shift_master' THEN 10
                ELSE 1
            END
            """
        )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_achievements (
            user_id INTEGER NOT NULL,
            slug TEXT NOT NULL,
            progress INTEGER NOT NULL DEFAULT 0,
            unlocked_at TEXT,
            PRIMARY KEY (user_id, slug)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gamification_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            work_type TEXT NOT NULL DEFAULT 'all',
            period TEXT NOT NULL DEFAULT 'daily'
                CHECK (period IN ('daily', 'weekly')),
            action TEXT NOT NULL,
            target_count INTEGER NOT NULL DEFAULT 1,
            xp_reward INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gamification_task_progress (
            user_id INTEGER NOT NULL,
            task_slug TEXT NOT NULL,
            period_key TEXT NOT NULL,
            progress INTEGER NOT NULL DEFAULT 0,
            completed_at TEXT,
            PRIMARY KEY (user_id, task_slug, period_key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gamification_task_events (
            user_id INTEGER NOT NULL,
            task_slug TEXT NOT NULL,
            event_key TEXT NOT NULL,
            processed_at TEXT NOT NULL,
            PRIMARY KEY (user_id, task_slug, event_key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_streaks (
            user_id INTEGER PRIMARY KEY,
            current_days INTEGER NOT NULL DEFAULT 0,
            longest_days INTEGER NOT NULL DEFAULT 0,
            last_activity_date TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS order_rewards (
            user_id INTEGER PRIMARY KEY,
            claimed_at TEXT NOT NULL,
            redeemed_at TEXT,
            frame_enabled INTEGER NOT NULL DEFAULT 0 CHECK (frame_enabled IN (0, 1))
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reward_journey_claims (
            user_id INTEGER NOT NULL,
            mission_id TEXT NOT NULL,
            claimed_at TEXT NOT NULL,
            PRIMARY KEY (user_id, mission_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reward_journey_preferences (
            user_id INTEGER PRIMARY KEY,
            selected_id TEXT,
            frame_id TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gamification_admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            old_value TEXT NOT NULL,
            new_value TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    cursor.executemany(
        """
        INSERT OR IGNORE INTO xp_settings
            (action, xp, daily_limit, active)
        VALUES (?, ?, ?, 1)
        """,
        (
            ("profile_complete", 100, 1),
            ("transport_added", 50, 1),
            ("first_shift", 50, 1),
            ("expense_added", 10, 3),
            ("shift_report", 20, 3),
            ("goal_set", 20, 1),
            ("forecast_view", 10, 1),
            ("training_complete", 30, 3),
            ("confirmed_map_mark", 15, 5),
            ("first_goal", 50, 1),
        ),
    )
    cursor.executemany(
        """
        INSERT OR IGNORE INTO xp_level_settings (level, title, min_xp)
        VALUES (?, ?, ?)
        """,
        (
            (1, "Новичок", 0),
            (2, "Активный", 200),
            (3, "Профессионал", 600),
            (4, "Эксперт", 1200),
            (5, "Легенда MOVENTA", 2500),
        ),
    )
    cursor.executemany(
        """
        INSERT OR IGNORE INTO achievements
            (slug, title, description, work_type, target_count, xp_reward, hidden, active)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            ("first_start", "Первый старт", "Заполнить рабочий профиль", "all", 1, 50, 0),
            ("financier", "Финансист", "Заполнить расходы в пяти сменах", "all", 5, 100, 0),
            ("goal_seeker", "Целеустремлённый", "Выполнить три рабочие цели", "all", 3, 150, 0),
            ("explorer", "Разведчик", "Добавить пять подтверждённых отметок", "all", 5, 100, 0),
            ("shift_master", "Мастер эффективности", "Завершить десять смен со статистикой", "all", 10, 200, 0),
        ),
    )
    cursor.executemany(
        """
        INSERT OR IGNORE INTO gamification_tasks
            (slug, title, description, work_type, period, action,
             target_count, xp_reward, active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            ("daily-expenses", "Заполнить расходы смены", "Добавить расходы к фактической смене", "all", "daily", "expense_added", 1, 10),
            ("daily-analysis", "Проверить прогноз", "Оценить полезность прогнозной зоны", "all", "daily", "forecast_view", 1, 10),
            ("weekly-shifts", "Заполнить журнал смен", "Завершить три смены со статистикой", "all", "weekly", "shift_report", 3, 60),
            ("taxi-goal", "Поставить цель на прибыль", "Добавить цель TAXI", "taxi", "weekly", "goal_set", 1, 20),
            ("courier-stats", "Заполнить статистику доставок", "Завершить смену с числом доставок", "courier", "daily", "courier_shift_report", 1, 20),
        ),
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            period_type TEXT NOT NULL CHECK (period_type IN ('day', 'week', 'month')),
            metric_type TEXT NOT NULL CHECK (
                metric_type IN ('net_profit', 'gross_income', 'orders', 'shifts')
            ),
            target_value INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (user_id, work_type, period_type, metric_type)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_shift_edit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            old_values TEXT NOT NULL,
            new_values TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS api_rate_limits (
            user_id INTEGER NOT NULL,
            route TEXT NOT NULL,
            window_started_at INTEGER NOT NULL,
            hits INTEGER NOT NULL,
            PRIMARY KEY (user_id, route)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS driver_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            category TEXT NOT NULL,
            district TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'hidden')),
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_driver_reports_active
        ON driver_reports (work_type, status, expires_at, district)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_driver_reports_user_time
        ON driver_reports (user_id, created_at)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS forecast_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL CHECK (work_type IN ('taxi', 'courier')),
            generated_at TEXT NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'evaluated'))
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_forecast_runs_status
        ON forecast_runs (status, work_type, generated_at)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS forecast_evaluations (
            run_id INTEGER NOT NULL,
            district TEXT NOT NULL,
            predicted_score INTEGER NOT NULL,
            confidence INTEGER NOT NULL,
            metric_type TEXT NOT NULL,
            predicted_metric REAL NOT NULL,
            observed_metric REAL,
            absolute_error REAL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'evaluated', 'insufficient_data')),
            evaluated_at TEXT,
            PRIMARY KEY (run_id, district)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_forecast_evaluations_status_time
        ON forecast_evaluations (status, evaluated_at, run_id)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS driver_profiles (
            user_id INTEGER NOT NULL,
            work_type TEXT NOT NULL DEFAULT 'taxi',
            vehicle_type TEXT NOT NULL DEFAULT '',
            vehicle_make TEXT NOT NULL DEFAULT '',
            vehicle_model TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            base_bonus_level TEXT NOT NULL DEFAULT '',
            vehicle_year INTEGER,
            fuel_type TEXT NOT NULL DEFAULT '',
            weekly_income_goal REAL NOT NULL DEFAULT 0,
            reminders_enabled INTEGER NOT NULL DEFAULT 1,
            medical_book_expiry TEXT,
            license_expiry TEXT,
            osago_expiry TEXT,
            inspection_expiry TEXT,
            taxi_permit_expiry TEXT,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (user_id, work_type)
        )
    """)
    profile_schema = cursor.execute(
        "PRAGMA table_info(driver_profiles)"
    ).fetchall()
    profile_primary_key = [
        row[1] for row in sorted(profile_schema, key=lambda item: item[5])
        if row[5]
    ]
    if profile_primary_key != ["user_id", "work_type"]:
        cursor.execute("ALTER TABLE driver_profiles RENAME TO driver_profiles_legacy")
        cursor.execute("""
            CREATE TABLE driver_profiles (
                user_id INTEGER NOT NULL,
                work_type TEXT NOT NULL DEFAULT 'taxi',
                vehicle_type TEXT NOT NULL DEFAULT '',
                vehicle_make TEXT NOT NULL DEFAULT '',
                vehicle_model TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT '',
                base_bonus_level TEXT NOT NULL DEFAULT '',
                vehicle_year INTEGER,
                fuel_type TEXT NOT NULL DEFAULT '',
                weekly_income_goal REAL NOT NULL DEFAULT 0,
                reminders_enabled INTEGER NOT NULL DEFAULT 1,
                medical_book_expiry TEXT,
                license_expiry TEXT,
                osago_expiry TEXT,
                inspection_expiry TEXT,
                taxi_permit_expiry TEXT,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (user_id, work_type)
            )
        """)
        cursor.execute("""
            INSERT INTO driver_profiles (
                user_id, work_type, vehicle_type, vehicle_make, vehicle_model,
                city, vehicle_year, fuel_type, weekly_income_goal, reminders_enabled,
                medical_book_expiry, license_expiry, osago_expiry,
                inspection_expiry, taxi_permit_expiry, updated_at
            )
            SELECT user_id, work_type, vehicle_type, vehicle_make, vehicle_model,
                   '', vehicle_year, fuel_type, weekly_income_goal, reminders_enabled,
                   medical_book_expiry, license_expiry, osago_expiry,
                   inspection_expiry, taxi_permit_expiry, updated_at
            FROM driver_profiles_legacy
        """)
        cursor.execute("DROP TABLE driver_profiles_legacy")
    profile_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(driver_profiles)").fetchall()
    }
    if "city" not in profile_columns:
        cursor.execute(
            "ALTER TABLE driver_profiles ADD COLUMN city TEXT NOT NULL DEFAULT ''"
        )
    if "base_bonus_level" not in profile_columns:
        cursor.execute(
            "ALTER TABLE driver_profiles ADD COLUMN "
            "base_bonus_level TEXT NOT NULL DEFAULT ''"
        )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS document_reminder_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            document_key TEXT NOT NULL,
            expiry_date TEXT NOT NULL,
            days_before INTEGER NOT NULL,
            sent_at DATETIME NOT NULL,
            UNIQUE (user_id, document_key, expiry_date, days_before)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_subscriptions (
            user_id INTEGER PRIMARY KEY,
            trial_started_at INTEGER NOT NULL,
            trial_expires_at INTEGER NOT NULL,
            paid_until INTEGER NOT NULL DEFAULT 0,
            plan_id TEXT NOT NULL DEFAULT 'free',
            invoice_payload TEXT NOT NULL DEFAULT '',
            terms_accepted_at INTEGER,
            latest_charge_id TEXT NOT NULL DEFAULT '',
            yookassa_payment_method_id TEXT NOT NULL DEFAULT '',
            auto_renew INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        )
    """)
    subscription_columns = {
        row[1] for row in cursor.execute(
            "PRAGMA table_info(user_subscriptions)"
        ).fetchall()
    }
    if "yookassa_payment_method_id" not in subscription_columns:
        cursor.execute(
            "ALTER TABLE user_subscriptions ADD COLUMN "
            "yookassa_payment_method_id TEXT NOT NULL DEFAULT ''"
        )
    if "auto_renew" not in subscription_columns:
        cursor.execute(
            "ALTER TABLE user_subscriptions ADD COLUMN "
            "auto_renew INTEGER NOT NULL DEFAULT 0"
        )
    if "plan_id" not in subscription_columns:
        cursor.execute(
            "ALTER TABLE user_subscriptions ADD COLUMN "
            "plan_id TEXT NOT NULL DEFAULT 'free'"
        )
        cursor.execute(
            "UPDATE user_subscriptions SET plan_id = 'legacy' WHERE paid_until > 0"
        )
    cursor.execute(
        "UPDATE user_subscriptions SET trial_started_at = 0, trial_expires_at = 0 "
        "WHERE paid_until = 0 AND (trial_started_at <> 0 OR trial_expires_at <> 0)"
    )
    cursor.execute(
        "UPDATE user_subscriptions SET plan_id = 'legacy' "
        "WHERE paid_until > 0 AND plan_id = 'free'"
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS telegram_star_payments (
            telegram_payment_charge_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            invoice_payload TEXT NOT NULL,
            currency TEXT NOT NULL,
            total_amount INTEGER NOT NULL,
            subscription_expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS yookassa_payments (
            payment_ref TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('initial', 'renewal')),
            idempotence_key TEXT NOT NULL UNIQUE,
            provider_payment_id TEXT UNIQUE,
            payment_method_id TEXT NOT NULL DEFAULT '',
            period_start INTEGER NOT NULL,
            plan_id TEXT NOT NULL DEFAULT 'legacy',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'waiting_for_capture', 'succeeded', 'canceled')),
            confirmation_url TEXT NOT NULL DEFAULT '',
            promo_code TEXT NOT NULL DEFAULT '',
            promo_ambassador_user_id INTEGER,
            promo_discount_percent INTEGER,
            amount_kopeks INTEGER CHECK (amount_kopeks > 0),
            list_price_kopeks INTEGER CHECK (list_price_kopeks > 0),
            applied_at INTEGER,
            had_paid_period INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    payment_columns = {
        row[1] for row in cursor.execute(
            "PRAGMA table_info(yookassa_payments)"
        ).fetchall()
    }
    if "had_paid_period" not in payment_columns:
        # NULL = no snapshot for previously applied payments.
        cursor.execute("ALTER TABLE yookassa_payments ADD COLUMN had_paid_period INTEGER")
    if "applied_at" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments ADD COLUMN applied_at INTEGER"
        )
    if "plan_id" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments ADD COLUMN "
            "plan_id TEXT NOT NULL DEFAULT 'legacy'"
        )
    if "promo_code" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments "
            "ADD COLUMN promo_code TEXT NOT NULL DEFAULT ''"
        )
    if "promo_ambassador_user_id" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments "
            "ADD COLUMN promo_ambassador_user_id INTEGER"
        )
    if "promo_discount_percent" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments "
            "ADD COLUMN promo_discount_percent INTEGER"
        )
    if "amount_kopeks" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments ADD COLUMN amount_kopeks INTEGER CHECK (amount_kopeks > 0)"
        )
    if "list_price_kopeks" not in payment_columns:
        cursor.execute(
            "ALTER TABLE yookassa_payments ADD COLUMN list_price_kopeks INTEGER CHECK (list_price_kopeks > 0)"
        )
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_yookassa_payments_user_status
        ON yookassa_payments (user_id, status, created_at)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ambassadors (
            user_id INTEGER PRIMARY KEY,
            active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_promo_codes (
            code TEXT PRIMARY KEY,
            ambassador_user_id INTEGER NOT NULL,
            discount_percent INTEGER NOT NULL DEFAULT 15
                CHECK (discount_percent BETWEEN 0 AND 100),
            active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    cursor.execute(
        """
        UPDATE yookassa_payments
        SET promo_ambassador_user_id = (
                SELECT ambassador_user_id FROM partner_promo_codes
                WHERE code = yookassa_payments.promo_code
            ),
            promo_discount_percent = (
                SELECT discount_percent FROM partner_promo_codes
                WHERE code = yookassa_payments.promo_code
            )
        WHERE promo_code <> '' AND promo_ambassador_user_id IS NULL
          AND EXISTS (
              SELECT 1 FROM partner_promo_codes
              WHERE code = yookassa_payments.promo_code
          )
        """
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_reward_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ambassador_user_id INTEGER,
            city TEXT NOT NULL DEFAULT '',
            tariff TEXT NOT NULL DEFAULT 'subscription_30',
            discount_percent INTEGER NOT NULL DEFAULT 15
                CHECK (discount_percent BETWEEN 0 AND 100),
            reward_kopeks INTEGER NOT NULL DEFAULT 0,
            first_payment_only INTEGER NOT NULL DEFAULT 1,
            renewal_reward INTEGER NOT NULL DEFAULT 0,
            valid_from INTEGER,
            valid_until INTEGER,
            active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_attributions (
            payment_ref TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            ambassador_user_id INTEGER NOT NULL,
            promo_code TEXT NOT NULL,
            city TEXT NOT NULL DEFAULT '',
            tariff TEXT NOT NULL DEFAULT 'subscription_30',
            discount_amount_kopeks INTEGER NOT NULL DEFAULT 0,
            discount_verified INTEGER CHECK (discount_verified IN (0, 1)),
            reward_kopeks INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'waiting_confirmation', 'available',
                    'payout_requested', 'processing', 'paid',
                    'rejected', 'canceled', 'corrected'
                )),
            rules_snapshot TEXT NOT NULL DEFAULT '{}',
            provider_payment_id TEXT NOT NULL DEFAULT '',
            correction_of TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE (provider_payment_id)
        )
    """)
    attribution_columns = {row[1] for row in cursor.execute("PRAGMA table_info(partner_attributions)")}
    if "discount_verified" not in attribution_columns:
        cursor.execute(
            "ALTER TABLE partner_attributions ADD COLUMN discount_verified INTEGER CHECK (discount_verified IN (0, 1))"
        )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_payouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ambassador_user_id INTEGER NOT NULL,
            amount_kopeks INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'processing'
                CHECK (status IN ('processing', 'paid', 'rejected')),
            paid_at INTEGER,
            internal_comment TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_payout_items (
            payout_id INTEGER NOT NULL,
            payment_ref TEXT NOT NULL,
            amount_kopeks INTEGER NOT NULL,
            PRIMARY KEY (payout_id, payment_ref)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS partner_admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL DEFAULT '',
            old_value TEXT NOT NULL DEFAULT '',
            new_value TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS payment_support_pending (
            user_id INTEGER PRIMARY KEY,
            requested_at INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notification_preferences (
            user_id INTEGER PRIMARY KEY,
            demand_changes INTEGER NOT NULL DEFAULT 1,
            promising_areas INTEGER NOT NULL DEFAULT 1,
            weather_changes INTEGER NOT NULL DEFAULT 1,
            city_events INTEGER NOT NULL DEFAULT 0,
            traffic_events INTEGER NOT NULL DEFAULT 1,
            personal_recommendations INTEGER NOT NULL DEFAULT 1,
            financial_reminders INTEGER NOT NULL DEFAULT 1,
            frequency TEXT NOT NULL DEFAULT 'daily'
                CHECK (frequency IN ('immediate', 'hourly', 'daily')),
            quiet_start TEXT NOT NULL DEFAULT '',
            quiet_end TEXT NOT NULL DEFAULT '',
            watched_districts TEXT NOT NULL DEFAULT '[]',
            work_start TEXT NOT NULL DEFAULT '',
            work_end TEXT NOT NULL DEFAULT ''
        )
    """)
    preference_columns = {
        row[1] for row in cursor.execute(
            "PRAGMA table_info(notification_preferences)"
        ).fetchall()
    }
    for column in ("watched_districts", "work_start", "work_end"):
        if column not in preference_columns:
            column_type = (
                "TEXT NOT NULL DEFAULT '[]'"
                if column == "watched_districts"
                else "TEXT NOT NULL DEFAULT ''"
            )
            cursor.execute(
                f"ALTER TABLE notification_preferences ADD COLUMN {column} {column_type}"
            )
    if cursor.execute("PRAGMA user_version").fetchone()[0] < 1:
        # City-event alerts were unavailable in the UI, so default rows were not opt-ins.
        cursor.execute(
            "UPDATE notification_preferences SET city_events = 0"
        )
        cursor.execute("PRAGMA user_version = 1")
    if cursor.execute("PRAGMA user_version").fetchone()[0] < 2:
        cursor.execute(
            """
            UPDATE work_orders
            SET work_date = COALESCE(
                NULLIF(substr(completed_at, 1, 10), ''),
                NULLIF(substr(started_at, 1, 10), ''),
                substr(registered_at, 1, 10)
            )
            WHERE work_date IS NULL OR work_date = ''
            """
        )
        cursor.execute(
            """
            UPDATE work_orders
            SET duration_minutes = ROUND(
                (julianday(completed_at) - julianday(started_at)) * 1440,
                2
            )
            WHERE duration_minutes IS NULL
              AND started_at IS NOT NULL AND completed_at IS NOT NULL
              AND julianday(completed_at) > julianday(started_at)
            """
        )
        for user_id, work_type, work_date in cursor.execute(
            """
            SELECT DISTINCT user_id, work_type, work_date
            FROM work_orders
            WHERE verification_status = 'confirmed'
              AND work_date IS NOT NULL AND work_date != ''
            """
        ).fetchall():
            _sync_screenshot_order_shift(conn, user_id, work_type, work_date)
        cursor.execute("PRAGMA user_version = 2")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            sent_at DATETIME NOT NULL,
            payload TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_notifications_user_kind_time
        ON notifications (user_id, kind, sent_at)
    """)

    conn.commit()
    conn.close()


def check_api_rate_limit(
    user_id: int,
    route: str,
    is_write: bool,
    now: int | None = None,
) -> int | None:
    """Apply a per-user, per-route fixed-window limit; return retry seconds."""
    current_time = int(time.time()) if now is None else now
    limit = 20 if is_write else 120
    window_seconds = 60
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO api_rate_limits (
                    user_id, route, window_started_at, hits
                )
                VALUES (?, ?, ?, 1)
                ON CONFLICT(user_id, route) DO UPDATE SET
                    hits = CASE
                        WHEN api_rate_limits.window_started_at <= ? THEN 1
                        ELSE api_rate_limits.hits + 1
                    END,
                    window_started_at = CASE
                        WHEN api_rate_limits.window_started_at <= ? THEN ?
                        ELSE api_rate_limits.window_started_at
                    END
                """,
                (
                    user_id,
                    route,
                    current_time,
                    current_time - window_seconds,
                    current_time - window_seconds,
                    current_time,
                ),
            )
            row = conn.execute(
                """
                SELECT hits, window_started_at
                FROM api_rate_limits
                WHERE user_id = ? AND route = ?
                """,
                (user_id, route),
            ).fetchone()
            if current_time % 300 < 5:
                conn.execute(
                    "DELETE FROM api_rate_limits WHERE window_started_at < ?",
                    (current_time - window_seconds * 2,),
                )
    if row[0] <= limit:
        return None
    return max(1, window_seconds - (current_time - row[1]))


def get_partner_promo_preview(
    promo_code: str,
    user_id: int,
) -> Dict:
    code = promo_code.strip().upper()
    if not code:
        return {"valid": False, "reason": "promo_code is required"}
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        promo = conn.execute(
            """
            SELECT p.code, p.ambassador_user_id, p.discount_percent,
                   p.active AS promo_active,
                   a.active AS ambassador_active
            FROM partner_promo_codes AS p
            JOIN ambassadors AS a ON a.user_id = p.ambassador_user_id
            WHERE p.code = ?
            """,
            (code,),
        ).fetchone()
    if not promo or not promo["promo_active"] or not promo["ambassador_active"]:
        return {"valid": False, "reason": "Promo code is inactive or not found"}
    if int(promo["ambassador_user_id"]) == int(user_id):
        return {"valid": False, "reason": "A partner cannot use their own promo code"}
    return {
        "valid": True,
        "code": code,
        "discount_percent": int(promo["discount_percent"]),
    }


def assign_ambassador(
    user_id: int,
    admin_user_id: int,
    active: bool = True,
    reason: str = "",
) -> Dict:
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("user_id must be a positive integer")
    if type(admin_user_id) is not int or admin_user_id <= 0:
        raise ValueError("Invalid administrator")
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValueError("reason must contain at most 500 characters")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM ambassadors WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if old and bool(old["active"]) == active:
            conn.commit()
            return dict(old)
        with conn:
            conn.execute(
                """
                INSERT INTO ambassadors (user_id, active, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (user_id, int(active), now, now),
            )
            conn.execute(
                """
                INSERT INTO partner_admin_actions (
                    admin_user_id, action, entity_type, entity_id,
                    old_value, new_value, reason, created_at
                ) VALUES (?, ?, 'ambassador', ?, ?, ?, ?, ?)
                """,
                (
                    admin_user_id,
                    "activate" if active else "deactivate",
                    str(user_id),
                    json.dumps(dict(old) if old else {}, ensure_ascii=False),
                    json.dumps({"active": active}, ensure_ascii=False),
                    reason.strip(),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM ambassadors WHERE user_id = ?",
                (user_id,),
            ).fetchone()
    return dict(row)


def create_partner_promo_code(
    ambassador_user_id: int,
    code: str,
    discount_percent: int,
    admin_user_id: int,
) -> Dict:
    if type(ambassador_user_id) is not int or ambassador_user_id <= 0:
        raise ValueError("Invalid ambassador")
    if not isinstance(code, str):
        raise ValueError("Promo code must be a string")
    code = code.strip().upper()
    if not 3 <= len(code) <= 40:
        raise ValueError("Promo code must contain 3 to 40 characters")
    if type(discount_percent) is not int or not 0 <= discount_percent <= 100:
        raise ValueError("Discount percent must be from 0 to 100")
    if type(admin_user_id) is not int or admin_user_id <= 0:
        raise ValueError("Invalid administrator")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        ambassador = conn.execute(
            "SELECT active FROM ambassadors WHERE user_id = ?",
            (ambassador_user_id,),
        ).fetchone()
        if not ambassador or not ambassador["active"]:
            conn.rollback()
            raise ValueError("Promo code requires an active ambassador")
        conn.execute(
            """
            INSERT INTO partner_promo_codes (
                code, ambassador_user_id, discount_percent,
                active, created_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?)
            """,
            (code, ambassador_user_id, discount_percent, now, now),
        )
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, 'create', 'promo_code', ?, '', ?, '', ?)
            """,
            (
                admin_user_id,
                code,
                json.dumps({
                    "ambassador_user_id": ambassador_user_id,
                    "discount_percent": discount_percent,
                }, ensure_ascii=False),
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM partner_promo_codes WHERE code = ?",
            (code,),
        ).fetchone()
        conn.commit()
    return dict(row)


def update_partner_promo_code(
    code: str,
    discount_percent: int,
    active: bool,
    admin_user_id: int,
    reason: str,
) -> Dict:
    if not isinstance(code, str):
        raise ValueError("Promo code must be a string")
    code = code.strip().upper()
    if not 3 <= len(code) <= 40:
        raise ValueError("Promo code must contain 3 to 40 characters")
    if type(discount_percent) is not int or not 0 <= discount_percent <= 100:
        raise ValueError("Discount percent must be from 0 to 100")
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    if type(admin_user_id) is not int or admin_user_id <= 0:
        raise ValueError("Invalid administrator")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("A reason of up to 500 characters is required")

    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            """
            SELECT promo.*, ambassador.active AS ambassador_active
            FROM partner_promo_codes AS promo
            JOIN ambassadors AS ambassador
              ON ambassador.user_id = promo.ambassador_user_id
            WHERE promo.code = ?
            """,
            (code,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise ValueError("Partner promo code not found")
        if active and not old["ambassador_active"]:
            conn.rollback()
            raise ValueError("Activate the ambassador before enabling this promo code")

        changed = (
            int(old["discount_percent"]) != discount_percent
            or bool(old["active"]) != active
        )
        if not changed:
            conn.commit()
            result = dict(old)
            result["changed"] = False
            return result

        conn.execute(
            """
            UPDATE partner_promo_codes
            SET discount_percent = ?, active = ?, updated_at = ?
            WHERE code = ?
            """,
            (discount_percent, int(active), now, code),
        )
        new = conn.execute(
            "SELECT * FROM partner_promo_codes WHERE code = ?",
            (code,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, 'update', 'promo_code', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                code,
                json.dumps(dict(old), ensure_ascii=False),
                json.dumps(dict(new), ensure_ascii=False),
                reason.strip(),
                now,
            ),
        )
        conn.commit()
    result = dict(new)
    result["changed"] = True
    return result


def save_partner_reward_rule(
    rule_id: int | None,
    ambassador_user_id: int | None,
    city: str,
    tariff: str,
    discount_percent: int,
    reward_kopeks: int,
    first_payment_only: bool,
    renewal_reward: bool,
    valid_from: int | None,
    valid_until: int | None,
    active: bool,
    admin_user_id: int,
    reason: str = "",
) -> Dict:
    if rule_id is not None and (type(rule_id) is not int or rule_id <= 0):
        raise ValueError("rule_id must be a positive integer")
    if ambassador_user_id is not None and (
        type(ambassador_user_id) is not int or ambassador_user_id <= 0
    ):
        raise ValueError("ambassador_user_id must be a positive integer")
    if not isinstance(city, str) or len(city.strip()) > 100:
        raise ValueError("city must contain at most 100 characters")
    if tariff != "subscription_30":
        raise ValueError("Unsupported partner tariff")
    if type(discount_percent) is not int or not 0 <= discount_percent <= 100:
        raise ValueError("discount_percent must be from 0 to 100")
    if type(reward_kopeks) is not int or not 0 <= reward_kopeks <= 2**63 - 1:
        raise ValueError("reward_kopeks must be a non-negative integer")
    if type(first_payment_only) is not bool or type(renewal_reward) is not bool:
        raise ValueError("Payment rule flags must be booleans")
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    for label, value in (("valid_from", valid_from), ("valid_until", valid_until)):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{label} must be a non-negative timestamp")
    if valid_from is not None and valid_until is not None and valid_from > valid_until:
        raise ValueError("valid_from must not be after valid_until")
    if not isinstance(reason, str) or len(reason) > 1000:
        raise ValueError("reason must contain at most 1000 characters")

    now = int(time.time())
    values = {
        "ambassador_user_id": ambassador_user_id,
        "city": city.strip(),
        "tariff": tariff,
        "discount_percent": discount_percent,
        "reward_kopeks": reward_kopeks,
        "first_payment_only": int(first_payment_only),
        "renewal_reward": int(renewal_reward),
        "valid_from": valid_from,
        "valid_until": valid_until,
        "active": int(active),
    }
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = None
        if rule_id is not None:
            old = conn.execute(
                "SELECT * FROM partner_reward_rules WHERE id = ?",
                (rule_id,),
            ).fetchone()
            if not old:
                conn.rollback()
                raise ValueError("Partner reward rule not found")
        if old:
            conn.execute(
                """
                UPDATE partner_reward_rules SET
                    ambassador_user_id = ?, city = ?, tariff = ?,
                    discount_percent = ?, reward_kopeks = ?,
                    first_payment_only = ?, renewal_reward = ?,
                    valid_from = ?, valid_until = ?, active = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    values["ambassador_user_id"],
                    values["city"],
                    values["tariff"],
                    values["discount_percent"],
                    values["reward_kopeks"],
                    values["first_payment_only"],
                    values["renewal_reward"],
                    values["valid_from"],
                    values["valid_until"],
                    values["active"],
                    now,
                    rule_id,
                ),
            )
            action = "update"
        else:
            cursor = conn.execute(
                """
                INSERT INTO partner_reward_rules (
                    ambassador_user_id, city, tariff, discount_percent,
                    reward_kopeks, first_payment_only, renewal_reward,
                    valid_from, valid_until, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    values["ambassador_user_id"],
                    values["city"],
                    values["tariff"],
                    values["discount_percent"],
                    values["reward_kopeks"],
                    values["first_payment_only"],
                    values["renewal_reward"],
                    values["valid_from"],
                    values["valid_until"],
                    values["active"],
                    now,
                    now,
                ),
            )
            rule_id = cursor.lastrowid
            action = "create"
        row = conn.execute(
            "SELECT * FROM partner_reward_rules WHERE id = ?",
            (rule_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, ?, 'reward_rule', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                action,
                str(rule_id),
                json.dumps(dict(old) if old else {}, ensure_ascii=False),
                json.dumps(dict(row), ensure_ascii=False),
                reason.strip(),
                now,
            ),
        )
        conn.commit()
    return dict(row)


def _find_partner_reward_rule(
    conn: sqlite3.Connection,
    ambassador_user_id: int,
    city: str,
    tariff: str,
    payment_kind: str,
    at_time: int,
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM partner_reward_rules
        WHERE (ambassador_user_id = ? OR ambassador_user_id IS NULL)
          AND tariff = ?
          AND active = 1
          AND (city = '' OR LOWER(TRIM(city)) = LOWER(TRIM(?)))
          AND (valid_from IS NULL OR valid_from <= ?)
          AND (valid_until IS NULL OR valid_until >= ?)
          AND (
                (? = 'renewal' AND renewal_reward = 1)
                OR (? <> 'renewal' AND first_payment_only = 1)
          )
        ORDER BY
            CASE WHEN ambassador_user_id = ? THEN 1 ELSE 0 END DESC,
            CASE WHEN LOWER(TRIM(city)) = LOWER(TRIM(?)) THEN 1 ELSE 0 END DESC,
            id DESC
        LIMIT 1
        """,
        (
            ambassador_user_id,
            tariff,
            city,
            at_time,
            at_time,
            payment_kind,
            payment_kind,
            ambassador_user_id,
            city,
        ),
    ).fetchone()


def record_partner_accrual(
    payment_ref: str,
    provider_payment_id: str,
    payment_amount_kopeks: int,
    kind: str,
    now: int | None = None,
) -> bool:
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        payment = conn.execute(
            "SELECT * FROM yookassa_payments WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        if not payment or not payment["promo_code"]:
            conn.commit()
            return False
        existing = conn.execute(
            "SELECT payment_ref FROM partner_attributions WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        if existing:
            conn.commit()
            return True
        if (
            payment["promo_ambassador_user_id"] is not None
            and payment["promo_discount_percent"] is not None
        ):
            promo = {
                "ambassador_user_id": payment["promo_ambassador_user_id"],
                "discount_percent": payment["promo_discount_percent"],
            }
        else:
            promo = conn.execute(
                """
                SELECT p.*, a.active AS ambassador_active
                FROM partner_promo_codes AS p
                JOIN ambassadors AS a ON a.user_id = p.ambassador_user_id
                WHERE p.code = ? AND p.active = 1
                """,
                (payment["promo_code"],),
            ).fetchone()
            if not promo or not promo["ambassador_active"]:
                conn.commit()
                return False
        if int(promo["ambassador_user_id"]) == int(payment["user_id"]):
            conn.commit()
            return False
        if kind != "renewal":
            prior_paid = conn.execute(
                """
                SELECT 1 FROM yookassa_payments
                WHERE user_id = ? AND status = 'succeeded' AND payment_ref <> ?
                UNION ALL
                SELECT 1 FROM telegram_star_payments WHERE user_id = ?
                LIMIT 1
                """,
                (payment["user_id"], payment_ref, payment["user_id"]),
            ).fetchone()
            if payment["had_paid_period"] or prior_paid:
                conn.commit()
                return False
        city = ""
        profile = conn.execute(
            """
            SELECT city FROM driver_profiles
            WHERE user_id = ? AND work_type IN ('taxi', 'courier')
              AND TRIM(city) <> ''
            ORDER BY updated_at DESC LIMIT 1
            """,
            (payment["user_id"],),
        ).fetchone()
        if profile:
            city = profile["city"] or ""
        rule = _find_partner_reward_rule(
            conn,
            int(promo["ambassador_user_id"]),
            city,
            "subscription_30",
            kind,
            current_time,
        )
        if rule:
            reward_kopeks = int(rule["reward_kopeks"])
            rules_snapshot = json.dumps(dict(rule), ensure_ascii=False)
        else:
            reward_kopeks = 0
            rules_snapshot = json.dumps({
                "missing_rule": True,
                "city": city,
                "tariff": "subscription_30",
                "payment_kind": kind,
            }, ensure_ascii=False)
        list_price = payment["list_price_kopeks"]
        billed = payment["amount_kopeks"]
        discount_verified = (
            type(list_price) is int and type(billed) is int
            and 0 < billed <= list_price and billed == payment_amount_kopeks
        )
        # The existing column is NOT NULL. The API reports unknown as null using this flag.
        discount_amount_kopeks = list_price - billed if discount_verified else 0
        status = (
            "available" if city and rule else "waiting_confirmation"
        )
        conn.execute(
            """
            INSERT INTO partner_attributions (
                payment_ref, user_id, ambassador_user_id, promo_code,
                city, tariff, discount_amount_kopeks, discount_verified, reward_kopeks,
                status, rules_snapshot, provider_payment_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'subscription_30', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payment_ref,
                payment["user_id"],
                promo["ambassador_user_id"],
                payment["promo_code"],
                city,
                discount_amount_kopeks,
                int(discount_verified),
                reward_kopeks,
                status,
                rules_snapshot,
                provider_payment_id,
                current_time,
                current_time,
            ),
        )
        conn.commit()
    return True


def request_partner_payout(ambassador_user_id: int) -> Dict:
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        ambassador = conn.execute(
            "SELECT active FROM ambassadors WHERE user_id = ?",
            (ambassador_user_id,),
        ).fetchone()
        if not ambassador or not ambassador["active"]:
            conn.rollback()
            raise ValueError("Ambassador role is not active")
        existing = conn.execute(
            """
            SELECT * FROM partner_payouts
            WHERE ambassador_user_id = ? AND status = 'processing'
            ORDER BY id DESC LIMIT 1
            """,
            (ambassador_user_id,),
        ).fetchone()
        if existing:
            conn.commit()
            return dict(existing)
        attributions = conn.execute(
            """
            SELECT payment_ref, reward_kopeks FROM partner_attributions
            WHERE ambassador_user_id = ? AND status = 'available'
              AND reward_kopeks > 0
            ORDER BY created_at, payment_ref
            """,
            (ambassador_user_id,),
        ).fetchall()
        if not attributions:
            conn.rollback()
            raise ValueError("No available partner balance")
        amount_kopeks = sum(int(row["reward_kopeks"]) for row in attributions)
        cursor = conn.execute(
            """
            INSERT INTO partner_payouts (
                ambassador_user_id, amount_kopeks, status, created_at, updated_at
            ) VALUES (?, ?, 'processing', ?, ?)
            """,
            (ambassador_user_id, amount_kopeks, now, now),
        )
        payout_id = cursor.lastrowid
        conn.executemany(
            """
            INSERT INTO partner_payout_items (payout_id, payment_ref, amount_kopeks)
            VALUES (?, ?, ?)
            """,
            [
                (payout_id, row["payment_ref"], int(row["reward_kopeks"]))
                for row in attributions
            ],
        )
        updated = conn.execute(
            """
            UPDATE partner_attributions SET status = 'payout_requested', updated_at = ?
            WHERE ambassador_user_id = ? AND status = 'available'
              AND payment_ref IN (
                  SELECT payment_ref FROM partner_payout_items WHERE payout_id = ?
              )
            """,
            (now, ambassador_user_id, payout_id),
        )
        if updated.rowcount != len(attributions):
            conn.rollback()
            raise RuntimeError("Could not reserve all partner payout items")
        payout = conn.execute(
            "SELECT * FROM partner_payouts WHERE id = ?",
            (payout_id,),
        ).fetchone()
        conn.commit()
    return dict(payout)


def _reported_partner_attribution(row) -> dict:
    result = dict(row)
    # NULL denotes a historical entry; preserve its recorded value.
    if result["discount_verified"] == 0:
        result["discount_amount_kopeks"] = None
    return result


class PartnerAccrualConflict(ValueError):
    pass


def correct_partner_accrual(
    payment_ref: str,
    reward_kopeks: int,
    admin_user_id: int,
    reason: str,
) -> Dict:
    if not isinstance(payment_ref, str) or not 1 <= len(payment_ref) <= 200:
        raise ValueError("Invalid payment reference")
    if type(reward_kopeks) is not int or not 0 <= reward_kopeks <= 2**31 - 1:
        raise ValueError("Reward must be a non-negative integer")
    if type(admin_user_id) is not int or admin_user_id <= 0:
        raise ValueError("Invalid administrator")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("A correction reason is required")

    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM partner_attributions WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise PartnerAccrualConflict("Partner attribution not found")
        if old["status"] != "available":
            conn.rollback()
            raise PartnerAccrualConflict(
                "Only available, unreserved accruals can be corrected"
            )
        if int(old["reward_kopeks"]) == reward_kopeks:
            conn.commit()
            result = _reported_partner_attribution(old)
            result["changed"] = False
            return result

        conn.execute(
            """
            UPDATE partner_attributions
            SET reward_kopeks = ?, updated_at = ?
            WHERE payment_ref = ? AND status = 'available'
            """,
            (reward_kopeks, now, payment_ref),
        )
        new = conn.execute(
            "SELECT * FROM partner_attributions WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, 'correct_accrual', 'attribution', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                payment_ref,
                json.dumps(dict(old), ensure_ascii=False),
                json.dumps(dict(new), ensure_ascii=False),
                reason.strip(),
                now,
            ),
        )
        conn.commit()
    result = _reported_partner_attribution(new)
    result["changed"] = True
    return result


def reprocess_partner_accrual(
    payment_ref: str,
    admin_user_id: int,
) -> Dict:
    if not isinstance(payment_ref, str) or not 1 <= len(payment_ref) <= 200:
        raise ValueError("Invalid payment reference")
    if type(admin_user_id) is not int or admin_user_id <= 0:
        raise ValueError("Invalid administrator")

    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM partner_attributions WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise PartnerAccrualConflict("Partner attribution not found")
        if old["status"] not in {"pending", "waiting_confirmation"}:
            conn.rollback()
            raise PartnerAccrualConflict(
                "Only partner accruals awaiting review can be reprocessed"
            )

        try:
            snapshot = json.loads(old["rules_snapshot"] or "{}")
        except json.JSONDecodeError as exc:
            conn.rollback()
            raise ValueError("Invalid stored reward rule snapshot") from exc
        if not isinstance(snapshot, dict):
            conn.rollback()
            raise ValueError("Invalid stored reward rule snapshot")
        payment = conn.execute(
            "SELECT kind FROM yookassa_payments WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        payment_kind = payment["kind"] if payment else snapshot.get("payment_kind")
        if not isinstance(payment_kind, str) or payment_kind not in {
            "initial", "renewal",
        }:
            conn.rollback()
            raise ValueError("Could not determine payment kind")
        rule = _find_partner_reward_rule(
            conn,
            int(old["ambassador_user_id"]),
            old["city"],
            old["tariff"],
            payment_kind,
            int(old["created_at"]),
        )
        if not rule:
            conn.commit()
            result = _reported_partner_attribution(old)
            result["applied"] = False
            result["message"] = "No applicable reward rule"
            return result

        new_snapshot = dict(rule)
        new_snapshot["payment_kind"] = payment_kind
        conn.execute(
            """
            UPDATE partner_attributions
            SET reward_kopeks = ?, status = 'available',
                rules_snapshot = ?, updated_at = ?
            WHERE payment_ref = ?
            """,
            (
                int(rule["reward_kopeks"]),
                json.dumps(new_snapshot, ensure_ascii=False),
                now,
                payment_ref,
            ),
        )
        new = conn.execute(
            "SELECT * FROM partner_attributions WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, 'apply_rule', 'attribution', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                payment_ref,
                json.dumps(dict(old), ensure_ascii=False),
                json.dumps(dict(new), ensure_ascii=False),
                f"Applied configured reward rule {rule['id']}",
                now,
            ),
        )
        conn.commit()
    result = _reported_partner_attribution(new)
    result["applied"] = True
    return result


def resolve_partner_payout(
    payout_id: int,
    status: str,
    admin_user_id: int,
    internal_comment: str = "",
) -> Dict:
    if type(payout_id) is not int or payout_id <= 0:
        raise ValueError("payout_id must be a positive integer")
    if status not in {"paid", "rejected"}:
        raise ValueError("Payout status must be paid or rejected")
    if not isinstance(internal_comment, str) or len(internal_comment) > 1000:
        raise ValueError("internal_comment must contain at most 1000 characters")

    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        payout = conn.execute(
            "SELECT * FROM partner_payouts WHERE id = ?",
            (payout_id,),
        ).fetchone()
        if not payout:
            conn.rollback()
            raise ValueError("Partner payout not found")
        if payout["status"] != "processing":
            if payout["status"] == status:
                conn.commit()
                return dict(payout)
            conn.rollback()
            raise ValueError("Partner payout has already been resolved")
        items = conn.execute(
            """
            SELECT payment_ref FROM partner_payout_items WHERE payout_id = ?
            """,
            (payout_id,),
        ).fetchall()
        if not items:
            conn.rollback()
            raise ValueError("Partner payout has no items")
        attribution_status = "paid" if status == "paid" else "available"
        updated = conn.execute(
            """
            UPDATE partner_attributions
            SET status = ?, updated_at = ?
            WHERE status = 'payout_requested'
              AND payment_ref IN (
                  SELECT payment_ref FROM partner_payout_items WHERE payout_id = ?
              )
            """,
            (attribution_status, now, payout_id),
        )
        if updated.rowcount != len(items):
            conn.rollback()
            raise ValueError("Partner payout items are no longer reserved")
        conn.execute(
            """
            UPDATE partner_payouts
            SET status = ?, paid_at = ?, internal_comment = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                status,
                now if status == "paid" else None,
                internal_comment.strip(),
                now,
                payout_id,
            ),
        )
        updated_payout = conn.execute(
            "SELECT * FROM partner_payouts WHERE id = ?",
            (payout_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO partner_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, ?, 'payout', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                status,
                str(payout_id),
                json.dumps(dict(payout), ensure_ascii=False),
                json.dumps(dict(updated_payout), ensure_ascii=False),
                internal_comment.strip(),
                now,
            ),
        )
        conn.commit()
    return dict(updated_payout)


def get_partner_dashboard(ambassador_user_id: int) -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        ambassador = conn.execute(
            "SELECT * FROM ambassadors WHERE user_id = ?",
            (ambassador_user_id,),
        ).fetchone()
        codes = conn.execute(
            """
            SELECT * FROM partner_promo_codes
            WHERE ambassador_user_id = ? AND active = 1
            """,
            (ambassador_user_id,),
        ).fetchall()
        rows = conn.execute(
            """
            SELECT * FROM partner_attributions
            WHERE ambassador_user_id = ?
            ORDER BY created_at DESC
            """,
            (ambassador_user_id,),
        ).fetchall()
        payouts = conn.execute(
            """
            SELECT id, amount_kopeks, status, paid_at, created_at, updated_at
            FROM partner_payouts
            WHERE ambassador_user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 10
            """,
            (ambassador_user_id,),
        ).fetchall()
    available = sum(
        int(row["reward_kopeks"])
        for row in rows
        if row["status"] == "available"
    )
    pending = sum(
        int(row["reward_kopeks"])
        for row in rows
        if row["status"] in {"pending", "waiting_confirmation"}
    )
    processing = sum(
        int(row["reward_kopeks"])
        for row in rows
        if row["status"] in {"payout_requested", "processing"}
    )
    paid = sum(
        int(row["reward_kopeks"])
        for row in rows
        if row["status"] == "paid"
    )
    return {
        "active": bool(ambassador and ambassador["active"]),
        "promo_codes": [dict(row) for row in codes],
        "available_balance_kopeks": available,
        "pending_balance_kopeks": pending,
        "processing_balance_kopeks": processing,
        "paid_balance_kopeks": paid,
        "payout_requests": [dict(row) for row in payouts],
        "attributions": [
            {
                "payment_ref": row["payment_ref"],
                "city": row["city"],
                "status": row["status"],
                "discount_amount_kopeks": _reported_partner_attribution(row)["discount_amount_kopeks"],
                "discount_verified": row["discount_verified"],
                "reward_kopeks": row["reward_kopeks"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


def get_partner_admin_overview() -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        ambassadors = conn.execute(
            """
            SELECT ambassador.user_id, ambassador.active,
                   ambassador.created_at, ambassador.updated_at,
                   COALESCE(
                       NULLIF(user.preferred_name, ''),
                       NULLIF(user.first_name, ''),
                       NULLIF(user.username, ''),
                       ''
                   ) AS display_name
            FROM ambassadors AS ambassador
            LEFT JOIN users AS user ON user.user_id = ambassador.user_id
            ORDER BY ambassador.active DESC, ambassador.user_id
            """
        ).fetchall()
        promo_codes = conn.execute(
            """
            SELECT promo.*, ambassador.active AS ambassador_active,
                   COALESCE(
                       NULLIF(user.preferred_name, ''),
                       NULLIF(user.first_name, ''),
                       NULLIF(user.username, ''),
                       ''
                   ) AS ambassador_name
            FROM partner_promo_codes AS promo
            JOIN ambassadors AS ambassador
              ON ambassador.user_id = promo.ambassador_user_id
            LEFT JOIN users AS user ON user.user_id = promo.ambassador_user_id
            ORDER BY promo.active DESC, promo.code
            """
        ).fetchall()
        rules = conn.execute(
            """
            SELECT * FROM partner_reward_rules
            ORDER BY active DESC, city COLLATE NOCASE, ambassador_user_id, id
            """
        ).fetchall()
        manual_review = conn.execute(
            """
            SELECT payment_ref, user_id, ambassador_user_id, promo_code,
                   city, tariff, discount_amount_kopeks, discount_verified, reward_kopeks,
                   status, rules_snapshot, provider_payment_id, created_at,
                   updated_at
            FROM partner_attributions
            WHERE status IN ('pending', 'waiting_confirmation')
            ORDER BY created_at ASC
            """
        ).fetchall()
        correctable_accruals = conn.execute(
            """
            SELECT payment_ref, user_id, ambassador_user_id, promo_code,
                   city, reward_kopeks, status, created_at, updated_at
            FROM partner_attributions
            WHERE status = 'available' AND reward_kopeks > 0
            ORDER BY created_at ASC
            """
        ).fetchall()
        payouts = conn.execute(
            """
            SELECT id, ambassador_user_id, amount_kopeks, status, paid_at,
                   internal_comment, created_at, updated_at
            FROM partner_payouts
            ORDER BY created_at DESC, id DESC
            LIMIT 100
            """
        ).fetchall()
    return {
        "ambassadors": [dict(row) for row in ambassadors],
        "promo_codes": [dict(row) for row in promo_codes],
        "reward_rules": [dict(row) for row in rules],
        "manual_review": [_reported_partner_attribution(row) for row in manual_review],
        "correctable_accruals": [
            dict(row) for row in correctable_accruals
        ],
        "payouts": [dict(row) for row in payouts],
    }


def get_partner_weekly_register(week_start: str | None = None) -> Dict:
    if week_start is None:
        start_date = get_moscow_time().date()
        start_date -= timedelta(days=start_date.weekday())
    else:
        if not isinstance(week_start, str):
            raise ValueError("week_start must be an ISO date")
        try:
            start_date = date.fromisoformat(week_start)
        except ValueError as exc:
            raise ValueError("week_start must be an ISO date") from exc
        if start_date.isoformat() != week_start:
            raise ValueError("week_start must be an ISO date")
        if start_date.weekday() != 0:
            raise ValueError("week_start must be a Monday")

    end_date = start_date + timedelta(days=7)
    start_at = int(
        datetime.combine(start_date, datetime.min.time())
        .replace(tzinfo=config.MOSCOW_TZ)
        .timestamp()
    )
    end_at = int(
        datetime.combine(end_date, datetime.min.time())
        .replace(tzinfo=config.MOSCOW_TZ)
        .timestamp()
    )
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        payout_rows = conn.execute(
            """
            SELECT payout.id, payout.ambassador_user_id, payout.amount_kopeks,
                   payout.paid_at, COUNT(item.payment_ref) AS item_count
            FROM partner_payouts AS payout
            LEFT JOIN partner_payout_items AS item ON item.payout_id = payout.id
            WHERE payout.status = 'paid'
              AND payout.paid_at >= ? AND payout.paid_at < ?
            GROUP BY payout.id
            ORDER BY payout.paid_at, payout.id
            """,
            (start_at, end_at),
        ).fetchall()
        item_rows = conn.execute(
            """
            SELECT item.payout_id, item.payment_ref, item.amount_kopeks
            FROM partner_payout_items AS item
            JOIN partner_payouts AS payout ON payout.id = item.payout_id
            WHERE payout.status = 'paid'
              AND payout.paid_at >= ? AND payout.paid_at < ?
            ORDER BY item.payout_id, item.payment_ref
            """,
            (start_at, end_at),
        ).fetchall()

    items_by_payout: Dict[int, list[Dict]] = {}
    for item in item_rows:
        items_by_payout.setdefault(int(item["payout_id"]), []).append({
            "payment_ref": item["payment_ref"],
            "amount_kopeks": int(item["amount_kopeks"]),
        })

    payouts = []
    partner_totals: Dict[int, Dict] = {}
    for row in payout_rows:
        payout = dict(row)
        payout["amount_kopeks"] = int(payout["amount_kopeks"])
        payout["item_count"] = int(payout["item_count"])
        payout["items"] = items_by_payout.get(int(payout["id"]), [])
        payouts.append(payout)
        partner_id = int(payout["ambassador_user_id"])
        partner = partner_totals.setdefault(partner_id, {
            "ambassador_user_id": partner_id,
            "amount_kopeks": 0,
            "payout_count": 0,
        })
        partner["amount_kopeks"] += payout["amount_kopeks"]
        partner["payout_count"] += 1

    return {
        "week_start": start_date.isoformat(),
        "week_end": (end_date - timedelta(days=1)).isoformat(),
        "timezone": "Europe/Moscow",
        "total_kopeks": sum(payout["amount_kopeks"] for payout in payouts),
        "payout_count": len(payouts),
        "partner_count": len(partner_totals),
        "partners": sorted(
            partner_totals.values(),
            key=lambda partner: partner["ambassador_user_id"],
        ),
        "payouts": payouts,
    }


def award_gamification_xp(
    user_id: int,
    action: str,
    event_key: str,
    work_type: str = "",
    now: datetime | None = None,
) -> Dict:
    current = now or get_moscow_time()
    now_text = current.strftime("%Y-%m-%d %H:%M:%S")
    today = current.strftime("%Y-%m-%d")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        if event_key.startswith("work_order:") and not conn.execute(
            "SELECT 1 FROM work_orders WHERE user_id = ? AND id = ? AND verification_status = 'confirmed'",
            (user_id, event_key.partition(":")[2]),
        ).fetchone():
            return {"awarded": 0}
        setting = conn.execute(
            "SELECT * FROM xp_settings WHERE action = ? AND active = 1",
            (action,),
        ).fetchone()
        if not setting:
            conn.rollback()
            return {"awarded": 0, "reason": "Action is not configured"}
        existing = conn.execute(
            "SELECT 1 FROM xp_events WHERE user_id = ? AND event_key = ?",
            (user_id, event_key),
        ).fetchone()
        if existing:
            conn.rollback()
            summary = get_gamification_summary(user_id)
            summary["awarded"] = 0
            summary["reason"] = "Event already processed"
            return summary
        if int(setting["daily_limit"]) > 0:
            count = conn.execute(
                """
                SELECT COUNT(*) FROM xp_events
                WHERE user_id = ? AND action = ? AND substr(created_at, 1, 10) = ?
                """,
                (user_id, action, today),
            ).fetchone()[0]
            if count >= int(setting["daily_limit"]):
                conn.rollback()
                summary = get_gamification_summary(user_id)
                summary["awarded"] = 0
                summary["reason"] = "Daily limit reached"
                return summary
        amount = int(setting["xp"])
        conn.execute(
            """
            INSERT INTO xp_events
                (user_id, event_key, work_type, action, xp, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, event_key, work_type, action, amount, now_text),
        )
        streak = conn.execute(
            "SELECT * FROM activity_streaks WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not streak:
            streak_days = 1
            longest = 1
            conn.execute(
                """
                INSERT INTO activity_streaks
                    (user_id, current_days, longest_days, last_activity_date)
                VALUES (?, 1, 1, ?)
                """,
                (user_id, today),
            )
        else:
            previous = streak["last_activity_date"]
            if previous == today:
                streak_days = int(streak["current_days"])
                longest = int(streak["longest_days"])
            else:
                try:
                    previous_date = datetime.strptime(previous, "%Y-%m-%d").date()
                    gap = (current.date() - previous_date).days
                except (TypeError, ValueError):
                    gap = 0
                if gap == 1:
                    streak_days = int(streak["current_days"]) + 1
                elif gap > 1:
                    streak_days = 1
                else:
                    streak_days = int(streak["current_days"])
                longest = max(int(streak["longest_days"]), streak_days)
                conn.execute(
                    """
                    UPDATE activity_streaks
                    SET current_days = ?, longest_days = ?, last_activity_date = ?
                    WHERE user_id = ?
                    """,
                    (streak_days, longest, today, user_id),
                )
        conn.commit()
    unlock_gamification_achievements(user_id)
    summary = get_gamification_summary(user_id)
    summary["awarded"] = amount
    summary["streak_days"] = streak_days
    return summary


def unlock_gamification_achievements(user_id: int) -> None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        shift_count = conn.execute(
            "SELECT COUNT(*) FROM work_shifts WHERE user_id = ? AND source <> 'screenshot_orders'",
            (user_id,),
        ).fetchone()[0]
        goal_count = sum(
            1
            for work_type in ("taxi", "courier")
            for goal in get_work_goals(user_id, work_type)
            if not goal.get("progress_incomplete") and goal["current_value"] >= goal["target_value"]
        )
        with conn:
            achievements = {
                "first_start": 1 if conn.execute(
                    "SELECT 1 FROM driver_profiles WHERE user_id = ? LIMIT 1",
                    (user_id,),
                ).fetchone() else 0,
                "financier": conn.execute(
                    """
                    SELECT COUNT(*) FROM work_shifts
                    WHERE user_id = ?
                      AND (fuel_cost > 0 OR commission_cost > 0
                           OR maintenance_cost > 0 OR other_cost > 0
                           OR rental_cost > 0 OR insurance_cost > 0
                           OR tax_cost > 0 OR depreciation_cost > 0
                           OR charging_cost > 0 OR connectivity_cost > 0)
                    """,
                    (user_id,),
                ).fetchone()[0],
                "goal_seeker": goal_count,
                "shift_master": shift_count,
                "explorer": conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM driver_reports AS report
                    WHERE report.user_id = ? AND report.status = 'active'
                      AND EXISTS (
                          SELECT 1
                          FROM driver_reports AS other
                          WHERE other.user_id != report.user_id
                            AND other.work_type = report.work_type
                            AND other.category = report.category
                            AND other.district = report.district
                            AND other.status = 'active'
                            AND datetime(other.created_at) BETWEEN
                                datetime(report.created_at, '-30 minutes')
                                AND datetime(report.created_at, '+30 minutes')
                      )
                    """,
                    (user_id,),
                ).fetchone()[0],
            }
            for slug, progress in achievements.items():
                row = conn.execute(
                    """
                    SELECT * FROM achievements
                    WHERE slug = ? AND active = 1
                    """,
                    (slug,),
                ).fetchone()
                if not row:
                    continue
                existing = conn.execute(
                    "SELECT * FROM user_achievements WHERE user_id = ? AND slug = ?",
                    (user_id, slug),
                ).fetchone()
                unlocked_at = existing["unlocked_at"] if existing else None
                if progress >= int(row["target_count"]):
                    unlocked_at = unlocked_at or get_moscow_time().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                conn.execute(
                    """
                    INSERT INTO user_achievements
                        (user_id, slug, progress, unlocked_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, slug) DO UPDATE SET
                        progress = excluded.progress,
                        unlocked_at = COALESCE(
                            user_achievements.unlocked_at,
                            excluded.unlocked_at
                        )
                    """,
                    (user_id, slug, progress, unlocked_at),
                )
                if unlocked_at and int(row["xp_reward"]) > 0:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO xp_events
                            (user_id, event_key, work_type, action, xp, created_at)
                        VALUES (?, ?, ?, 'achievement_reward', ?, ?)
                        """,
                        (
                            user_id,
                            f"achievement:{slug}",
                            row["work_type"],
                            int(row["xp_reward"]),
                            unlocked_at,
                        ),
                    )
    return None


def get_gamification_summary(user_id: int) -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute(
            "SELECT COALESCE(SUM(xp), 0) FROM xp_events WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]
        levels = conn.execute(
            "SELECT * FROM xp_level_settings ORDER BY min_xp DESC",
        ).fetchall()
        streak = conn.execute(
            "SELECT * FROM activity_streaks WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        achievements = conn.execute(
            "SELECT * FROM achievements WHERE active = 1",
        ).fetchall()
        unlocked = {
            row["slug"]: row
            for row in conn.execute(
                "SELECT * FROM user_achievements WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        }
        tasks = conn.execute(
            "SELECT * FROM gamification_tasks WHERE active = 1",
        ).fetchall()

    xp = int(total)
    level = levels[-1]
    for candidate in levels:
        if xp >= int(candidate["min_xp"]):
            level = candidate
            break
    next_level = next(
        (
            candidate for candidate in reversed(levels)
            if int(candidate["level"]) == int(level["level"]) + 1
        ),
        None,
    )
    achievement_items = []
    for achievement in achievements:
        state = unlocked.get(achievement["slug"])
        achievement_items.append({
            "slug": achievement["slug"],
            "title": achievement["title"],
            "description": achievement["description"],
            "work_type": achievement["work_type"],
            "target_count": achievement["target_count"],
            "xp_reward": achievement["xp_reward"],
            "hidden": bool(achievement["hidden"]),
            "unlocked": bool(state and state["unlocked_at"]),
            "progress": int(state["progress"]) if state else 0,
        })
    task_items = []
    current = get_moscow_time()
    today_key = current.strftime("%Y-%m-%d")
    week_key = (current - timedelta(days=current.weekday())).strftime("%Y-%m-%d")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        for task in tasks:
            period_key = today_key if task["period"] == "daily" else week_key
            progress = conn.execute(
                """
                SELECT progress, completed_at
                FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = ? AND period_key = ?
                """,
                (user_id, task["slug"], period_key),
            ).fetchone()
            task_items.append({
                "slug": task["slug"],
                "title": task["title"],
                "description": task["description"],
                "work_type": task["work_type"],
                "period": task["period"],
                "target_count": task["target_count"],
                "xp_reward": task["xp_reward"],
                "progress": int(progress["progress"]) if progress else 0,
                "completed": bool(progress and progress["completed_at"]),
            })
    return {
        "xp": xp,
        "level": int(level["level"]),
        "level_title": level["title"],
        "next_level_xp": int(next_level["min_xp"]) if next_level else None,
        "progress_to_next": (
            min(100, int(round(
                (xp - int(level["min_xp"]))
                * 100
                / max(1, int(next_level["min_xp"]) - int(level["min_xp"]))
            )))
            if next_level else 100
        ),
        "current_streak": int(streak["current_days"]) if streak else 0,
        "longest_streak": int(streak["longest_days"]) if streak else 0,
        "achievements": achievement_items,
        "tasks": task_items,
        "awarded": 0,
    }


def get_gamification_admin_config() -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        xp_settings = conn.execute(
            "SELECT * FROM xp_settings ORDER BY action"
        ).fetchall()
        levels = conn.execute(
            "SELECT * FROM xp_level_settings ORDER BY level"
        ).fetchall()
        achievements = conn.execute(
            "SELECT * FROM achievements ORDER BY slug"
        ).fetchall()
        tasks = conn.execute(
            "SELECT * FROM gamification_tasks ORDER BY id"
        ).fetchall()
    return {
        "xp_settings": [dict(row) for row in xp_settings],
        "levels": [dict(row) for row in levels],
        "achievements": [dict(row) for row in achievements],
        "tasks": [dict(row) for row in tasks],
    }


def _write_gamification_admin_audit(
    conn: sqlite3.Connection,
    admin_user_id: int,
    action: str,
    entity_type: str,
    entity_id: str,
    old_value: sqlite3.Row,
    new_value: sqlite3.Row,
    now: int,
) -> None:
    conn.execute(
        """
        INSERT INTO gamification_admin_actions (
            admin_user_id, action, entity_type, entity_id,
            old_value, new_value, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            admin_user_id,
            action,
            entity_type,
            entity_id,
            json.dumps(dict(old_value), ensure_ascii=False),
            json.dumps(dict(new_value), ensure_ascii=False),
            now,
        ),
    )


def save_gamification_xp_setting(
    action: str,
    xp: int,
    daily_limit: int,
    active: bool,
    admin_user_id: int,
) -> Dict:
    if not isinstance(action, str) or not action:
        raise ValueError("action is required")
    if type(xp) is not int or not 0 <= xp <= 2**31 - 1:
        raise ValueError("xp must be a non-negative integer")
    if type(daily_limit) is not int or not 0 <= daily_limit <= 2**31 - 1:
        raise ValueError("daily_limit must be a non-negative integer")
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM xp_settings WHERE action = ?",
            (action,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise ValueError("Unknown XP action")
        conn.execute(
            """
            UPDATE xp_settings SET xp = ?, daily_limit = ?, active = ?
            WHERE action = ?
            """,
            (xp, daily_limit, int(active), action),
        )
        new = conn.execute(
            "SELECT * FROM xp_settings WHERE action = ?",
            (action,),
        ).fetchone()
        _write_gamification_admin_audit(
            conn,
            admin_user_id,
            "update",
            "xp_setting",
            action,
            old,
            new,
            now,
        )
        conn.commit()
    return dict(new)


def save_gamification_level(
    level: int,
    title: str,
    min_xp: int,
    admin_user_id: int,
) -> Dict:
    if type(level) is not int or level <= 0:
        raise ValueError("level must be a positive integer")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 50:
        raise ValueError("title must contain 1 to 50 characters")
    if type(min_xp) is not int or not 0 <= min_xp <= 2**31 - 1:
        raise ValueError("min_xp must be a non-negative integer")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM xp_level_settings WHERE level = ?",
            (level,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise ValueError("Unknown XP level")
        if level == 1 and min_xp != 0:
            conn.rollback()
            raise ValueError("Level 1 must start at 0 XP")
        lower = conn.execute(
            "SELECT MAX(min_xp) FROM xp_level_settings WHERE level < ?",
            (level,),
        ).fetchone()[0]
        higher = conn.execute(
            "SELECT MIN(min_xp) FROM xp_level_settings WHERE level > ?",
            (level,),
        ).fetchone()[0]
        if (lower is not None and min_xp <= lower) or (
            higher is not None and min_xp >= higher
        ):
            conn.rollback()
            raise ValueError("Level XP thresholds must increase with level")
        conn.execute(
            "UPDATE xp_level_settings SET title = ?, min_xp = ? WHERE level = ?",
            (title.strip(), min_xp, level),
        )
        new = conn.execute(
            "SELECT * FROM xp_level_settings WHERE level = ?",
            (level,),
        ).fetchone()
        _write_gamification_admin_audit(
            conn,
            admin_user_id,
            "update",
            "xp_level",
            str(level),
            old,
            new,
            now,
        )
        conn.commit()
    return dict(new)


def save_gamification_achievement(
    slug: str,
    title: str,
    description: str,
    work_type: str,
    target_count: int,
    xp_reward: int,
    hidden: bool,
    active: bool,
    admin_user_id: int,
) -> Dict:
    if not isinstance(slug, str) or not slug:
        raise ValueError("slug is required")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 100:
        raise ValueError("title must contain 1 to 100 characters")
    if not isinstance(description, str) or len(description.strip()) > 500:
        raise ValueError("description must contain at most 500 characters")
    if not isinstance(work_type, str) or work_type not in {
        "all", "taxi", "courier",
    }:
        raise ValueError("Unsupported work type")
    if type(target_count) is not int or not 1 <= target_count <= 1_000_000:
        raise ValueError("target_count must be a positive integer")
    if type(xp_reward) is not int or not 0 <= xp_reward <= 2**31 - 1:
        raise ValueError("xp_reward must be a non-negative integer")
    if type(hidden) is not bool or type(active) is not bool:
        raise ValueError("hidden and active must be booleans")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM achievements WHERE slug = ?",
            (slug,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise ValueError("Unknown achievement")
        conn.execute(
            """
            UPDATE achievements SET title = ?, description = ?, work_type = ?,
                target_count = ?, xp_reward = ?, hidden = ?, active = ?
            WHERE slug = ?
            """,
            (
                title.strip(),
                description.strip(),
                work_type,
                target_count,
                xp_reward,
                int(hidden),
                int(active),
                slug,
            ),
        )
        new = conn.execute(
            "SELECT * FROM achievements WHERE slug = ?",
            (slug,),
        ).fetchone()
        _write_gamification_admin_audit(
            conn,
            admin_user_id,
            "update",
            "achievement",
            slug,
            old,
            new,
            now,
        )
        conn.commit()
    return dict(new)


def save_gamification_task(
    task_id: int,
    title: str,
    description: str,
    work_type: str,
    period: str,
    action: str,
    target_count: int,
    xp_reward: int,
    active: bool,
    admin_user_id: int,
) -> Dict:
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("task_id must be a positive integer")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 100:
        raise ValueError("title must contain 1 to 100 characters")
    if not isinstance(description, str) or len(description.strip()) > 500:
        raise ValueError("description must contain at most 500 characters")
    if not isinstance(work_type, str) or work_type not in {
        "all", "taxi", "courier",
    }:
        raise ValueError("Unsupported work type")
    if not isinstance(period, str) or period not in {"daily", "weekly"}:
        raise ValueError("Unsupported task period")
    if not isinstance(action, str) or action not in {
        "expense_added",
        "forecast_view",
        "shift_report",
        "goal_set",
        "courier_shift_report",
    }:
        raise ValueError("Unsupported task action")
    if type(target_count) is not int or not 1 <= target_count <= 1_000_000:
        raise ValueError("target_count must be a positive integer")
    if type(xp_reward) is not int or not 0 <= xp_reward <= 2**31 - 1:
        raise ValueError("xp_reward must be a non-negative integer")
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM gamification_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not old:
            conn.rollback()
            raise ValueError("Unknown gamification task")
        conn.execute(
            """
            UPDATE gamification_tasks SET title = ?, description = ?,
                work_type = ?, period = ?, action = ?, target_count = ?,
                xp_reward = ?, active = ?
            WHERE id = ?
            """,
            (
                title.strip(),
                description.strip(),
                work_type,
                period,
                action,
                target_count,
                xp_reward,
                int(active),
                task_id,
            ),
        )
        new = conn.execute(
            "SELECT * FROM gamification_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        _write_gamification_admin_audit(
            conn,
            admin_user_id,
            "update",
            "gamification_task",
            str(task_id),
            old,
            new,
            now,
        )
        conn.commit()
    return dict(new)


def update_gamification_task(
    user_id: int,
    action: str,
    work_type: str,
    event_key: str,
    now: datetime | None = None,
) -> bool:
    current = now or get_moscow_time()
    today_key = current.strftime("%Y-%m-%d")
    week_key = (current - timedelta(days=current.weekday())).strftime("%Y-%m-%d")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        if event_key.startswith("work_order:") and not conn.execute(
            "SELECT 1 FROM work_orders WHERE user_id = ? AND id = ? AND verification_status = 'confirmed'",
            (user_id, event_key.partition(":")[2]),
        ).fetchone():
            return False
        tasks = conn.execute(
            """
            SELECT * FROM gamification_tasks
            WHERE active = 1 AND action = ?
              AND (work_type = 'all' OR work_type = ?)
            """,
            (action, work_type),
        ).fetchall()
        updated = False
        for task in tasks:
            period_key = today_key if task["period"] == "daily" else week_key
            row = conn.execute(
                """
                SELECT * FROM gamification_task_progress
                WHERE user_id = ? AND task_slug = ? AND period_key = ?
                """,
                (user_id, task["slug"], period_key),
            ).fetchone()
            progress = int(row["progress"]) if row else 0
            completed = bool(row and row["completed_at"])
            if completed:
                continue
            inserted = conn.execute(
                """
                INSERT OR IGNORE INTO gamification_task_events
                    (user_id, task_slug, event_key, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    user_id,
                    task["slug"],
                    event_key,
                    current.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            if not inserted.rowcount:
                continue
            progress += 1
            completed_at = current.strftime("%Y-%m-%d %H:%M:%S")
            if progress < int(task["target_count"]):
                completed_at = None
            conn.execute(
                """
                INSERT INTO gamification_task_progress
                    (user_id, task_slug, period_key, progress, completed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, task_slug, period_key)
                DO UPDATE SET progress = excluded.progress,
                              completed_at = excluded.completed_at
                """,
                (
                    user_id,
                    task["slug"],
                    period_key,
                    progress,
                    completed_at,
                ),
            )
            if completed_at:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO xp_events
                        (user_id, event_key, work_type, action, xp, created_at)
                    VALUES (?, ?, ?, 'task_reward', ?, ?)
                    """,
                    (
                        user_id,
                        f"task:{task['slug']}:{period_key}",
                        work_type,
                        int(task["xp_reward"]),
                        completed_at,
                    ),
                )
                updated = True
        conn.commit()
    return updated


def get_subscription_access(user_id: int, now: int | None = None) -> Dict:
    """Return the active server-owned tier for an onboarded account."""
    current_time = int(time.time()) if now is None else now
    if user_id in config.ADMIN_IDS:
        return {
            "status": "admin",
            "active": True,
            "plan_id": subscriptions.PAID_PLAN,
            "plan_name": subscriptions.PLANS[subscriptions.PAID_PLAN]["name"],
            "price_rub": subscriptions.plan_price(subscriptions.PAID_PLAN),
            "features": list(subscriptions.plan_features(subscriptions.PAID_PLAN)),
            "trial_started_at": 0,
            "trial_expires_at": 0,
            "paid_until": 0,
            "auto_renew": False,
            "payment_method_saved": False,
        }
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO user_subscriptions (
                    user_id, trial_started_at, trial_expires_at, plan_id, updated_at
                )
                VALUES (?, 0, 0, 'free', ?)
                """,
                (user_id, current_time),
            )
        row = conn.execute(
            """
            SELECT trial_started_at, trial_expires_at, paid_until, plan_id,
                   yookassa_payment_method_id, auto_renew
            FROM user_subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    trial_expires_at = row["trial_expires_at"]
    paid_until = row["paid_until"]
    plan_id = row["plan_id"]
    if current_time < paid_until:
        status = "paid"
        active_plan_id = subscriptions.access_plan(plan_id)
    else:
        status = "free"
        active_plan_id = "free"
    if active_plan_id not in subscriptions.PLANS:
        logger.error("Unsupported stored subscription plan %r for user %s", active_plan_id, user_id)
        active_plan_id = "free"
        status = "free"
    return {
        "status": status,
        "active": True,
        "plan_id": active_plan_id,
        "plan_name": subscriptions.PLANS[active_plan_id]["name"],
        "price_rub": subscriptions.plan_price(active_plan_id),
        "renewal_price_rub": (
            subscriptions.plan_price(plan_id)
            if status == "paid" and config.YOOKASSA_RECURRING_ENABLED and row["auto_renew"]
            else None
        ),
        "features": list(subscriptions.plan_features(active_plan_id)),
        "trial_started_at": row["trial_started_at"],
        "trial_expires_at": trial_expires_at,
        "paid_until": paid_until,
        "auto_renew": (
            config.YOOKASSA_RECURRING_ENABLED and bool(row["auto_renew"])
        ),
        "auto_renew_available": config.YOOKASSA_RECURRING_ENABLED,
        "payment_method_saved": (
            config.YOOKASSA_RECURRING_ENABLED
            and bool(row["yookassa_payment_method_id"])
        ),
    }


def start_yookassa_payment(
    user_id: int,
    kind: str = "initial",
    now: int | None = None,
    promo_code: str = "",
    plan_id: str | None = None,
    *, expected_amount_kopeks: int | None = None,
) -> Dict:
    current_time = int(time.time()) if now is None else now
    if kind not in {"initial", "renewal"}:
        raise ValueError("Unsupported payment type")
    if not isinstance(promo_code, str) or len(promo_code) > 40:
        raise ValueError("Invalid promo code")
    if kind == "initial" and plan_id is not None and plan_id != subscriptions.PAID_PLAN:
        raise ValueError("Choose a paid subscription plan")
    normalized_promo_code = promo_code.strip().upper()

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        subscription = conn.execute(
            """
            SELECT paid_until, terms_accepted_at, yookassa_payment_method_id,
                   auto_renew, plan_id
            FROM user_subscriptions WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        if not subscription or not subscription[1]:
            conn.rollback()
            raise ValueError("Subscription terms have not been accepted")

        paid_until, _, saved_method_id, auto_renew, current_plan_id = subscription
        promo = None
        if kind == "initial":
            selected_plan_id = subscriptions.PAID_PLAN
            if normalized_promo_code:
                promo = conn.execute(
                    """
                    SELECT promo.ambassador_user_id, promo.discount_percent
                    FROM partner_promo_codes AS promo
                    JOIN ambassadors AS ambassador
                      ON ambassador.user_id = promo.ambassador_user_id
                    WHERE promo.code = ? AND promo.active = 1
                      AND ambassador.active = 1
                    """,
                    (normalized_promo_code,),
                ).fetchone()
                if not promo:
                    conn.rollback()
                    raise ValueError("Promo code is inactive or not found")
                if int(promo["ambassador_user_id"]) == int(user_id):
                    conn.rollback()
                    raise ValueError("A partner cannot use their own promo code")
            amount = subscriptions.checkout_amount_kopeks(
                selected_plan_id, promo["discount_percent"] if promo else 0,
            )
            list_price = subscriptions.checkout_amount_kopeks(selected_plan_id)
            if amount <= 0:
                raise ValueError("Zero amount is not supported")
            if expected_amount_kopeks is not None and amount != expected_amount_kopeks:
                raise ValueError("Promo price changed")
            pending = conn.execute(
                """
                SELECT * FROM yookassa_payments
                WHERE user_id = ? AND kind = 'initial'
                  AND status IN ('pending', 'waiting_for_capture')
                ORDER BY created_at DESC LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            if pending:
                if pending["plan_id"] != selected_plan_id:
                    conn.rollback()
                    raise ValueError(
                        "A pending payment already exists for another plan"
                    )
                if pending["promo_code"] != normalized_promo_code:
                    conn.rollback()
                    raise ValueError(
                        "A pending payment already exists with another promo code"
                    )
                if subscriptions.payment_amount_kopeks(pending) != amount:
                    raise ValueError("A pending payment already exists for another amount")
                conn.commit()
                return dict(pending)
            if paid_until > current_time and auto_renew:
                conn.rollback()
                raise ValueError("Subscription is already active with auto-renewal")
            if paid_until > current_time and selected_plan_id != subscriptions.access_plan(current_plan_id):
                conn.rollback()
                raise ValueError(
                    "An active subscription can only be extended on its current plan"
                )
            period_start = max(paid_until, current_time)
            method_id = ""
        else:
            if (
                not config.YOOKASSA_RECURRING_ENABLED
                or not auto_renew
                or not saved_method_id
            ):
                conn.rollback()
                raise ValueError("Auto-renewal is not enabled")
            selected_plan_id = plan_id or current_plan_id
            if (
                selected_plan_id != current_plan_id
                or subscriptions.plan_price(selected_plan_id) <= 0
            ):
                conn.rollback()
                raise ValueError("Renewal plan does not match the active subscription")
            amount = list_price = subscriptions.checkout_amount_kopeks(selected_plan_id)
            period_start = paid_until
            pending = conn.execute(
                """
                SELECT * FROM yookassa_payments
                WHERE user_id = ? AND kind = 'renewal' AND period_start = ?
                  AND status IN ('pending', 'waiting_for_capture')
                ORDER BY created_at DESC LIMIT 1
                """,
                (user_id, period_start),
            ).fetchone()
            if pending:
                conn.commit()
                return dict(pending)
            if paid_until > current_time + 24 * 60 * 60:
                conn.rollback()
                raise ValueError("Renewal is not due yet")
            method_id = saved_method_id

        payment_ref = uuid.uuid4().hex
        idempotence_key = uuid.uuid4().hex
        conn.execute(
            """
            INSERT INTO yookassa_payments (
                payment_ref, user_id, kind, idempotence_key, payment_method_id,
                period_start, plan_id, promo_code, promo_ambassador_user_id,
                promo_discount_percent, amount_kopeks, list_price_kopeks, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                payment_ref,
                user_id,
                kind,
                idempotence_key,
                method_id,
                period_start,
                selected_plan_id,
                normalized_promo_code if kind == "initial" else "",
                promo["ambassador_user_id"] if promo else None,
                promo["discount_percent"] if promo else None,
                amount,
                list_price,
                current_time,
                current_time,
            ),
        )
        conn.commit()
    return get_yookassa_payment(payment_ref)


def get_yookassa_payment(payment_ref: str) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM yookassa_payments WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
    return dict(row) if row else None


def get_pending_yookassa_payment(user_id: int) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM yookassa_payments
            WHERE user_id = ? AND kind = 'initial'
              AND status IN ('pending', 'waiting_for_capture')
            ORDER BY created_at DESC LIMIT 1
            """,
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def update_yookassa_payment(
    payment_ref: str,
    provider_payment_id: str,
    status: str,
    confirmation_url: str = "",
    now: int | None = None,
) -> bool:
    if status not in {"pending", "waiting_for_capture", "succeeded", "canceled"}:
        return False
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE yookassa_payments
                SET provider_payment_id = ?, status = ?, confirmation_url = ?,
                    updated_at = ?
                WHERE payment_ref = ?
                  AND (provider_payment_id IS NULL OR provider_payment_id = ?)
                  AND (status <> 'succeeded' OR ? = 'succeeded')
                """,
                (
                    provider_payment_id,
                    status,
                    confirmation_url,
                    current_time,
                    payment_ref,
                    provider_payment_id,
                    status,
                ),
            )
    return updated.rowcount == 1


def record_yookassa_payment(
    payment_ref: str,
    payment: Dict,
    now: int | None = None,
) -> bool:
    current_time = int(time.time()) if now is None else now
    try:
        amount = Decimal(str(payment["amount"]["value"]))
    except (KeyError, TypeError, InvalidOperation):
        return False
    metadata = payment.get("metadata") or {}
    payment_method = payment.get("payment_method") or {}
    metadata_plan_id = metadata.get("plan_id", "legacy")
    expected_purpose = {
        "initial": "subscription",
        "renewal": "subscription_renewal",
    }
    if (
        not amount.is_finite()
        or not payment.get("id")
        or payment.get("status") != "succeeded"
        or payment.get("paid") is not True
        or payment.get("currency", payment.get("amount", {}).get("currency")) != "RUB"
        or metadata.get("payment_ref") != payment_ref
        or not str(metadata.get("user_id", "")).isdigit()
    ):
        return False

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        record = conn.execute(
            "SELECT * FROM yookassa_payments WHERE payment_ref = ?",
            (payment_ref,),
        ).fetchone()
        if (
            not record
            or amount != Decimal(subscriptions.payment_amount_kopeks(record)) / 100
            or int(metadata["user_id"]) != record["user_id"]
            or metadata_plan_id != record["plan_id"]
            or metadata.get("purpose") != expected_purpose[record["kind"]]
            or (
                record["provider_payment_id"]
                and record["provider_payment_id"] != payment["id"]
            )
        ):
            conn.rollback()
            return False
        subscription = conn.execute(
            """
            SELECT paid_until, terms_accepted_at
            FROM user_subscriptions WHERE user_id = ?
            """,
            (record["user_id"],),
        ).fetchone()
        if not subscription or not subscription["terms_accepted_at"]:
            conn.rollback()
            return False
        if record["applied_at"] is not None and record["provider_payment_id"] != payment["id"]:
            return False
        if record["applied_at"] is None:
            effective_start = max(
                current_time,
                record["period_start"],
                subscription["paid_until"],
            )
            expires_at = effective_start + subscriptions.SUBSCRIPTION_PERIOD_SECONDS
            saved_method_id = (
                payment_method.get("id")
                if (
                    config.YOOKASSA_RECURRING_ENABLED
                    and payment_method.get("saved") is True
                )
                else ""
            )
            if record["kind"] == "initial":
                updated = conn.execute(
                    """
                    UPDATE user_subscriptions
                    SET paid_until = ?, plan_id = ?, yookassa_payment_method_id = ?,
                        auto_renew = ?, latest_charge_id = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        expires_at,
                        record["plan_id"],
                        saved_method_id,
                        int(bool(saved_method_id)),
                        payment["id"],
                        current_time,
                        record["user_id"],
                    ),
                )
            else:
                updated = conn.execute(
                    """
                    UPDATE user_subscriptions
                    SET paid_until = ?, plan_id = ?, latest_charge_id = ?, updated_at = ?
                    WHERE user_id = ? AND auto_renew = 1
                      AND yookassa_payment_method_id = ?
                    """,
                    (
                        expires_at,
                        record["plan_id"],
                        payment["id"],
                        current_time,
                        record["user_id"],
                        record["payment_method_id"],
                    ),
                )
                if updated.rowcount != 1:
                    conn.rollback()
                    return False
            conn.execute(
                """
                UPDATE yookassa_payments
                SET provider_payment_id = ?, status = 'succeeded', applied_at = ?,
                    had_paid_period = ?, updated_at = ?
                WHERE payment_ref = ?
                """,
                (payment["id"], current_time, int(subscription["paid_until"] > 0),
                 current_time, payment_ref),
            )
        conn.commit()
    record_partner_accrual(
        payment_ref,
        payment["id"],
        int(amount * 100),
        record["kind"],
        record["applied_at"] if record["applied_at"] is not None else current_time,
    )
    return True


def cancel_yookassa_payment(
    payment_ref: str,
    now: int | None = None,
) -> int | None:
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            row = conn.execute(
                "SELECT user_id, kind FROM yookassa_payments WHERE payment_ref = ?",
                (payment_ref,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE yookassa_payments SET status = 'canceled', updated_at = ?
                WHERE payment_ref = ? AND status <> 'succeeded'
                """,
                (current_time, payment_ref),
            )
            if row[1] == "renewal":
                conn.execute(
                    """
                    UPDATE user_subscriptions
                    SET auto_renew = 0, yookassa_payment_method_id = '',
                        updated_at = ?
                    WHERE user_id = ?
                    """,
                    (current_time, row[0]),
                )
    return int(row[0])


def cancel_yookassa_auto_renewal(user_id: int, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE user_subscriptions
                SET auto_renew = 0, yookassa_payment_method_id = '', updated_at = ?
                WHERE user_id = ? AND auto_renew = 1
                """,
                (current_time, user_id),
            )
    return updated.rowcount == 1


def get_due_yookassa_subscriptions(
    now: int | None = None,
    lead_seconds: int = 0,
) -> List[Dict]:
    if not config.YOOKASSA_RECURRING_ENABLED:
        return []
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT s.user_id, s.paid_until, s.yookassa_payment_method_id,
                   s.plan_id
            FROM user_subscriptions AS s
            WHERE s.auto_renew = 1
              AND s.yookassa_payment_method_id <> ''
              AND s.paid_until <= ?
            ORDER BY s.paid_until
            """,
            (current_time + lead_seconds,),
        ).fetchall()
    return [dict(row) for row in rows]


def save_yookassa_terms(user_id: int, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE user_subscriptions
                SET terms_accepted_at = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (current_time, current_time, user_id),
            )
    return updated.rowcount == 1


def set_payment_support_pending(user_id: int, now: int | None = None):
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO payment_support_pending (user_id, requested_at)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at
                """,
                (user_id, current_time),
            )


def consume_payment_support_pending(user_id: int) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            deleted = conn.execute(
                "DELETE FROM payment_support_pending WHERE user_id = ?",
                (user_id,),
            )
    return deleted.rowcount == 1


def cancel_payment_support_pending(user_id: int) -> bool:
    return consume_payment_support_pending(user_id)


def add_coefficient(user_id: int, username: str, district: str, 
                    coefficient: float, weather: str = "", notes: str = "", *, work_type: str = "taxi") -> bool:
    """Добавляет запись о коэффициенте"""
    if work_type not in ("taxi", "courier"):
        return False
    conn = None
    try:
        now = get_moscow_time()  # ← ИСПРАВЛЕНО: московское время
        conn = sqlite3.connect(config.DB_PATH)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO coefficients 
            (user_id, username, district, coefficient, weather, day_of_week, hour, notes, timestamp, work_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, username, district, coefficient, weather, 
              now.weekday(), now.hour, notes, now.strftime('%Y-%m-%d %H:%M:%S'), work_type))
        conn.commit()
        return True
    except Exception as e:
        print(f"Ошибка добавления коэффициента: {e}")
        return False
    finally:
        # ИСПРАВЛЕНО: раньше при ошибке соединение оставалось открытым
        if conn is not None:
            conn.close()


def _record_user_activity(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO user_activity_days (user_id, activity_date)
        VALUES (?, ?)
        """,
        (user_id, get_moscow_time().date().isoformat()),
    )


def add_user(user_id: int, username: str, first_name: str, last_name: str):
    """Добавляет или обновляет пользователя (не трогая joined_at и is_active)"""
    conn = sqlite3.connect(config.DB_PATH)
    try:
        cursor = conn.cursor()
        # ИСПРАВЛЕНО: INSERT OR REPLACE удалял строку и создавал новую,
        # из-за чего при каждом /start сбрасывались joined_at и is_active.
        cursor.execute("""
            INSERT INTO users (
                user_id, username, first_name, last_name, onboarding_complete,
                last_seen_at
            )
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                last_seen_at = excluded.last_seen_at
        """, (
            user_id,
            username,
            first_name,
            last_name,
            get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
        ))
        _record_user_activity(conn, user_id)
        conn.commit()
    finally:
        conn.close()


def _record_product_event(conn, user_id: int, event_type: str, event_id: str) -> None:
    now = datetime.now(timezone.utc)
    conn.execute(
        """
        INSERT OR IGNORE INTO product_events
        SELECT user_id, ?, ?, ?, ? FROM users WHERE user_id = ? AND is_active = 1
        """,
        (event_type, event_id, now.strftime("%Y-%m-%d %H:%M:%S"),
         now.astimezone(config.MOSCOW_TZ).date().isoformat(), user_id),
    )


def record_recommendation_open(user_id: int) -> None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        _record_product_event(conn, user_id, "recommendation", get_moscow_time().date().isoformat())


def get_consent(user_id: int, document_type: str, version: str) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            """SELECT version, action FROM consent_events
               WHERE user_id = ? AND document_type = ? ORDER BY id DESC LIMIT 1""",
            (user_id, document_type),
        ).fetchone()
    return row == (version, "accepted")


def _ocr_consent_current(conn, user_id: int, version: str) -> bool:
    row = conn.execute(
        """SELECT version, action FROM consent_events WHERE user_id = ? AND document_type = 'ocr'
           ORDER BY id DESC LIMIT 1""", (user_id,),
    ).fetchone()
    return row is not None and tuple(row) == (version, "accepted")


def last_consent(user_id: int, document_type: str) -> tuple | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        return conn.execute(
            """SELECT version, action FROM consent_events
               WHERE user_id = ? AND document_type = ? ORDER BY id DESC LIMIT 1""",
            (user_id, document_type),
        ).fetchone()


def save_consent(
    user_id: int, document_type: str, version: str, action: str, *, source: str = "mini_app",
) -> bool:
    if source not in ("mini_app", "telegram_bot"):
        raise ValueError("Unsupported consent source")
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ? AND is_active = 1", (user_id,)).fetchone():
            return False
        last = conn.execute(
            """SELECT version, action FROM consent_events
               WHERE user_id = ? AND document_type = ? ORDER BY id DESC LIMIT 1""",
            (user_id, document_type),
        ).fetchone()
        if action == "revoked" and (last is None or last[0] != version):
            return False
        if last != (version, action):
            conn.execute(
                """INSERT INTO consent_events
                   (user_id, document_type, version, action, utc_timestamp, source)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, document_type, version, action, datetime.now(timezone.utc).isoformat(), source),
            )
        if document_type == "ocr" and action == "revoked":
            conn.execute(
                "DELETE FROM work_order_candidates WHERE user_id = ? AND status = 'pending'", (user_id,)
            )
        return True


def policy_acknowledged(user_id: int, version: str) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        return conn.execute(
            """SELECT 1 FROM policy_acknowledgements WHERE user_id = ? AND version = ?
               UNION ALL SELECT 1 FROM consent_events WHERE user_id = ? AND privacy_version = ? LIMIT 1""",
            (user_id, version, user_id, version),
        ).fetchone() is not None


def acknowledge_policy(user_id: int, version: str) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ? AND is_active = 1", (user_id,)).fetchone():
            return False
        conn.execute(
            "INSERT OR IGNORE INTO policy_acknowledgements VALUES (?, ?, ?, 'mini_app')",
            (user_id, version, datetime.now(timezone.utc).isoformat()),
        )
        return True


def support_requests(user_id: int | None) -> list[dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT id, category, status, created_at, updated_at FROM support_requests
               WHERE (? IS NULL OR user_id = ?) ORDER BY id DESC LIMIT 100""",
            (user_id, user_id),
        ).fetchall()
    return [dict(row) for row in rows]


def submit_support_request(user_id: int, category: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """SELECT id FROM support_requests WHERE user_id = ? AND category = ?
               AND status <> 'closed' ORDER BY id DESC LIMIT 1""", (user_id, category),
        ).fetchone()
        if existing:
            return existing[0]
        return conn.execute(
            "INSERT INTO support_requests (user_id, category, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (user_id, category, now, now),
        ).lastrowid


def set_support_status(staff_id: int, request_id: int, status: str) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    transitions = {"received": ("in_review", "closed"), "in_review": ("closed",), "closed": ()}
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT user_id, status FROM support_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return False
        if row[1] == status:
            return True
        if status not in transitions[row[1]]:
            return False
        conn.execute("UPDATE support_requests SET status = ?, updated_at = ? WHERE id = ?", (status, now, request_id))
        conn.execute("INSERT INTO support_request_events VALUES (?, ?, ?, ?, ?)",
                     (request_id, row[0], status, now, staff_id))
        return True


def record_user_activity(user_id: int) -> None:
    """Record one authenticated app activity entry for the current Moscow day."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        # Do not recreate an activity record after an account was removed.
        conn.execute(
            """
            INSERT OR IGNORE INTO user_activity_days (user_id, activity_date)
            SELECT user_id, ? FROM users WHERE user_id = ?
            """,
            (get_moscow_time().date().isoformat(), user_id),
        )


def is_user_onboarded(user_id: int) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            """
            SELECT onboarding_complete
            FROM users
            WHERE user_id = ? AND trim(preferred_name) != ''
            """,
            (user_id,),
        ).fetchone()
    return bool(row and row[0])


def complete_onboarding(
    user_id: int, preferred_name: str, work_type: str, *,
    terms_version: str | None = None, privacy_version: str | None = None,
    vehicle_type: str = "",
) -> bool:
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE users
                SET preferred_name = ?, onboarding_complete = 1,
                    active_work_type = ?
                WHERE user_id = ?
                  AND (onboarding_complete = 0 OR trim(preferred_name) = '')
                """,
                (preferred_name, work_type, user_id),
            )
            if updated.rowcount != 1:
                return False

            now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO driver_profiles (user_id, work_type, updated_at, vehicle_type)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, work_type) DO UPDATE SET updated_at = excluded.updated_at,
                    vehicle_type = COALESCE(NULLIF(excluded.vehicle_type, ''), driver_profiles.vehicle_type)
                """,
                (user_id, work_type, now, vehicle_type),
            )
            if terms_version and privacy_version:
                conn.execute(
                    "INSERT OR IGNORE INTO policy_acknowledgements VALUES (?, ?, ?, 'onboarding')",
                    (user_id, privacy_version, datetime.now(timezone.utc).isoformat()),
                )
                conn.execute(
                    """INSERT INTO consent_events
                       (user_id, document_type, version, action, utc_timestamp, source, privacy_version)
                       VALUES (?, 'terms', ?, 'accepted', ?, 'onboarding', ?)""",
                    (user_id, terms_version, datetime.now(timezone.utc).isoformat(), privacy_version),
                )
    award_gamification_xp(
        user_id,
        "profile_complete",
        f"profile_complete:{user_id}:{work_type}",
        work_type,
    )
    return True


def set_active_work_profile(user_id: int, work_type: str) -> bool:
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE users
                SET active_work_type = ?, last_seen_at = ?
                WHERE user_id = ?
                """,
                (
                    work_type,
                    get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
                    user_id,
                ),
            )
    return updated.rowcount == 1


def get_active_work_profile(user_id: int) -> str:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            "SELECT active_work_type FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    active = row[0] if row else ""
    if active in {"taxi", "courier"}:
        return active
    directions = get_driver_directions(user_id)
    return directions[0] if directions else "taxi"


def upsert_work_goal(
    user_id: int,
    work_type: str,
    period_type: str,
    metric_type: str,
    target_value: int,
) -> Dict:
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    if period_type not in {"day", "week", "month"}:
        raise ValueError("Unsupported period type")
    if metric_type not in {"net_profit", "gross_income", "orders", "shifts"}:
        raise ValueError("Unsupported goal metric")
    if not isinstance(target_value, int) or target_value < 0:
        raise ValueError("Target value must be a non-negative integer")
    current_time = get_moscow_time()
    now = current_time.strftime("%Y-%m-%d %H:%M:%S")
    today = current_time.strftime("%Y-%m-%d")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            existing = conn.execute(
                """
                SELECT target_value, active FROM work_goals
                WHERE user_id = ? AND work_type = ?
                  AND period_type = ? AND metric_type = ?
                """,
                (user_id, work_type, period_type, metric_type),
            ).fetchone()
            is_first_goal = not conn.execute(
                "SELECT 1 FROM work_goals WHERE user_id = ? LIMIT 1",
                (user_id,),
            ).fetchone()
            changed = (
                not existing
                or int(existing["target_value"]) != target_value
                or not existing["active"]
            )
            conn.execute(
                """
                INSERT INTO work_goals (
                    user_id, work_type, period_type, metric_type,
                    target_value, active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(user_id, work_type, period_type, metric_type)
                DO UPDATE SET target_value = excluded.target_value,
                              active = 1,
                              updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    work_type,
                    period_type,
                    metric_type,
                    target_value,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM work_goals
                WHERE user_id = ? AND work_type = ?
                  AND period_type = ? AND metric_type = ?
                """,
                (user_id, work_type, period_type, metric_type),
            ).fetchone()
    if changed:
        award_gamification_xp(
            user_id,
            "goal_set",
            f"goal_set:{user_id}:{work_type}:{period_type}:{metric_type}:{today}",
            work_type,
        )
        update_gamification_task(
            user_id,
            "goal_set",
            work_type,
            f"goal_set_task:{user_id}:{work_type}:{period_type}:{metric_type}:{today}",
        )
    if is_first_goal and changed:
        award_gamification_xp(
            user_id,
            "first_goal",
            f"first_goal:{user_id}",
            work_type,
        )
    return dict(row)


def deactivate_work_goal(
    user_id: int,
    work_type: str,
    period_type: str,
    metric_type: str,
) -> bool:
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            updated = conn.execute(
                """
                UPDATE work_goals
                SET active = 0, updated_at = ?
                WHERE user_id = ? AND work_type = ? AND period_type = ?
                  AND metric_type = ?
                """,
                (now, user_id, work_type, period_type, metric_type),
            )
    return updated.rowcount == 1


def get_work_goals(
    user_id: int,
    work_type: str,
    now: datetime | None = None,
) -> List[Dict]:
    current_time = now or get_moscow_time()
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        goals = conn.execute(
            """
            SELECT * FROM work_goals
            WHERE user_id = ? AND work_type = ? AND active = 1
            ORDER BY period_type, metric_type
            """,
            (user_id, work_type),
        ).fetchall()

    results = []
    for goal_row in goals:
        goal = dict(goal_row)
        period_type = goal["period_type"]
        if period_type == "day":
            start = current_time.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period_type == "week":
            start = current_time.replace(hour=0, minute=0, second=0, microsecond=0)
            start -= timedelta(days=start.weekday())
        else:
            start = current_time.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
        metric = goal["metric_type"]
        if metric == "net_profit":
            net_income = get_work_summary(user_id, work_type, start)["net_income"]
            goal["progress_incomplete"] = net_income is None
            if net_income is None:
                goal.update(current_value=None, progress_percent=None, remaining_value=None)
                results.append(goal)
                continue
            current = round(net_income)
        else:
            with closing(sqlite3.connect(config.DB_PATH)) as conn:
                conn.row_factory = sqlite3.Row
                shifts = conn.execute(
                    f"""
                    SELECT gross_income, tips, orders_count, orders_count_known, source
                    FROM financial_shifts
                    WHERE user_id = ? AND work_type = ?
                      AND {SHIFT_PERIOD_SQL} >= ?
                    """,
                    (user_id, work_type, start.strftime("%Y-%m-%d %H:%M:%S")),
                ).fetchall()

            if metric == "shifts":
                current = sum(row["source"] != "screenshot_orders" for row in shifts)
            elif metric == "orders":
                current = sum(
                    int(row["orders_count"])
                    for row in shifts
                    if int(row["orders_count_known"]) == 1
                )
            else:
                gross_kopeks = sum(
                    int((Decimal(str(row["gross_income"])) + Decimal(str(row["tips"]))) * 100)
                    for row in shifts
                )
                current = round(gross_kopeks / 100)

        target = int(goal["target_value"])
        goal["current_value"] = max(0, current)
        goal["progress_percent"] = (
            min(100, int(round(current * 100 / target))) if target > 0
            else 100
        )
        goal["remaining_value"] = max(0, target - goal["current_value"])
        results.append(goal)
    return results


def get_stats_by_district(district: str, limit: int = 50) -> List[Dict]:
    """Возвращает статистику по району"""
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM coefficients 
        WHERE district = ? 
        ORDER BY timestamp DESC 
        LIMIT ?
    """, (district, limit))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_all_data() -> List[Dict]:
    """Все данные для аналитики"""
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM coefficients ORDER BY timestamp DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_districts_stats() -> List[Dict]:
    """Статистика по районам: средний коэффициент, количество записей"""
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            district,
            AVG(coefficient) as avg_coef,
            MAX(coefficient) as max_coef,
            COUNT(*) as count,
            MAX(timestamp) as last_update
        FROM coefficients 
        GROUP BY district
        HAVING count >= ?
        ORDER BY avg_coef DESC
    """, (config.MIN_DATA_POINTS,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_user_stats(user_id: int, work_type: str | None = None) -> Dict:
    """Статистика пользователя"""
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT COUNT(*) as total_records, 
               AVG(coefficient) as avg_coef,
               MAX(timestamp) as last_record
        FROM coefficients
        WHERE user_id = ? AND (? IS NULL OR work_type = ?)
    """, (user_id, work_type, work_type))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else {}


OCR_NUMERIC_FIELDS = (
    "distance_km", "weight_kg", "gross_payment_amount_kopeks", "base_cost_kopeks",
    "paid_delivery_kopeks", "base_level_bonus_percent", "base_level_bonus_amount_kopeks",
    "high_demand_bonus_percent", "high_demand_bonus_amount_kopeks",
    "other_bonus_amount_kopeks", "unidentified_bonus_amount_kopeks",
    "unidentified_bonus_percent", "total_bonus_amount_kopeks", "cash_cost_kopeks", "confidence",
)


def _ocr_json_object(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _ocr_confidence(value):
    allowed = (*OCR_NUMERIC_FIELDS, "gross_payment", "base_cost", "paid_delivery",
               "distance", "weight", "status", "started_at", "completed_at")
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if key in allowed
            and type(item) in (int, float) and 0 <= item <= 1}


def _safe_ocr_candidate(data):
    result = {key: value for key in OCR_NUMERIC_FIELDS if key in data
              and ((value := data[key]) is None or (type(value) in (int, float) and 0 <= value <= 10**12))}
    for key, form in (("started_at", "%Y-%m-%d %H:%M:%S"), ("completed_at", "%Y-%m-%d %H:%M:%S"),
                      ("entered_work_date", "%Y-%m-%d")):
        try:
            result[key] = datetime.strptime(data.get(key), form).strftime(form)
        except (TypeError, ValueError):
            result[key] = None
    if data.get("status") in ("completed", "cancelled"):
        result["status"] = data["status"]
    if data.get("user_level_at_order") in tuple(courier_bonus.BASE_LEVELS):
        result["user_level_at_order"] = data["user_level_at_order"]
    result["field_confidence"] = _ocr_confidence(data.get("field_confidence"))
    result["courier_demand"] = courier_bonus.safe_observation(data.get("courier_demand"))
    suggestion = data.get("pickup_suggestion")
    if suggestion in config.MOSCOW_DISTRICTS:
        result["pickup_suggestion"] = suggestion
    identity = data.get("order_identity")
    if (isinstance(identity, str) and len(identity) == 64
            and all(char in "0123456789abcdef" for char in identity)):
        result["order_identity"] = identity
    return result


def create_work_order_candidate(
    user_id: int,
    work_type: str,
    image_sha256: str,
    parsed_data: Dict,
    telegram_message_id: int,
    created_at: str | None = None, *, consent_version: str | None = None,
    telegram_album_key: str | None = None,
) -> Dict | None:
    now = get_moscow_time()
    expires_at = (now + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    uploaded_at = created_at or now_text
    order_number = parsed_data.get("external_order_number")
    aggregator = parsed_data.get("aggregator")
    parsed_data = _safe_ocr_candidate(parsed_data)
    parsed_data.pop("order_identity", None)
    if observation := parsed_data["courier_demand"]:
        observation.update(district=None, district_source=None)
    if config.OCR_ORDER_ID_KEY and order_number and aggregator == "yandex_pro":
        key = json.dumps([user_id, work_type, aggregator, order_number.casefold()])
        parsed_data["order_identity"] = hmac.new(
            config.OCR_ORDER_ID_KEY.encode(), key.encode(), hashlib.sha256
        ).hexdigest()
    duplicate = find_work_order_duplicate(user_id, parsed_data, image_sha256)
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if consent_version is not None and not _ocr_consent_current(conn, user_id, consent_version):
                return None
            conn.execute(
                "DELETE FROM work_order_candidates WHERE user_id = ? AND status <> 'confirmed' AND expires_at < ?",
                (user_id, now_text),
            )
            if telegram_album_key is not None:
                existing = conn.execute(
                    "SELECT id FROM work_order_candidates WHERE user_id = ? AND telegram_album_key = ?",
                    (user_id, telegram_album_key),
                ).fetchone()
                if existing:
                    return {"candidate_id": existing[0], "album_already_received": True}
            cursor = conn.execute(
                """
                INSERT INTO work_order_candidates (
                    user_id, work_type, image_sha256, parsed_data,
                    status, telegram_message_id, possible_duplicate,
                    created_at, expires_at, telegram_album_key
                )
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    work_type,
                    image_sha256,
                    json.dumps(parsed_data, ensure_ascii=False),
                    telegram_message_id,
                    int(bool(duplicate)),
                    uploaded_at,
                    expires_at,
                    telegram_album_key,
                ),
            )
    return {
        "candidate_id": cursor.lastrowid,
        "possible_duplicate": bool(duplicate),
        "expires_at": expires_at,
    }


def find_work_order_duplicate(
    user_id: int,
    parsed_data: Dict,
    image_sha256: str,
) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM work_orders
            WHERE user_id = ? AND image_sha256 = ? AND verification_status = 'confirmed'
            """,
            (user_id, image_sha256),
        ).fetchone()
        if row:
            return dict(row)

    return None


def purge_expired_ocr_drafts() -> None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute(
            "DELETE FROM work_order_candidates WHERE status <> 'confirmed' AND expires_at < ?",
            (config.moscow_time_str(),),
        )


def get_work_order_candidate(candidate_id: int, user_id: int) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM work_order_candidates
            WHERE id = ? AND user_id = ? AND status = 'pending'
              AND expires_at >= ?
            """,
            (candidate_id, user_id, get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()
    return dict(row) if row else None


def confirm_work_order_candidate(
    candidate_id: int, user_id: int, *, confirmed_completed: bool = False,
    expected_revision: int | None = None, reviewed_matches: tuple = (),
    consent_version: str | None = None,
) -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        if consent_version is not None and not _ocr_consent_current(conn, user_id, consent_version):
            return {"saved": False, "reason": "consent_revoked"}
        candidate = conn.execute(
            "SELECT * FROM work_order_candidates WHERE id = ? AND user_id = ?",
            (candidate_id, user_id),
        ).fetchone()
        if candidate is None or not conn.execute(
            "SELECT 1 FROM users WHERE user_id = ? AND is_active = 1", (user_id,),
        ).fetchone():
            return {"saved": False, "reason": "candidate_not_found"}
        order_id = candidate["order_id"]
        if not order_id:
            if expected_revision is not None and candidate["revision"] != expected_revision:
                return {"saved": False, "reason": "stale_revision"}
            if expected_revision is None and candidate["revision"] != 0:
                return {"saved": False, "reason": "stale_revision"}
            order_id, reason = _insert_confirmed_order(conn, candidate, confirmed_completed, reviewed_matches)
            if order_id is None:
                return {"saved": False, **(reason if isinstance(reason, dict) else {"reason": reason})}

    process_order_xp(order_id)
    order = get_work_order(user_id, order_id)
    if order is None:
        return {"saved": False, "reason": "original_cancelled"}
    return {"saved": True, "order_id": order_id, "order": order}


ORDER_EDIT_FIELDS = (
    "gross_payment_amount_kopeks", "cash_cost_kopeks", "distance_km",
    "entered_work_date", "started_at", "completed_at",
)
ORDER_HISTORY_FIELDS = (*ORDER_EDIT_FIELDS, "work_date", "accounting_mode", "linked_shift_id",
                        "verification_status", "courier_demand", "pickup_district", "pickup_district_source")


def _similar_order_matches(conn, user_id, work_type, details, work_date, exclude_id=0):
    """Only compare orders with independently known dates; vague matches are advisory."""
    timestamp = details.get("completed_at") or details.get("started_at")
    if not (timestamp or details.get("entered_work_date")):
        return []
    rows = conn.execute(
        """
        SELECT id, source, work_date, gross_payment_amount_kopeks, distance_km, started_at, completed_at
        FROM work_orders
        WHERE user_id = ? AND work_type = ? AND work_date = ? AND id <> ?
          AND verification_status = 'confirmed' AND gross_payment_amount_kopeks = ?
          AND (entered_work_date IS NOT NULL OR started_at IS NOT NULL OR completed_at IS NOT NULL)
          AND (
            ABS((julianday(COALESCE(completed_at, started_at)) - julianday(?)) * 1440) <= 15.001
            OR ABS(distance_km - ?) <= 0.15
            OR (? IS NOT NULL AND ? IS NULL AND ? IS NULL)
          )
        ORDER BY id DESC
        """,
        (user_id, work_type, work_date, exclude_id, details.get("gross_payment_amount_kopeks"),
         timestamp, details.get("distance_km"), details.get("entered_work_date"),
         timestamp, details.get("distance_km")),
    ).fetchall()
    return [dict(row) for row in rows]


def _order_edits(details):
    return {key: details.get(key) for key in ORDER_EDIT_FIELDS}


def _order_history(conn, before, after, action):
    def snapshot(row):
        values = {key: row[key] for key in ORDER_HISTORY_FIELDS}
        if values["courier_demand"]:
            values["courier_demand"] = courier_bonus.safe_observation(_ocr_json_object(values["courier_demand"]))
        return json.dumps(values, ensure_ascii=False)
    conn.execute(
        """INSERT INTO work_order_history
           (order_id, revision, user_id, action, changed_at, before_data, after_data)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (after["id"], after["revision"], after["user_id"], action,
         datetime.now(timezone.utc).isoformat(), snapshot(before), snapshot(after)),
    )


def list_order_history(user_id, order_id):
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT revision, action, changed_at, before_data, after_data
               FROM work_order_history WHERE user_id = ? AND order_id = ?
               ORDER BY revision DESC""", (user_id, order_id),
        ).fetchall()
    return [_public_order_history(row) for row in rows]


def _public_order_history(row):
    result = dict(row)
    for key in ("before_data", "after_data"):
        data = _ocr_json_object(result[key])
        snapshot = {field: data[field] for field in ORDER_HISTORY_FIELDS if field in data}
        if "courier_demand" in snapshot:
            snapshot["courier_demand"] = courier_bonus.safe_observation(snapshot["courier_demand"])
        result[key] = snapshot
    return result


def revise_work_order(user_id, order_id, expected_revision, details, reviewed_matches=()):
    """Apply an edit or cancel, together with its history and daily projections."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM work_orders WHERE user_id = ? AND id = ?", (user_id, order_id)
        ).fetchone()
        if row is None:
            return {"saved": False, "reason": "not_found"}
        if details is None and row["verification_status"] == "cancelled":
            return {"saved": True, "order": _public_work_order(row)}
        if row["verification_status"] != "confirmed" or row["revision"] != expected_revision:
            return {"saved": False, "reason": "stale_revision"}

        if details is None:
            conn.execute(
                """UPDATE work_orders SET verification_status = 'cancelled', status = 'cancelled',
                   xp_pending = 0, revision = revision + 1 WHERE id = ?""", (order_id,)
            )
            conn.execute(
                "DELETE FROM product_events WHERE user_id = ? AND event_type = 'order_confirmed' AND event_id = ?",
                (user_id, str(order_id)),
            )
            changed_date = row["work_date"]
            action = "cancelled"
        else:
            work_date = _order_work_date(details, row["registered_at"])
            demand = row["courier_demand"]
            if demand:
                demand = json.dumps(courier_bonus.recalculate(courier_bonus.safe_observation(_ocr_json_object(demand)) or {}, details), ensure_ascii=False)
            district, district_source = row["pickup_district"], row["pickup_district_source"]
            context = details.get("demand_context", {})
            if "district" in context and row["work_type"] == "courier" and row["source"] == "telegram_screenshot":
                chosen = context["district"]
                if chosen != _public_work_order(row)["pickup_district"]:
                    district = chosen if chosen in config.MOSCOW_DISTRICTS else None
                    district_source = courier_bonus.PICKUP_SOURCE if district else None
            if (demand == row["courier_demand"] and district == row["pickup_district"]
                    and all(row[key] == details[key] for key in ORDER_EDIT_FIELDS)):
                return {"saved": True, "order": _public_work_order(row)}
            identity_fields = ("gross_payment_amount_kopeks", "started_at", "completed_at",
                               "entered_work_date", "distance_km")
            if any(row[key] != details[key] for key in identity_fields):
                matches = _similar_order_matches(conn, user_id, row["work_type"], details, work_date, order_id)
                if any(match["id"] not in reviewed_matches for match in matches):
                    return {"saved": False, "reason": "possible_duplicate", "matches": matches}
            changed_date = work_date
            action = "edited"
            account_date_changed = int(work_date != row["work_date"])
            conn.execute(
                """
                UPDATE work_orders SET gross_payment_amount_kopeks = ?, cash_cost_kopeks = ?,
                    distance_km = ?, entered_work_date = ?, started_at = ?, completed_at = ?,
                    work_date = ?, duration_minutes = ?, courier_demand = ?, pickup_district = ?,
                    pickup_district_source = ?, revision = revision + 1,
                    accounting_mode = CASE WHEN ? THEN NULL ELSE accounting_mode END,
                    linked_shift_id = CASE WHEN ? THEN NULL ELSE linked_shift_id END
                WHERE id = ?
                """,
                (*[details[key] for key in ORDER_EDIT_FIELDS], work_date, _order_duration_minutes(details),
                 demand, district, district_source, account_date_changed, account_date_changed, order_id),
            )
        updated = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        _order_history(conn, row, updated, action)
        for day in {row["work_date"], changed_date} - {None, ""}:
            _sync_screenshot_order_shift(conn, user_id, row["work_type"], day)
    return {"saved": True, "order": get_work_order(user_id, order_id) or _public_work_order(updated)}


def save_manual_work_order(user_id, work_type, request_key, details, reviewed_matches=(), *, chat_ocr=False, observation=None, pickup_district=None, manual_pickup=False):
    # The HTTP manual entry endpoint cannot supply these keyword-only arguments.
    # Trusted bot callback attaches only a user-confirmed allowlisted observation.
    demand = None
    if chat_ocr and work_type == "courier" and observation:
        valid = courier_bonus.safe_observation(observation)
        if valid:
            calculated = courier_bonus.recalculate(valid, details)
            if calculated.get("status") == "valid" and calculated.get("demand_pp") is not None:
                demand = json.dumps(calculated, ensure_ascii=False)
    if not (chat_ocr and work_type == "courier" and pickup_district in config.MOSCOW_DISTRICTS):
        pickup_district = None
    pickup_source = courier_bonus.OCR_PICKUP_SOURCE if pickup_district else None
    if manual_pickup and pickup_district:
        pickup_source = courier_bonus.PICKUP_SOURCE
    source = "telegram_screenshot" if chat_ocr else "manual"
    now = config.moscow_time_str()
    work_date = _order_work_date(details, now)
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM work_orders WHERE user_id = ? AND manual_request_key = ?",
            (user_id, request_key),
        ).fetchone()
        if old:
            order_id = old["id"]
            if old["verification_status"] != "confirmed":
                return {"saved": False, "reason": "original_cancelled"}
        else:
            if not conn.execute("SELECT 1 FROM users WHERE user_id = ? AND is_active = 1", (user_id,)).fetchone():
                return {"saved": False, "reason": "not_found"}
            matches = _similar_order_matches(conn, user_id, work_type, details, work_date)
            if any(match["id"] not in reviewed_matches for match in matches):
                return {"saved": False, "reason": "possible_duplicate", "matches": matches}
            order_id = conn.execute(
                """
                INSERT INTO work_orders (
                    user_id, work_type, source, status, verification_status, manual_request_key,
                    registered_at, work_date, duration_minutes, xp_pending, gross_payment_amount_kopeks,
                    cash_cost_kopeks, distance_km, entered_work_date, started_at, completed_at, courier_demand,
                    pickup_district, pickup_district_source
                ) VALUES (?, ?, ?, 'completed', 'confirmed', ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, work_type, source, request_key, now, work_date, _order_duration_minutes(details),
                 *[details[key] for key in ORDER_EDIT_FIELDS], demand, pickup_district, pickup_source),
            ).lastrowid
            _record_product_event(conn, user_id, "order_confirmed", str(order_id))
            _sync_screenshot_order_shift(conn, user_id, work_type, work_date)
    process_order_xp(order_id)
    order = get_work_order(user_id, order_id)
    return {"saved": True, "order": order} if order else {"saved": False, "reason": "original_cancelled"}


def order_candidate_for_review(user_id, candidate_id):
    candidate = get_work_order_candidate(candidate_id, user_id)
    if candidate is None:
        return None
    parsed = _safe_ocr_candidate(_ocr_json_object(candidate["parsed_data"]))
    return {"id": candidate_id, "work_type": candidate["work_type"], "revision": candidate["revision"],
            "work_date": _order_work_date(parsed, candidate["created_at"]),
            "courier_demand": parsed.get("courier_demand"),
            "pickup_suggestion": parsed.get("pickup_suggestion"), **_order_edits(parsed)}


def update_order_candidate(user_id, candidate_id, revision, details):
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT parsed_data FROM work_order_candidates WHERE user_id = ? AND id = ?
               AND status = 'pending' AND expires_at >= ? AND revision = ?""",
            (user_id, candidate_id, config.moscow_time_str(), revision),
        ).fetchone()
        if row is None:
            return False
        data = _safe_ocr_candidate(_ocr_json_object(row[0]))
        if data.get("courier_demand"):
            demand = courier_bonus.recalculate(data["courier_demand"], details)
            context = details.get("demand_context", {})
            if data.get("pickup_suggestion") and context.get("district") == data["pickup_suggestion"]:
                demand["district_source"] = courier_bonus.OCR_PICKUP_SOURCE
            data["courier_demand"] = demand
        data.update({key: details[key] for key in ORDER_EDIT_FIELDS})
        conn.execute(
            """UPDATE work_order_candidates SET parsed_data = ?, revision = revision + 1
               WHERE id = ?""", (json.dumps(data, ensure_ascii=False), candidate_id),
        )
        return True


def own_order_history(user_id: int, expected: str | None = None) -> dict | None:
    """Preview or clear all directions for one authenticated owner."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if expected is not None else "BEGIN")
        orders = conn.execute(
            "SELECT COUNT(*), MAX(id), SUM(revision) FROM work_orders WHERE user_id=?", (user_id,)
        ).fetchone()
        drafts = conn.execute(
            "SELECT COUNT(*), MAX(id), SUM(status='pending'), SUM(revision) FROM work_order_candidates WHERE user_id=?",
            (user_id,),
        ).fetchone()
        shifts = conn.execute(
            "SELECT COUNT(*), MAX(id) FROM work_shifts WHERE user_id=? AND source='screenshot_orders'",
            (user_id,),
        ).fetchone()
        version = hashlib.sha256(json.dumps([user_id, orders, drafts, shifts]).encode()).hexdigest()
        if expected is None:
            return {"orders": orders[0], "drafts": drafts[2] or 0, "version": version}
        if version != expected:
            return None
        conn.execute("""DELETE FROM work_shift_edit_log WHERE user_id=? AND shift_id IN
            (SELECT id FROM work_shifts WHERE user_id=? AND source='screenshot_orders')""",
            (user_id, user_id))
        conn.execute("DELETE FROM product_events WHERE user_id=? AND event_type='order_confirmed'", (user_id,))
        conn.execute("DELETE FROM work_order_history WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM work_order_candidates WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM work_orders WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM work_shifts WHERE user_id=? AND source='screenshot_orders'", (user_id,))
        return {"deleted": orders[0]}


def process_order_xp(order_id: int | None = None) -> None:
    """Retry committed order awards using idempotent event keys."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        pending = conn.execute(
            """SELECT id, user_id, work_type, registered_at FROM work_orders
               WHERE xp_pending = 1 AND (? IS NULL OR id = ?)""",
            (order_id, order_id),
        ).fetchall()
    for saved_id, user_id, work_type, timestamp in pending:
        # Keep earned XP, but do not award the same volume again after a reset.
        # No retained photo fingerprints or order details are needed.
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            skipped = conn.execute("""
                UPDATE work_orders SET xp_pending=0 WHERE id=? AND user_id=? AND xp_pending=1
                AND NOT EXISTS (SELECT 1 FROM xp_events WHERE user_id=work_orders.user_id
                                AND event_key='work_order:' || work_orders.id)
                AND (SELECT COUNT(*) FROM work_orders WHERE user_id=? AND id<=?) <=
                    (SELECT COUNT(*) FROM xp_events WHERE user_id=? AND event_key GLOB 'work_order:*')
                """, (saved_id, user_id, user_id, saved_id, user_id)).rowcount
        if skipped:
            continue
        event_key = f"work_order:{saved_id}"
        event_time = datetime.fromisoformat(timestamp)
        award_gamification_xp(user_id, "shift_report", event_key, work_type, event_time)
        update_gamification_task(user_id, "shift_report", work_type, event_key, event_time)
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute("UPDATE work_orders SET xp_pending = 0 WHERE id = ?", (saved_id,))


def _insert_confirmed_order(conn, candidate, confirmed_completed, reviewed_matches):
    user_id = candidate["user_id"]
    candidate_id = candidate["id"]
    if candidate["status"] != "pending" or candidate["expires_at"] < config.moscow_time_str():
        return None, "candidate_not_found"
    parsed = _safe_ocr_candidate(_ocr_json_object(candidate["parsed_data"]))
    gross = parsed.get("gross_payment_amount_kopeks")
    if gross is None or gross <= 0:
        return None, "missing_payment"
    if parsed.get("status") == "cancelled" or (
        parsed.get("status") != "completed" and not confirmed_completed
    ):
        return None, "completion_required"
    existing = conn.execute(
        """SELECT id, verification_status FROM work_orders WHERE user_id = ?
           AND (image_sha256 = ? OR telegram_message_id = ? OR order_identity = ?) ORDER BY id LIMIT 1""",
        (user_id, candidate["image_sha256"], candidate["telegram_message_id"], parsed.get("order_identity")),
    ).fetchone()
    if existing:
        if existing["verification_status"] != "confirmed":
            return None, "original_cancelled"
        conn.execute(
            "UPDATE work_order_candidates SET status = 'confirmed', order_id = ?, parsed_data = '{}' WHERE id = ?",
            (existing[0], candidate_id),
        )
        return existing[0], None

    registered_at = candidate["created_at"]
    work_date = _order_work_date(parsed, registered_at)
    matches = _similar_order_matches(conn, user_id, candidate["work_type"], parsed, work_date)
    if any(match["id"] not in reviewed_matches for match in matches):
        return None, {"reason": "possible_duplicate", "matches": matches}
    duration_minutes = _order_duration_minutes(parsed)
    cursor = conn.execute(
        """
        INSERT INTO work_orders (
            user_id, work_type, external_order_number, status,
            origin_address, destination_address, distance_km, weight_kg,
            started_at, completed_at, gross_payment_amount_kopeks,
            base_cost_kopeks, paid_delivery_kopeks,
            base_level_bonus_percent, base_level_bonus_amount_kopeks,
            high_demand_bonus_percent, high_demand_bonus_amount_kopeks,
            other_bonus_amount_kopeks, unidentified_bonus_amount_kopeks,
            unidentified_bonus_percent, total_bonus_amount_kopeks,
            user_level_at_order,
            source, image_sha256, recognition_confidence,
            field_confidence, ocr_text, verification_status,
            registered_at, work_date, duration_minutes,
            possible_duplicate, candidate_id, telegram_message_id, order_identity, xp_pending,
            entered_work_date, cash_cost_kopeks, courier_demand
        )
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?,
            ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?
        )
        """,
        (
            user_id,
            candidate["work_type"],
            None,
            "completed",
            None,
            None,
            parsed.get("distance_km"),
            parsed.get("weight_kg"),
            parsed.get("started_at"),
            parsed.get("completed_at"),
            gross,
            parsed.get("base_cost_kopeks"),
            parsed.get("paid_delivery_kopeks"),
            parsed.get("base_level_bonus_percent"),
            parsed.get("base_level_bonus_amount_kopeks"),
            parsed.get("high_demand_bonus_percent"),
            parsed.get("high_demand_bonus_amount_kopeks"),
            parsed.get("other_bonus_amount_kopeks"),
            parsed.get("unidentified_bonus_amount_kopeks"),
            parsed.get("unidentified_bonus_percent"),
            parsed.get("total_bonus_amount_kopeks"),
            parsed.get("user_level_at_order"),
            "telegram_screenshot",
            candidate["image_sha256"],
            parsed.get("confidence"),
            json.dumps(parsed.get("field_confidence", {}), ensure_ascii=False),
            "",
            registered_at,
            work_date,
            duration_minutes,
            int(bool(candidate["possible_duplicate"])),
            candidate_id,
            candidate["telegram_message_id"],
            parsed.get("order_identity"),
            parsed.get("entered_work_date"),
            parsed.get("cash_cost_kopeks"),
            json.dumps(parsed["courier_demand"], ensure_ascii=False)
            if (parsed.get("courier_demand") or {}).get("rules_version") == 2 else None,
        ),
    )
    order_id = cursor.lastrowid
    _record_product_event(conn, user_id, "order_confirmed", str(order_id))
    _sync_screenshot_order_shift(
        conn,
        user_id,
        candidate["work_type"],
        work_date,
    )
    conn.execute(
        "UPDATE work_order_candidates SET status = 'confirmed', order_id = ?, parsed_data = '{}' WHERE id = ?",
        (order_id, candidate_id),
    )
    return order_id, None


def reconcile_work_order(
    user_id: int, order_id: int, mode: str, shift_id: int | None, expected_revision: int | None = None
) -> bool:
    if mode not in ("included", "additional") or (mode == "included") != (shift_id is not None):
        return False
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND user_id = ? AND verification_status = 'confirmed'",
            (order_id, user_id),
        ).fetchone()
        if not row or (expected_revision is not None and row["revision"] != expected_revision):
            return False
        if (row["accounting_mode"], row["linked_shift_id"]) == (mode, shift_id):
            return True
        cursor = conn.execute(
            """
            UPDATE work_orders AS o SET accounting_mode = ?, linked_shift_id = ?, revision = revision + 1
            WHERE o.id = ? AND (? IS NULL OR EXISTS (
                SELECT 1 FROM work_shifts s WHERE s.id = ? AND s.user_id = o.user_id
                  AND s.work_type = o.work_type AND s.source <> 'screenshot_orders'
            ))
            """,
            (mode, shift_id, order_id, shift_id, shift_id),
        )
        if cursor.rowcount != 1:
            return False
        updated = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        _order_history(conn, row, updated, "reconciled")
        return True


def set_work_order_cash_cost(user_id: int, order_id: int, cost: int | None) -> bool:
    if cost is not None and (type(cost) is not int or not 0 <= cost <= 100_000_000):
        return False
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND user_id = ? AND verification_status = 'confirmed'",
            (order_id, user_id),
        ).fetchone()
        if not row:
            return False
        if row["cash_cost_kopeks"] == cost:
            return True
        conn.execute(
            "UPDATE work_orders SET cash_cost_kopeks = ?, revision = revision + 1 WHERE id = ?",
            (cost, order_id),
        )
        updated = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        _order_history(conn, row, updated, "edited")
        return True


def order_reconciliation_shifts(user_id: int, order_id: int) -> list[dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT id, gross_income, substr({SHIFT_PERIOD_SQL}, 1, 10) AS work_date
            FROM work_shifts
            WHERE user_id = ? AND source <> 'screenshot_orders'
              AND work_type = (SELECT work_type FROM work_orders WHERE id = ? AND user_id = ?)
            ORDER BY {SHIFT_PERIOD_SQL} DESC, id DESC LIMIT 30
            """,
            (user_id, order_id, user_id),
        ).fetchall()
    return [dict(row) for row in rows]


def _public_work_order(row) -> dict:
    result = dict(row)
    for field in ("ocr_text", "external_order_number", "origin_address",
                  "destination_address", "image_sha256", "telegram_message_id", "candidate_id",
                  "order_identity", "xp_pending"):
        result.pop(field, None)
    result.pop("manual_request_key", None)
    result["courier_demand"] = courier_bonus.safe_observation(
        _ocr_json_object(result.get("courier_demand")))
    observation = result["courier_demand"] or {}
    if result.get("pickup_district") not in config.MOSCOW_DISTRICTS:
        result["pickup_district"] = observation.get("district")
        result["pickup_district_source"] = observation.get("district_source")
    result["field_confidence"] = json.dumps(
        _ocr_confidence(_ocr_json_object(result.get("field_confidence"))), ensure_ascii=False)
    result["work_date_source"] = (
        "entered" if result.get("entered_work_date")
        else "recognized" if result.get("started_at") or result.get("completed_at") else "upload"
    )
    return result


def cancel_work_order_candidate(
    candidate_id: int, user_id: int, expected_revision: int | None = None
) -> bool:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        cursor = conn.execute(
            """
            UPDATE work_order_candidates
            SET status = 'cancelled', parsed_data = '{}'
            WHERE id = ? AND user_id = ? AND status = 'pending'
              AND (? IS NULL OR revision = ?)
            """,
            (candidate_id, user_id, expected_revision, expected_revision),
        )
        return cursor.rowcount == 1


def get_work_order(user_id: int, order_id: int) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM financial_orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone()
    return _public_work_order(row) if row else None


def get_work_orders(
    user_id: int, work_type: str | None = None, limit: int = 100, *, include_cancelled: bool = False,
    work_dates: tuple[str, str] | None = None, review_only: bool = False,
) -> List[Dict]:
    limit = max(1, min(500, int(limit)))
    params: list[object] = [user_id, include_cancelled]
    work_filter = ""
    if work_type in {"taxi", "courier"}:
        work_filter = "AND o.work_type = ?"
        params.append(work_type)
    # Filter before LIMIT so a busy month cannot hide orders that block today's net.
    if work_dates:
        work_filter += " AND o.work_date BETWEEN ? AND ?"
        params.extend(work_dates)
    if review_only:
        work_filter += """ AND o.verification_status = 'confirmed'
            AND (f.accounting_status = 'needs_reconciliation'
                OR (f.accounting_status = 'counted' AND o.cash_cost_kopeks IS NULL))"""
    params.append(limit)
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT o.*, f.accounting_status FROM work_orders o
            LEFT JOIN financial_orders f ON f.id = o.id
            WHERE o.user_id = ? AND (o.verification_status = 'confirmed'
                                    OR (? AND o.verification_status = 'cancelled'))
            {work_filter}
            ORDER BY COALESCE(o.completed_at, o.registered_at) DESC, o.id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
    return [_public_work_order(row) for row in rows]


def get_work_orders_summary(
    user_id: int,
    work_type: str | None = None,
    since: datetime | None = None,
) -> Dict:
    params: list[object] = [user_id]
    work_filter = ""
    if work_type in {"taxi", "courier"}:
        work_filter = "AND work_type = ?"
        params.append(work_type)
    if since is not None:
        work_filter += " AND (work_date || ' 00:00:00') >= ?"
        params.append(since.strftime("%Y-%m-%d %H:%M:%S"))
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS order_count,
                COALESCE(SUM(gross_payment_amount_kopeks), 0) AS gross_kopeks,
                COALESCE(SUM(base_level_bonus_amount_kopeks), 0) AS base_bonus_kopeks,
                COALESCE(SUM(high_demand_bonus_amount_kopeks), 0) AS high_demand_bonus_kopeks,
                COALESCE(SUM(unidentified_bonus_amount_kopeks), 0) AS unidentified_bonus_kopeks,
                COALESCE(SUM(total_bonus_amount_kopeks), 0) AS total_bonus_kopeks,
                COALESCE(SUM(paid_delivery_kopeks), 0) AS paid_delivery_kopeks,
                COALESCE(SUM(distance_km), 0) AS distance_km
            FROM work_orders
            WHERE user_id = ? AND verification_status = 'confirmed'
            {work_filter}
            """,
            tuple(params),
        ).fetchone()
    count = int(row[0])
    gross = int(row[1])
    distance = float(row[7])
    return {
        "order_count": count,
        "gross_payment_kopeks": gross,
        "average_payment_kopeks": round(gross / count) if count else 0,
        "base_bonus_kopeks": int(row[2]),
        "high_demand_bonus_kopeks": int(row[3]),
        "unidentified_bonus_kopeks": int(row[4]),
        "total_bonus_kopeks": int(row[5]),
        "paid_delivery_kopeks": int(row[6]),
        "distance_km": round(distance, 3),
        "income_per_km_kopeks": round(gross / distance) if distance > 0 else 0,
    }


SHIFT_EXPENSES = (
    "fuel_cost", "commission_cost", "maintenance_cost", "other_cost", "rental_cost",
    "insurance_cost", "tax_cost", "depreciation_cost", "charging_cost", "connectivity_cost",
)
SHIFT_INSERT_FIELDS = (
    "user_id", "work_type", "district", "gross_income", "tips", *SHIFT_EXPENSES,
    "hours_worked", "distance_km", "orders_count", "orders_count_known", "started_at",
    "work_date", "vehicle_type", "timestamp", "active_source_id", "request_key", "cash_expenses_known",
)


def _insert_completed_shift(conn, record):
    columns = ", ".join(SHIFT_INSERT_FIELDS)
    placeholders = ", ".join("?" for _ in SHIFT_INSERT_FIELDS)
    shift_id = conn.execute(
        f"INSERT INTO work_shifts ({columns}) VALUES ({placeholders})",
        tuple(record.get(key) for key in SHIFT_INSERT_FIELDS),
    ).lastrowid
    _record_product_event(conn, record["user_id"], "shift_saved", str(shift_id))
    return shift_id


def _reward_completed_shift(user_id, shift_id):
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        shift = conn.execute(
            "SELECT * FROM work_shifts WHERE user_id = ? AND id = ?", (user_id, shift_id)
        ).fetchone()
        if shift is None:
            return
        work_type = shift["work_type"]
        first_id = conn.execute(
            """SELECT MIN(id) FROM work_shifts WHERE user_id = ? AND work_type = ?
               AND source <> 'screenshot_orders'""", (user_id, work_type),
        ).fetchone()[0]
    now = datetime.fromisoformat(shift["timestamp"])
    if shift_id == first_id:
        award_gamification_xp(user_id, "first_shift", f"first_shift:{user_id}:{work_type}", work_type, now)
    event = f"shift_report:{shift_id}"
    award_gamification_xp(user_id, "shift_report", event, work_type, now)
    update_gamification_task(user_id, "shift_report", work_type, event, now)
    if sum(shift[key] for key in SHIFT_EXPENSES) > 0:
        event = f"expense_added:{shift_id}"
        award_gamification_xp(user_id, "expense_added", event, work_type, now)
        update_gamification_task(user_id, "expense_added", work_type, event, now)
    if work_type == "courier" and shift["orders_count_known"]:
        update_gamification_task(user_id, "courier_shift_report", work_type,
                                 f"courier_shift_report:{shift_id}", now)


def add_work_shift(
    user_id: int,
    work_type: str,
    district: str | None,
    gross_income: float,
    tips: float,
    fuel_cost: float,
    commission_cost: float,
    maintenance_cost: float,
    other_cost: float,
    hours_worked: float,
    rental_cost: float = 0,
    insurance_cost: float = 0,
    tax_cost: float = 0,
    depreciation_cost: float = 0,
    charging_cost: float = 0,
    connectivity_cost: float = 0,
    distance_km: float = 0,
    orders_count: int = 0,
    orders_count_known: bool = False,
    started_at: str | None = None,
    vehicle_type: str = "",
    work_date: str | None = None,
    request_key: str | None = None,
    cash_expenses_known: bool | None = None,
) -> int:
    """Save one completed shift and reuse the receipt on repeated requests."""
    now = get_moscow_time()
    record = {
        "user_id": user_id, "work_type": work_type, "district": district,
        "gross_income": gross_income, "tips": tips, "fuel_cost": fuel_cost,
        "commission_cost": commission_cost, "maintenance_cost": maintenance_cost,
        "other_cost": other_cost, "rental_cost": rental_cost, "insurance_cost": insurance_cost,
        "tax_cost": tax_cost, "depreciation_cost": depreciation_cost,
        "charging_cost": charging_cost, "connectivity_cost": connectivity_cost,
        "hours_worked": hours_worked, "distance_km": distance_km, "orders_count": orders_count,
        "orders_count_known": int(orders_count_known), "started_at": started_at,
        "work_date": work_date or (started_at[:10] if started_at else now.date().isoformat()),
        "vehicle_type": vehicle_type, "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "request_key": request_key, "cash_expenses_known": cash_expenses_known,
    }
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM work_shifts WHERE user_id = ? AND request_key = ?", (user_id, request_key)
        ).fetchone() if request_key else None
        shift_id = existing[0] if existing else _insert_completed_shift(conn, record)
    _reward_completed_shift(user_id, shift_id)
    return shift_id


def start_active_work_shift(
    user_id: int,
    work_type: str,
    district: str | None = None,
) -> Dict:
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    now = get_moscow_time()
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT * FROM active_work_shifts
            WHERE user_id = ? AND work_type = ? AND status IN ('active', 'paused')
            """,
            (user_id, work_type),
        ).fetchone()
        if existing:
            conn.rollback()
            return dict(existing)
        profile = conn.execute(
            """
            SELECT vehicle_type FROM driver_profiles
            WHERE user_id = ? AND work_type = ?
            """,
            (user_id, work_type),
        ).fetchone()
        cursor = conn.execute(
            """
            INSERT INTO active_work_shifts (
                user_id, work_type, district, status, started_at,
                paused_at, paused_seconds, vehicle_type, created_at, updated_at
            )
            VALUES (?, ?, ?, 'active', ?, NULL, 0, ?, ?, ?)
            """,
            (
                user_id,
                work_type,
                district,
                now_text,
                profile["vehicle_type"] if profile else "",
                now_text,
                now_text,
            ),
        )
        shift_id = cursor.lastrowid
        conn.commit()
        row = conn.execute(
            "SELECT * FROM active_work_shifts WHERE id = ?",
            (shift_id,),
        ).fetchone()
    return dict(row)


def get_active_work_shift(user_id: int, work_type: str) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM active_work_shifts
            WHERE user_id = ? AND work_type = ? AND status IN ('active', 'paused')
            """,
            (user_id, work_type),
        ).fetchone()
    return dict(row) if row else None


def set_active_work_shift_status(
    user_id: int,
    shift_id: int,
    status: str,
) -> Dict | None:
    if status not in {"paused", "active"}:
        raise ValueError("Unsupported active shift status")
    now = get_moscow_time()
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        shift = conn.execute(
            """
            SELECT * FROM active_work_shifts
            WHERE id = ? AND user_id = ? AND status IN ('active', 'paused')
            """,
            (shift_id, user_id),
        ).fetchone()
        if not shift:
            conn.rollback()
            return None
        paused_seconds = int(shift["paused_seconds"])
        paused_at = shift["paused_at"]
        if status == "paused":
            if shift["status"] == "paused":
                conn.commit()
                return dict(shift)
            conn.execute(
                """
                UPDATE active_work_shifts
                SET status = 'paused', paused_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (now_text, now_text, shift_id, user_id),
            )
        else:
            if shift["status"] == "active":
                conn.commit()
                return dict(shift)
            if paused_at:
                paused_seconds += max(
                    0,
                    int((now - datetime.strptime(paused_at, "%Y-%m-%d %H:%M:%S")).total_seconds()),
                )
            conn.execute(
                """
                UPDATE active_work_shifts
                SET status = 'active', paused_at = NULL,
                    paused_seconds = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (paused_seconds, now_text, shift_id, user_id),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM active_work_shifts WHERE id = ?",
            (shift_id,),
        ).fetchone()
    return dict(row)


def complete_active_work_shift(user_id: int, shift_id: int, payload: Dict) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        completed = conn.execute(
            "SELECT * FROM work_shifts WHERE active_source_id = ? AND user_id = ?", (shift_id, user_id)
        ).fetchone()
        if completed is not None:
            receipt = dict(completed)
        else:
            shift = conn.execute(
                "SELECT * FROM active_work_shifts WHERE id = ? AND user_id = ?", (shift_id, user_id)
            ).fetchone()
            if shift is None:
                return None
            now = get_moscow_time()
            started = datetime.fromisoformat(shift["started_at"])
            paused_seconds = shift["paused_seconds"]
            if shift["status"] == "paused" and shift["paused_at"]:
                paused_seconds += max(0, int((now - datetime.fromisoformat(shift["paused_at"])).total_seconds()))
            elapsed_seconds = max(0, int((now - started).total_seconds()) - paused_seconds)
            receipt = {
                **{key: float(payload.get(key, 0)) for key in ("gross_income", "tips", *SHIFT_EXPENSES, "distance_km")},
                "user_id": user_id, "work_type": shift["work_type"], "district": shift["district"],
                "hours_worked": round(elapsed_seconds / 3600, 2), "orders_count": int(payload.get("orders_count", 0)),
                "orders_count_known": int(payload.get("orders_count_known", False)),
                "cash_expenses_known": payload.get("cash_expenses_known"),
                "started_at": shift["started_at"], "vehicle_type": shift["vehicle_type"],
                "work_date": payload.get("work_date") or shift["started_at"][:10],
                "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"), "active_source_id": shift_id,
            }
            receipt["id"] = _insert_completed_shift(conn, receipt)
            conn.execute("DELETE FROM active_work_shifts WHERE id = ? AND user_id = ?", (shift_id, user_id))
    _reward_completed_shift(user_id, receipt["id"])
    return {
        "completed_shift_id": receipt["id"], "work_type": receipt["work_type"],
        "started_at": receipt["started_at"], "ended_at": receipt["timestamp"],
        "hours_worked": receipt["hours_worked"],
    }


def get_work_shift(user_id: int, shift_id: int) -> Dict | None:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM work_shifts WHERE id = ? AND user_id = ?",
            (shift_id, user_id),
        ).fetchone()
    return dict(row) if row else None


def update_work_shift(
    user_id: int,
    shift_id: int,
    payload: Dict,
    reason: str = "",
) -> Dict | None:
    allowed_fields = {
        "district", "gross_income", "tips", "fuel_cost", "commission_cost",
        "maintenance_cost", "other_cost", "rental_cost", "insurance_cost",
        "tax_cost", "depreciation_cost", "charging_cost", "connectivity_cost",
        "hours_worked", "distance_km", "orders_count", "orders_count_known", "cash_expenses_known",
        "started_at", "work_date", "vehicle_type",
    }
    old = get_work_shift(user_id, shift_id)
    if not old:
        return None
    changes = {
        field: payload[field]
        for field in allowed_fields
        if field in payload and payload[field] != old.get(field)
    }
    if not changes:
        return old
    old_expenses = sum(
        float(old.get(field) or 0)
        for field in (
            "fuel_cost", "commission_cost", "maintenance_cost", "other_cost",
            "rental_cost", "insurance_cost", "tax_cost", "depreciation_cost",
            "charging_cost", "connectivity_cost",
        )
    )
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    set_clause = ", ".join(f"{field} = ?" for field in changes)
    values = list(changes.values())
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"UPDATE work_shifts SET {set_clause} WHERE id = ? AND user_id = ?",
            (*values, shift_id, user_id),
        )
        conn.execute(
            """
            INSERT INTO work_shift_edit_log (
                shift_id, user_id, old_values, new_values, changed_at, reason
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                shift_id,
                user_id,
                json.dumps(
                    {field: old.get(field) for field in changes},
                    ensure_ascii=False,
                ),
                json.dumps(changes, ensure_ascii=False),
                now,
                reason,
            ),
        )
        conn.commit()
    updated = get_work_shift(user_id, shift_id)
    new_expenses = sum(
        float(updated.get(field) or 0)
        for field in (
            "fuel_cost", "commission_cost", "maintenance_cost", "other_cost",
            "rental_cost", "insurance_cost", "tax_cost", "depreciation_cost",
            "charging_cost", "connectivity_cost",
        )
    )
    if old_expenses <= 0 < new_expenses:
        award_gamification_xp(
            user_id,
            "expense_added",
            f"expense_added:{shift_id}",
            updated["work_type"],
        )
        update_gamification_task(
            user_id,
            "expense_added",
            updated["work_type"],
            f"expense_added:{shift_id}",
        )
    return updated


def _compare_weekly_shifts(rows, pending_dates, vehicle, preferred_district, last_week, today):
    """Compare two completed seven-day periods for one district and transport."""
    groups = {}
    valid_districts = set(config.MOSCOW_DISTRICTS)
    if vehicle:
        for row in rows:
            district = row["district"]
            if (
                row["day"] >= today or row["day"] in pending_dates
                or row["source"] == "screenshot_orders" or row["vehicle_type"] != vehicle
                or district not in valid_districts or row["cash_expenses_known"] != 1
                or not (row["hours_worked"] > 0 and isfinite(row["hours_worked"]))
                or not isfinite(row["gross"] - row["expenses"])
            ):
                continue
            current, previous = groups.setdefault(district, ([], []))
            period = current if row["day"] >= last_week else previous
            period.append(row)

    def coverage(period):
        return len({row["day"] for row in period})

    comparable = {
        district for district, periods in groups.items()
        if all(coverage(period) >= 2 for period in periods)
    }
    district = None
    if preferred_district in comparable:
        district = preferred_district
    elif groups:
        def rank(name):
            current, previous = groups[name]
            return (
                -min(coverage(current), coverage(previous)) if not comparable else 0,
                -len(current) - len(previous),
                name,
            )

        district = min(comparable or groups, key=rank)

    def summarize(period):
        hours = sum(row["hours_worked"] for row in period)
        net = sum(row["gross"] - row["expenses"] for row in period)
        return {
            "shifts": len(period),
            "hours": round(hours, 2) if period else None,
            "net_per_hour": round(net / hours, 2) if district in comparable else None,
        }

    current, previous = groups.get(district, ([], []))
    if not vehicle:
        status = "profile_transport_required"
    elif district in comparable:
        status = "comparable"
    else:
        status = "insufficient_data"
    return {
        "status": status, "district": district,
        "current_week": summarize(current), "previous_week": summarize(previous),
    }


def get_overview_insights(user_id: int, work_type: str, today: date) -> Dict:
    """Daily totals and comparable periods from closed records with explicit completeness."""
    week_start = today - timedelta(days=today.weekday())
    last_week = today - timedelta(days=7)
    two_weeks = today - timedelta(days=14)
    cash_cost = " + ".join(field for field in SHIFT_EXPENSES if field != "depreciation_cost")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        rows = conn.execute(
            f"""SELECT substr({SHIFT_PERIOD_SQL}, 1, 10) AS day, source, hours_worked,
                       district, vehicle_type, gross_income + tips AS gross, {cash_cost} AS expenses,
                       cash_expenses_known, orders_count, orders_count_known
                FROM financial_shifts WHERE user_id = ? AND work_type = ?
                  AND substr({SHIFT_PERIOD_SQL}, 1, 10) BETWEEN ? AND ?""",
            (user_id, work_type, two_weeks.isoformat(), today.isoformat()),
        ).fetchall()
        unresolved = conn.execute(
            """SELECT work_date AS day, COUNT(*) AS count FROM financial_orders
               WHERE user_id = ? AND work_type = ? AND accounting_status = 'needs_reconciliation'
                 AND work_date BETWEEN ? AND ? GROUP BY work_date""",
            (user_id, work_type, two_weeks.isoformat(), today.isoformat()),
        ).fetchall()
        profile = conn.execute(
            """SELECT p.weekly_income_goal, p.vehicle_type, prefs.district
               FROM driver_profiles p
               LEFT JOIN courier_planner_preferences prefs ON prefs.user_id = p.user_id
                 AND p.work_type = 'courier'
               WHERE p.user_id = ? AND p.work_type = ?""",
            (user_id, work_type),
        ).fetchone()

    def totals(items, pending):
        gross = round(sum(row["gross"] for row in items), 2) if items else None
        known = bool(items) and all(row["cash_expenses_known"] == 1 for row in items)
        expenses = round(sum(row["expenses"] for row in items), 2) if known else None
        return {
            "gross": gross, "expenses": expenses,
            "net": round(gross - expenses, 2) if known and not pending else None,
            "pending_orders": pending, "records": len(items),
            "unknown_order_costs": any(row["source"] == "screenshot_orders" and row["cash_expenses_known"] != 1 for row in items),
            "unknown_expense_records": sum(row["cash_expenses_known"] != 1 for row in items),
        }

    def closed_period(start, end):
        selected = [row for row in rows if start <= row["day"] < end and row["source"] != "screenshot_orders"]
        enough = bool(selected)
        hours = round(sum(row["hours_worked"] for row in selected), 2) if enough and all(
            row["hours_worked"] > 0 and isfinite(row["hours_worked"]) for row in selected
        ) else None
        orders = sum(row["orders_count"] for row in selected) if enough and all(
            row["orders_count_known"] == 1 for row in selected
        ) else None
        net_hour = None
        if hours and len(selected) >= 2 and all(row["cash_expenses_known"] == 1 for row in selected):
            net_hour = round(sum(row["gross"] - row["expenses"] for row in selected) / hours, 2)
        return {"shifts": len(selected), "hours": hours, "orders": orders, "net_per_hour": net_hour}

    now_text = today.isoformat()
    prev_text = last_week.isoformat()
    week_start_text = week_start.isoformat()
    pending_by_day = {row["day"]: row["count"] for row in unresolved}
    rows_by_day = {}
    for row in rows:
        rows_by_day.setdefault(row["day"], []).append(row)
    diary_target = 3

    def diary_week(start, end):
        earned_days = []
        for day, items in rows_by_day.items():
            if start <= day < end:
                result = totals(items, pending_by_day.get(day, 0))
                net = result["net"]
                if net is not None and isfinite(net) and (result["gross"] or result["expenses"]):
                    earned_days.append(net)
        earned = len(earned_days) >= diary_target
        return {
            "days": len(earned_days),
            "earned": earned,
            "recorded_net": round(sum(earned_days), 2) if earned else None,
        }

    return {
        "today": totals(rows_by_day.get(now_text, []), pending_by_day.get(now_text, 0)),
        "weekly_diary": {
            "target": diary_target,
            "current": diary_week(week_start_text, (today + timedelta(days=1)).isoformat()),
            "previous": diary_week((week_start - timedelta(days=7)).isoformat(), week_start_text),
        },
        "week_goal": {
            "target": int(profile["weekly_income_goal"] or 0) if profile else 0,
            "net": totals([row for row in rows if row["day"] >= week_start_text],
                          sum(row["count"] for row in unresolved if row["day"] >= week_start_text))["net"],
        },
        "current_week": closed_period(prev_text, now_text),
        "previous_week": closed_period(two_weeks.isoformat(), prev_text),
        "shift_comparison": _compare_weekly_shifts(
            rows, {row["day"] for row in unresolved},
            profile["vehicle_type"] if profile else None, profile["district"] if profile else None,
            prev_text, now_text,
        ),
    }


def get_work_summary(user_id: int, work_type: str, since: datetime) -> Dict:
    """Return period totals, a seven-day net-income chart, and recent shifts."""
    since_text = since.strftime("%Y-%m-%d %H:%M:%S")
    cash_expenses = [field for field in SHIFT_EXPENSES if field != "depreciation_cost"]
    net_sql = "gross_income + tips - " + " - ".join(cash_expenses)
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        totals = conn.execute(
            f"""
            SELECT SUM(source <> 'screenshot_orders') AS shifts,
                   SUM(source = 'screenshot_orders') AS order_days,
                   COUNT(CASE WHEN source <> 'screenshot_orders' AND cash_expenses_known = 1 THEN 1 END)
                       AS shifts_with_known_costs,
                   SUM(COALESCE(hours_worked, 0) <= 0) AS shifts_without_hours,
                   SUM(orders_count_known IS NOT 1 OR orders_count IS NULL) AS missing_counts,
                   SUM(source <> 'screenshot_orders' AND COALESCE(distance_km, 0) <= 0) AS missing_distance,
                   COALESCE(SUM(gross_income), 0) AS gross_income,
                   COALESCE(SUM(tips), 0) AS tips,
                   COALESCE(SUM(fuel_cost), 0) AS fuel_cost,
                   COALESCE(SUM(commission_cost), 0) AS commission_cost,
                   COALESCE(SUM(maintenance_cost), 0) AS maintenance_cost,
                   COALESCE(SUM(other_cost), 0) AS other_cost,
                   COALESCE(SUM(rental_cost), 0) AS rental_cost,
                   COALESCE(SUM(insurance_cost), 0) AS insurance_cost,
                   COALESCE(SUM(tax_cost), 0) AS tax_cost,
                   COALESCE(SUM(depreciation_cost), 0) AS depreciation_cost,
                   COALESCE(SUM(charging_cost), 0) AS charging_cost,
                   COALESCE(SUM(connectivity_cost), 0) AS connectivity_cost,
                   COALESCE(SUM(hours_worked), 0) AS hours_worked,
                   COALESCE(SUM(distance_km), 0) AS distance_km,
                   COALESCE(SUM(orders_count), 0) AS orders_count
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
            """,
            (user_id, work_type, since_text),
        ).fetchone()
        screenshot_order_totals = conn.execute(
            """
            SELECT COUNT(*) AS order_count,
                   COALESCE(SUM(gross_payment_amount_kopeks), 0) AS gross_kopeks,
                   SUM(accounting_status = 'needs_reconciliation') AS unresolved,
                   COUNT(CASE WHEN accounting_status = 'counted' THEN 1 END) AS counted,
                   COUNT(CASE WHEN accounting_status = 'counted' AND COALESCE(distance_km, 0) <= 0
                              THEN 1 END) AS missing_distance,
                   COUNT(CASE WHEN accounting_status = 'counted' AND cash_cost_kopeks IS NOT NULL THEN 1 END)
                       AS counted_with_known_costs,
                   SUM(started_at IS NULL AND completed_at IS NULL AND entered_work_date IS NULL) AS unknown_dates
            FROM financial_orders
            WHERE user_id = ? AND work_type = ?
              AND verification_status = 'confirmed'
              AND (work_date || ' 00:00:00') >= ?
            """,
            (user_id, work_type, since_text),
        ).fetchone()
        screenshot_duration = conn.execute(
            f"""
            SELECT AVG(duration_minutes)
            FROM work_orders
            WHERE user_id = ? AND work_type = ?
              AND verification_status = 'confirmed'
              AND (work_date || ' 00:00:00') >= ?
              AND duration_minutes > 0
            """,
            (user_id, work_type, since_text),
        ).fetchone()[0]

        today = get_moscow_time().date()
        chart_start = today - timedelta(days=6)
        chart_rows = conn.execute(
            f"""
            SELECT substr({SHIFT_PERIOD_SQL}, 1, 10) AS day,
                   CASE WHEN SUM(cash_expenses_known IS NOT 1) = 0
                         AND substr({SHIFT_PERIOD_SQL}, 1, 10) NOT IN (
                             SELECT work_date FROM financial_orders
                             WHERE user_id = ? AND work_type = ?
                               AND accounting_status = 'needs_reconciliation'
                         )
                        THEN SUM({net_sql})
                   END AS net_income
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND substr({SHIFT_PERIOD_SQL}, 1, 10) BETWEEN ? AND ?
            GROUP BY substr({SHIFT_PERIOD_SQL}, 1, 10)
            """,
            (user_id, work_type, user_id, work_type, chart_start.isoformat(), today.isoformat()),
        ).fetchall()
        recent = conn.execute(
            f"""
            SELECT id, district, gross_income, tips, fuel_cost, commission_cost,
                   maintenance_cost, other_cost, rental_cost, insurance_cost,
                   tax_cost, depreciation_cost, charging_cost, connectivity_cost,
                   hours_worked, distance_km, orders_count,
                   orders_count_known, cash_expenses_known, source,
                   timestamp, started_at, work_date,
                   CASE WHEN cash_expenses_known = 1 THEN ROUND({net_sql}, 2) END AS net_income
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
            ORDER BY {SHIFT_PERIOD_SQL} DESC, id DESC
            LIMIT 8
            """,
            (user_id, work_type, since_text),
        ).fetchall()
        current_time = get_moscow_time()
        period_duration = current_time - since
        comparison_since = (since - period_duration).strftime("%Y-%m-%d %H:%M:%S")
        previous_totals = conn.execute(
            f"""
            SELECT COALESCE(SUM({net_sql}), 0),
                COUNT(*),
                COALESCE(SUM(hours_worked), 0),
                SUM(cash_expenses_known IS NOT 1 OR hours_worked <= 0)
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
              AND {SHIFT_PERIOD_SQL} < ?
              AND source <> 'screenshot_orders'
            """,
            (user_id, work_type, comparison_since, since_text),
        ).fetchone()
        previous_separate_orders = conn.execute(
            """
            SELECT 1 FROM financial_orders
            WHERE user_id = ? AND work_type = ?
              AND (work_date || ' 00:00:00') >= ? AND (work_date || ' 00:00:00') < ?
              AND accounting_status <> 'included'
            LIMIT 1
            """,
            (user_id, work_type, comparison_since, since_text),
        ).fetchone()
        weekday_rows = conn.execute(
            f"""
            SELECT CAST(strftime('%w', {SHIFT_PERIOD_SQL}) AS INTEGER) AS weekday,
                   SUM({net_sql}) AS net_income,
                   SUM(hours_worked) AS hours_worked
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
              AND source <> 'screenshot_orders' AND cash_expenses_known = 1
            GROUP BY weekday
            """,
            (user_id, work_type, since_text),
        ).fetchall()
        courier_totals = conn.execute(
            f"""
            SELECT COALESCE(SUM(CASE WHEN orders_count_known = 1 THEN orders_count ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN orders_count_known = 1 THEN hours_worked ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN orders_count_known = 1
                       THEN {net_sql} ELSE 0 END), 0),
                   SUM(CASE WHEN orders_count_known = 1 THEN 1 ELSE 0 END)
            FROM financial_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
            """,
            (user_id, work_type, since.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()

    totals = dict(totals)
    expenses = {
        key: round(float(totals[key]), 2)
        for key in cash_expenses
    }
    screenshot_order_count = int(screenshot_order_totals["order_count"])
    screenshot_order_income = round(
        int(screenshot_order_totals["gross_kopeks"]) / 100, 2
    )
    gross_income = round(float(totals["gross_income"]), 2)
    tips = round(float(totals["tips"]), 2)
    total_expenses = round(sum(expenses.values()), 2)
    depreciation = round(float(totals["depreciation_cost"]), 2)
    economic_expenses = round(total_expenses + depreciation, 2)
    distance_km = round(float(totals["distance_km"]), 2)
    orders_count = int(totals["orders_count"])
    hours_worked = round(float(totals["hours_worked"]), 2)
    net_income = round(gross_income + tips - total_expenses, 2)
    known_orders = int(courier_totals[0] or 0)
    known_order_hours = float(courier_totals[1] or 0)
    known_order_net = float(courier_totals[2] or 0)
    previous_period_net_income = round(
        float(previous_totals[0] or 0), 2
    )
    previous_period_hours = float(previous_totals[2] or 0)
    previous_incomplete = bool(previous_totals[3] or previous_separate_orders)
    previous_period_average_per_hour = (
        round(previous_period_net_income / previous_period_hours, 2)
        if previous_period_hours > 0 and not previous_incomplete else None
    )
    shifts = int(totals["shifts"] or 0)
    known_shifts = totals["shifts_with_known_costs"]
    counted_orders = screenshot_order_totals["counted"]
    known_counted_orders = screenshot_order_totals["counted_with_known_costs"]
    pending_orders = int(screenshot_order_totals["unresolved"] or 0)
    incomplete = bool(pending_orders or known_shifts < shifts or known_counted_orders < counted_orders)
    complete_count = orders_count > 0 and not totals["missing_counts"] and not pending_orders
    complete_distance = distance_km > 0 and not (totals["missing_distance"] or screenshot_order_totals["missing_distance"])
    per_km = round(total_expenses / distance_km, 2) if complete_distance and not incomplete else None
    only_shift_hours = not totals["order_days"]
    average_per_hour = (
        net_income / hours_worked
        if hours_worked > 0 and not incomplete and only_shift_hours and not totals["shifts_without_hours"]
        else None
    )
    hourly_income_change = (
        round(average_per_hour - previous_period_average_per_hour, 2)
        if previous_period_average_per_hour is not None and average_per_hour is not None
        else None
    )
    weekday_efficiency = [
        {
            "weekday": int(row["weekday"]),
            "net_income_per_hour": round(
                float(row["net_income"]) / float(row["hours_worked"]), 2
            ),
            "hours_worked": round(float(row["hours_worked"]), 2),
        }
        for row in weekday_rows
        if row["hours_worked"] and float(row["hours_worked"]) > 0
    ]
    if incomplete or totals["shifts_without_hours"]:
        weekday_efficiency = []
    chart = {
        row["day"]: round(row["net_income"], 2) if row["net_income"] is not None else None
        for row in chart_rows
    }
    chart_dates = [(chart_start + timedelta(days=offset)).isoformat() for offset in range(7)]
    return {
        "shifts": shifts,
        "finance_incomplete": incomplete,
        "expense_coverage": {
            "shifts": {"known": known_shifts, "total": shifts},
            "orders": {"known": known_counted_orders, "total": counted_orders},
        },
        "orders_needing_reconciliation": pending_orders,
        "orders_with_unknown_date": int(screenshot_order_totals["unknown_dates"] or 0),
        "gross_income": gross_income,
        "screenshot_order_income": screenshot_order_income,
        "screenshot_order_count": screenshot_order_count,
        "tips": tips,
        "expenses": expenses,
        "recorded_expenses": total_expenses,
        "total_expenses": None if incomplete else total_expenses,
        "economic_expenses": None if incomplete else economic_expenses,
        "net_income": None if incomplete else net_income,
        "economic_profit": None if incomplete or not only_shift_hours else round(net_income - depreciation, 2),
        "depreciation": depreciation,
        "hours_worked": hours_worked,
        "average_per_hour": None if average_per_hour is None else round(average_per_hour, 2),
        "distance_km": distance_km,
        "expenses_per_km": per_km,
        "distance_complete": complete_distance,
        "orders_count": orders_count,
        "average_check": round((gross_income + tips) / orders_count, 2)
            if complete_count else None,
        "duration_measured": screenshot_duration is not None,
        "average_order_duration_minutes": (
            round(float(screenshot_duration), 2)
            if screenshot_duration is not None
            else (
                round(hours_worked * 60 / orders_count, 2)
                if complete_count and not totals["shifts_without_hours"] and screenshot_order_count == 0 else None
            )
        ),
        "courier_insights": {
            "recorded_net_per_hour": round(net_income / hours_worked, 2)
                if average_per_hour is not None else None,
            "orders_per_hour": round(known_orders / known_order_hours, 2)
                if only_shift_hours and known_order_hours > 0 and not totals["shifts_without_hours"] else None,
            "recorded_net_per_order": round(known_order_net / known_orders, 2)
                if known_orders > 0 and not incomplete else None,
            "known_orders": known_orders,
            "known_order_hours": round(known_order_hours, 2),
            "distance_km": distance_km,
            "cash_expenses_per_km": per_km,
            "known_order_shifts": int(courier_totals[3] or 0),
        },
        "previous_period_net_income": None if previous_incomplete else previous_period_net_income,
        "previous_period_shifts": int(previous_totals[1] or 0),
        "previous_period_hours_worked": round(previous_period_hours, 2),
        "previous_period_average_per_hour": previous_period_average_per_hour,
        "hourly_income_change": hourly_income_change,
        "weekday_efficiency": weekday_efficiency,
        "chart": [
            {"date": day, "net_income": chart.get(day, 0.0), "has_records": day in chart}
            for day in chart_dates
        ],
        "recent_shifts": [dict(row) for row in recent],
    }


def get_market_district_stats(work_type: str = "taxi") -> Dict[str, Dict]:
    """Return two-hour coefficient summaries for valid Moscow districts."""
    active_since = config.moscow_time_str(timedelta(hours=-2))
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT district, AVG(coefficient) AS avg_coefficient,
                   COUNT(*) AS records, MAX(timestamp) AS last_update
            FROM coefficients
            WHERE work_type = ? AND timestamp >= ?
            GROUP BY district
            """,
            (work_type, active_since),
        ).fetchall()

    valid_districts = set(config.MOSCOW_DISTRICTS)
    return {
        row["district"]: {
            "avg_coefficient": round(float(row["avg_coefficient"]), 2),
            "records": int(row["records"]),
            "last_update": row["last_update"],
        }
        for row in rows
        if row["district"] in valid_districts
    }


def add_driver_report(
    user_id: int,
    work_type: str,
    category: str,
    district: str,
    details: str = "",
) -> Dict:
    """Create a short-lived report with duplicate and per-user rate checks."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")

    now = get_moscow_time()
    created_at = now.strftime("%Y-%m-%d %H:%M:%S")
    expires_at = (
        now + timedelta(minutes=REPORT_EXPIRY_MINUTES.get(category, 120))
    ).strftime("%Y-%m-%d %H:%M:%S")
    one_hour_ago = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    duplicate_since = (now - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            duplicate = conn.execute(
                """
                SELECT 1
                FROM driver_reports
                WHERE user_id = ? AND work_type = ? AND category = ?
                  AND district = ? AND created_at >= ?
                LIMIT 1
                """,
                (user_id, work_type, category, district, duplicate_since),
            ).fetchone()
            if duplicate:
                return {"created": False, "reason": "duplicate"}

            recent_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM driver_reports
                WHERE user_id = ? AND created_at >= ?
                """,
                (user_id, one_hour_ago),
            ).fetchone()[0]
            if recent_count >= 5:
                return {"created": False, "reason": "rate_limited"}

            cursor = conn.execute(
                """
                INSERT INTO driver_reports (
                    user_id, work_type, category, district, details,
                    created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, work_type, category, district, details,
                    created_at, expires_at,
                ),
            )
            report_id = cursor.lastrowid

    _award_corroborated_report_gamification(
        work_type,
        category,
        district,
        now,
    )
    return {"created": True, "report_id": report_id}


def _award_corroborated_report_gamification(
    work_type: str,
    category: str,
    district: str,
    now: datetime,
) -> None:
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    since = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        rows = conn.execute(
            """
            SELECT id, user_id
            FROM driver_reports
            WHERE work_type = ? AND category = ? AND district = ?
              AND status = 'active' AND created_at >= ? AND expires_at > ?
            ORDER BY id
            """,
            (work_type, category, district, since, now_text),
        ).fetchall()
    reporters = {int(row[1]) for row in rows}
    if len(reporters) < 2:
        return

    for report_id, user_id in rows:
        award_gamification_xp(
            int(user_id),
            "confirmed_map_mark",
            f"confirmed_report:{int(report_id)}",
            work_type,
            now=now,
        )
    for user_id in reporters:
        unlock_gamification_achievements(user_id)


def get_active_driver_reports(
    work_type: str | None = None,
    limit: int = 100,
    now: datetime | None = None,
) -> List[Dict]:
    """Return current public reports without exposing reporter identities."""
    current_time = now or get_moscow_time()
    now_text = current_time.strftime("%Y-%m-%d %H:%M:%S")
    corroboration_since = (
        current_time - timedelta(minutes=30)
    ).strftime("%Y-%m-%d %H:%M:%S")
    work_filter = ""
    if work_type is not None:
        if work_type not in {"taxi", "courier"}:
            raise ValueError("Unsupported work type")
        work_filter = "AND r.work_type = ?"

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT r.id, r.work_type, r.category, r.district, r.details,
                   r.created_at, r.expires_at,
                   (
                       SELECT COUNT(DISTINCT confirmed.user_id)
                       FROM driver_reports AS confirmed
                       WHERE confirmed.work_type = r.work_type
                         AND confirmed.category = r.category
                         AND confirmed.district = r.district
                         AND confirmed.status = 'active'
                         AND confirmed.created_at >= ?
                         AND confirmed.expires_at > ?
                   ) AS reporters
            FROM driver_reports AS r
            WHERE r.status = 'active'
              AND r.expires_at > ?
              {work_filter}
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT ?
            """,
            (
                corroboration_since,
                now_text,
                now_text,
                *([work_type] if work_type is not None else []),
                limit,
            ),
        ).fetchall()

    reports = []
    for row in rows:
        report = dict(row)
        reporter_count = report.pop("reporters")
        report["confidence"] = (
            "high" if reporter_count >= 3
            else "corroborated" if reporter_count == 2
            else "single"
        )
        report["corroborating_reporters"] = reporter_count
        reports.append(report)
    return reports


def get_driver_report_district_stats(
    work_type: str,
    now: datetime | None = None,
) -> Dict[str, Dict]:
    """Aggregate non-expired community reports by district."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    current_time = now or get_moscow_time()
    corroboration_since = (
        current_time - timedelta(minutes=30)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT district, COUNT(*) AS records,
                   COUNT(DISTINCT user_id) AS reporters,
                   MAX(created_at) AS last_update,
                   GROUP_CONCAT(DISTINCT category) AS categories
            FROM driver_reports
            WHERE work_type = ? AND status = 'active' AND expires_at > ?
            GROUP BY district
            """,
            (
                work_type,
                current_time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchall()
        category_rows = conn.execute(
            """
            SELECT district, category, COUNT(*) AS records,
                   COUNT(DISTINCT user_id) AS reporters,
                   COUNT(DISTINCT CASE WHEN created_at >= ?
                       THEN user_id END) AS recent_reporters,
                   MAX(created_at) AS last_update
            FROM driver_reports
            WHERE work_type = ? AND status = 'active' AND expires_at > ?
            GROUP BY district, category
            """,
            (
                corroboration_since,
                work_type,
                current_time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchall()

    valid_districts = set(config.MOSCOW_DISTRICTS)
    result = {
        row["district"]: {
            "report_count": int(row["records"]),
            "reporters": int(row["reporters"]),
            "last_report_update": row["last_update"],
            "report_categories": sorted(
                category for category in (row["categories"] or "").split(",")
                if category
            ),
        }
        for row in rows
        if row["district"] in valid_districts
    }
    for row in category_rows:
        if row["district"] not in result:
            continue
        result[row["district"]].setdefault("category_details", {})[
            row["category"]
        ] = {
            "report_count": int(row["records"]),
            "reporters": int(row["reporters"]),
            "recent_reporters": int(row["recent_reporters"]),
            "last_report_update": row["last_update"],
        }
    return result


def get_driver_reports_for_admin(limit: int = 200) -> List[Dict]:
    """Return active and hidden reports for the authenticated admin panel."""
    now_text = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, user_id, work_type, category, district, details,
                   status, created_at, expires_at
            FROM driver_reports
            WHERE expires_at > ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (now_text, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def set_driver_report_status(report_id: int, status: str) -> bool:
    if status not in {"active", "hidden"}:
        raise ValueError("Unsupported report status")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            cursor = conn.execute(
                "UPDATE driver_reports SET status = ? WHERE id = ?",
                (status, report_id),
            )
    return cursor.rowcount == 1


def get_news_categories(active_only: bool = True) -> List[Dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        query = """
            SELECT slug, title, audience, sort_order, active
            FROM news_categories
        """
        params: tuple = ()
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY sort_order, title"
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def upsert_news_category(
    slug: str,
    title: str,
    audience: str,
    sort_order: int,
    active: bool,
    admin_user_id: int,
) -> Dict:
    if audience not in {"all", "taxi", "courier"}:
        raise ValueError("Unsupported news audience")
    if not slug or len(slug) > 80:
        raise ValueError("Invalid category slug")
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            old = conn.execute(
                "SELECT * FROM news_categories WHERE slug = ?",
                (slug,),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO news_categories
                    (slug, title, audience, sort_order, active)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    title = excluded.title,
                    audience = excluded.audience,
                    sort_order = excluded.sort_order,
                    active = excluded.active
                """,
                (slug, title, audience, sort_order, int(active)),
            )
            conn.execute(
                """
                INSERT INTO news_admin_actions (
                    admin_user_id, action, entity_type, entity_id,
                    old_value, new_value, reason, created_at
                ) VALUES (?, 'upsert', 'news_category', NULL, ?, ?, '', ?)
                """,
                (
                    admin_user_id,
                    json.dumps(dict(old), ensure_ascii=False) if old else "",
                    json.dumps({
                        "slug": slug,
                        "title": title,
                        "audience": audience,
                        "sort_order": sort_order,
                        "active": active,
                    }, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM news_categories WHERE slug = ?",
                (slug,),
            ).fetchone()
    return dict(row)


def get_news_posts(
    kind: str = "news",
    work_type: str | None = None,
    category_slug: str | None = None,
    limit: int = 30,
) -> List[Dict]:
    if kind not in {"news", "update"}:
        raise ValueError("Unsupported news kind")
    if work_type not in {None, "taxi", "courier"}:
        raise ValueError("Unsupported work type")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        clauses = ["kind = ?", "status = 'published'"]
        params: list = [kind]
        if category_slug:
            clauses.append("category_slug = ?")
            params.append(category_slug)
        query = """
            SELECT id, kind, title, summary, body, category_slug,
                   source_name, source_url, image_url, relevant_profiles,
                   published_at, created_at
            FROM news_posts
            WHERE """ + " AND ".join(clauses) + """
            ORDER BY COALESCE(published_at, created_at) DESC
            LIMIT ?
        """
        params.append(max(1, min(limit, 100)))
        rows = conn.execute(query, params).fetchall()
    posts = []
    for row in rows:
        post = dict(row)
        try:
            relevant = json.loads(post["relevant_profiles"] or "[]")
        except json.JSONDecodeError:
            relevant = []
        if work_type and relevant and work_type not in relevant:
            continue
        post["relevant_profiles"] = relevant
        posts.append(post)
    return posts


def create_news_post(
    admin_user_id: int,
    kind: str,
    title: str,
    summary: str,
    body: str,
    category_slug: str,
    source_name: str = "",
    source_url: str = "",
    image_url: str = "",
    relevant_profiles: List[str] | None = None,
    publish: bool = False,
) -> Dict:
    if kind not in {"news", "update"}:
        raise ValueError("Unsupported news kind")
    if relevant_profiles is not None and any(
        profile not in {"taxi", "courier"} for profile in relevant_profiles
    ):
        raise ValueError("Unsupported relevant profile")
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO news_posts (
                    kind, title, summary, body, category_slug, source_name,
                    source_url, image_url, relevant_profiles, status,
                    published_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    title,
                    summary,
                    body,
                    category_slug,
                    source_name,
                    source_url,
                    image_url,
                    json.dumps(relevant_profiles or [], ensure_ascii=False),
                    "published" if publish else "draft",
                    now if publish else None,
                    now,
                    now,
                ),
            )
            post_id = cursor.lastrowid
            conn.execute(
                """
                INSERT INTO news_admin_actions (
                    admin_user_id, action, entity_type, entity_id,
                    old_value, new_value, reason, created_at
                ) VALUES (?, 'create', 'news_post', ?, '', ?, '', ?)
                """,
                (
                    admin_user_id,
                    post_id,
                    json.dumps({
                        "kind": kind,
                        "title": title,
                        "status": "published" if publish else "draft",
                    }, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM news_posts WHERE id = ?",
                (post_id,),
            ).fetchone()
    post = dict(row)
    post["relevant_profiles"] = json.loads(post["relevant_profiles"] or "[]")
    return post


def submit_news(
    user_id: int,
    title: str,
    summary: str,
    category_slug: str,
    source_url: str = "",
    image_url: str = "",
) -> Dict:
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO news_submissions (
                    user_id, title, summary, category_slug, source_url,
                    image_url, status, moderator_comment, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)
                """,
                (
                    user_id,
                    title,
                    summary,
                    category_slug,
                    source_url,
                    image_url,
                    now,
                    now,
                ),
            )
            submission_id = cursor.lastrowid
            row = conn.execute(
                "SELECT * FROM news_submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
    return dict(row)


def moderate_news_submission(
    admin_user_id: int,
    submission_id: int,
    status: str,
    moderator_comment: str = "",
) -> Dict | None:
    if status not in {"approved", "rejected", "revision"}:
        raise ValueError("Unsupported submission status")
    now = get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        submission = conn.execute(
            "SELECT * FROM news_submissions WHERE id = ?",
            (submission_id,),
        ).fetchone()
        if not submission:
            conn.rollback()
            return None
        post_id = submission["post_id"]
        if status == "approved" and post_id is None:
            cursor = conn.execute(
                """
                INSERT INTO news_posts (
                    kind, title, summary, body, category_slug, source_name,
                    source_url, image_url, relevant_profiles, status,
                    published_at, created_at, updated_at
                ) VALUES ('news', ?, ?, ?, ?, 'Пользовательское предложение',
                          ?, ?, '[]', 'published', ?, ?, ?)
                """,
                (
                    submission["title"],
                    submission["summary"],
                    submission["summary"],
                    submission["category_slug"],
                    submission["source_url"],
                    submission["image_url"],
                    now,
                    now,
                    now,
                ),
            )
            post_id = cursor.lastrowid
        conn.execute(
            """
            UPDATE news_submissions
            SET status = ?, moderator_comment = ?, post_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, moderator_comment, post_id, now, submission_id),
        )
        conn.execute(
            """
            INSERT INTO news_admin_actions (
                admin_user_id, action, entity_type, entity_id,
                old_value, new_value, reason, created_at
            ) VALUES (?, 'moderate', 'news_submission', ?, ?, ?, ?, ?)
            """,
            (
                admin_user_id,
                submission_id,
                json.dumps({
                    "status": submission["status"],
                    "comment": submission["moderator_comment"],
                }, ensure_ascii=False),
                json.dumps({
                    "status": status,
                    "comment": moderator_comment,
                    "post_id": post_id,
                }, ensure_ascii=False),
                "moderation",
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM news_submissions WHERE id = ?",
            (submission_id,),
        ).fetchone()
    return dict(row)


def get_pending_news_submissions(limit: int = 50) -> List[Dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT s.*, u.preferred_name
            FROM news_submissions AS s
            LEFT JOIN users AS u ON u.user_id = s.user_id
            WHERE s.status = 'pending'
            ORDER BY s.created_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 100)),),
        ).fetchall()
    return [dict(row) for row in rows]


def get_user_retention_summary(now: int | None = None) -> Dict:
    """Return exact day-7/day-30 retention for mature post-tracking cohorts."""
    current_time = int(time.time()) if now is None else now
    as_of_date = (
        datetime.fromtimestamp(current_time, timezone.utc) + timedelta(hours=3)
    ).date()
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        settings = conn.execute(
            """
            SELECT setting_value FROM app_settings
            WHERE setting_key = 'retention_tracking_started_at'
            """
        ).fetchone()
        tracking_started_at = settings[0] if settings else None
        retention = {}
        for day in (7, 30):
            if tracking_started_at is None:
                retention[f"day_{day}"] = {
                    "cohort_users": 0,
                    "retained_users": 0,
                    "rate_percent": None,
                }
                continue
            completed_cohort_through = (
                as_of_date - timedelta(days=day + 1)
            ).isoformat()
            counts = conn.execute(
                """
                SELECT COUNT(*),
                       SUM(CASE WHEN EXISTS (
                           SELECT 1 FROM user_activity_days AS activity
                           WHERE activity.user_id = u.user_id
                             AND activity.activity_date =
                                 date(u.joined_at, ?)
                       ) THEN 1 ELSE 0 END)
                FROM users AS u
                WHERE u.is_active = 1
                  AND u.joined_at >= ?
                  AND date(u.joined_at) <= ?
                """,
                (
                    f"+{day} days",
                    tracking_started_at,
                    completed_cohort_through,
                ),
            ).fetchone()
            cohort_users = int(counts[0] or 0)
            retained_users = int(counts[1] or 0)
            retention[f"day_{day}"] = {
                "cohort_users": cohort_users,
                "retained_users": retained_users,
                "rate_percent": (
                    round(retained_users / cohort_users * 100, 1)
                    if cohort_users
                    else None
                ),
            }
    return {
        "tracking_started_at": tracking_started_at,
        **retention,
    }


def is_user_active(user_id: int) -> bool:
    """Unknown accounts remain eligible for initial registration."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            "SELECT is_active FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row is None or row[0] is None or bool(row[0])


def set_admin_user_active(
    user_id: int,
    is_active: bool,
    admin_user_id: int,
    reason: str,
) -> Dict:
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid user ID")
    if type(is_active) is not bool:
        raise ValueError("is_active must be a boolean")
    if type(admin_user_id) is not int or admin_user_id not in config.ADMIN_IDS:
        raise ValueError("Invalid administrator")
    if user_id in config.ADMIN_IDS:
        raise ValueError("Administrator accounts cannot be disabled")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise ValueError("A reason from 1 to 500 characters is required")
    reason = reason.strip()

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            row = conn.execute(
                "SELECT is_active FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise ValueError("User not found")
            was_active = row[0] is None or bool(row[0])
            if was_active == is_active:
                return {"user_id": user_id, "is_active": is_active, "changed": False}
            conn.execute(
                "UPDATE users SET is_active = ? WHERE user_id = ?",
                (int(is_active), user_id),
            )
            conn.execute(
                """
                INSERT INTO user_admin_actions (
                    admin_user_id, user_id, was_active, is_active, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    admin_user_id,
                    user_id,
                    int(was_active),
                    int(is_active),
                    reason,
                    get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
    return {"user_id": user_id, "is_active": is_active, "changed": True}


def get_admin_users(
    user_id: int | None = None,
    limit: int = 50,
    now: int | None = None,
) -> List[Dict]:
    """Return a minimal, searchable account roster for the admin panel."""
    if user_id is not None and (type(user_id) is not int or user_id <= 0):
        raise ValueError("Invalid user ID")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Limit must be between 1 and 100")
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT u.user_id, u.joined_at, u.last_seen_at, u.is_active,
                   COALESCE(p.directions, '') AS directions,
                   CASE
                       WHEN COALESCE(s.paid_until, 0) > ?
                           THEN COALESCE(s.plan_id, 'legacy')
                       ELSE 'free'
                   END AS plan_id,
                   CASE
                       WHEN COALESCE(s.paid_until, 0) > ?
                           THEN s.paid_until
                       ELSE 0
                   END AS paid_until
            FROM users AS u
            LEFT JOIN (
                SELECT user_id, GROUP_CONCAT(DISTINCT work_type) AS directions
                FROM driver_profiles
                GROUP BY user_id
            ) AS p ON p.user_id = u.user_id
            LEFT JOIN user_subscriptions AS s ON s.user_id = u.user_id
            WHERE (? IS NULL OR u.user_id = ?)
            ORDER BY COALESCE(u.last_seen_at, u.joined_at) DESC, u.user_id DESC
            LIMIT ?
            """,
            (current_time, current_time, user_id, user_id, limit),
        ).fetchall()
    admins = set(config.ADMIN_IDS)
    return [
        {
            "user_id": int(row["user_id"]),
            "joined_at": row["joined_at"],
            "last_seen_at": row["last_seen_at"],
            "is_active": bool(
                row["is_active"] if row["is_active"] is not None else 1
            ),
            "directions": sorted(filter(None, row["directions"].split(","))),
            "plan_id": subscriptions.access_plan(row["plan_id"]),
            "paid_until": int(row["paid_until"] or 0),
            "is_admin": int(row["user_id"]) in admins,
        }
        for row in rows
    ]


def get_activity_metrics(as_of: date) -> Dict:
    excluded = sorted(set(config.ADMIN_IDS) | set(config.ANALYTICS_TEST_IDS))
    excluded_params = ", ".join("?" for _ in excluded) or "SELECT NULL WHERE 0"
    cutoff_7 = (as_of - timedelta(days=6)).isoformat()
    cutoff_30 = (as_of - timedelta(days=29)).isoformat()
    today = as_of.isoformat()
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        users_sql = f"SELECT user_id FROM users WHERE is_active = 1 AND user_id NOT IN ({excluded_params})"
        excluded_count = conn.execute(
            f"SELECT COUNT(*) FROM users WHERE user_id IN ({excluded_params})", excluded
        ).fetchone()[0]
        counts = conn.execute(
            f"""
            SELECT COUNT(DISTINCT CASE WHEN activity_date = ? THEN user_id END),
                   COUNT(DISTINCT CASE WHEN activity_date >= ? THEN user_id END),
                   COUNT(DISTINCT user_id)
            FROM user_activity_days WHERE activity_date BETWEEN ? AND ?
              AND user_id IN ({users_sql})
            """,
            (today, cutoff_7, cutoff_30, today, *excluded),
        ).fetchone()
        regular = conn.execute(
            f"""
            SELECT COUNT(*) FROM (
                SELECT user_id FROM product_events
                WHERE moscow_date BETWEEN ? AND ? AND user_id IN ({users_sql})
                GROUP BY user_id HAVING COUNT(DISTINCT moscow_date) >= 3
            )
            """,
            (cutoff_7, today, *excluded),
        ).fetchone()[0]
        since = conn.execute("SELECT MIN(activity_date) FROM user_activity_days").fetchone()[0]
        useful_since = conn.execute(
            "SELECT start_date FROM product_tracking WHERE name = 'useful'"
        ).fetchone()[0]
        prior_monday = as_of - timedelta(days=as_of.weekday())
        first_week = prior_monday - timedelta(days=28)
        completed_weeks = [
            ((first_week + timedelta(days=7 * index)).isoformat(),
             (first_week + timedelta(days=7 * index + 6)).isoformat())
            for index in range(4)
        ]
        weekly = conn.execute(
            f"""
            WITH weeks(start_day, end_day) AS (VALUES (?, ?), (?, ?), (?, ?), (?, ?))
            SELECT w.start_day, w.end_day, COUNT(DISTINCT a.user_id)
            FROM weeks w LEFT JOIN user_activity_days a
              ON a.activity_date BETWEEN w.start_day AND w.end_day
              AND a.user_id IN ({users_sql})
            GROUP BY w.start_day, w.end_day ORDER BY w.start_day
            """,
            (*[day for week in completed_weeks for day in week], *excluded),
        ).fetchall()
        new_wau = conn.execute(
            f"""
            SELECT COUNT(DISTINCT a.user_id) FROM user_activity_days a
            JOIN users u ON u.user_id = a.user_id
            WHERE a.activity_date BETWEEN ? AND ? AND a.user_id IN ({users_sql})
              AND date(u.joined_at, '+3 hours') BETWEEN ? AND ?
            """,
            (cutoff_7, today, *excluded, cutoff_7, today),
        ).fetchone()[0]

        def local_midnight_utc(day):
            return datetime.combine(day, datetime.min.time(), config.MOSCOW_TZ).astimezone(
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")

        # Reuse existing timestamps. No invitation identifiers or per-click tracking.
        def first_day(day):
            start = local_midnight_utc(day)
            end = local_midnight_utc(day + timedelta(days=1))
            joined, profiles, recorded, paid = conn.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(u.onboarding_complete = 1), 0),
                    COALESCE(SUM(EXISTS (
                        SELECT 1 FROM product_events p WHERE p.user_id = u.user_id
                          AND p.event_type IN ('order_confirmed', 'shift_saved')
                          AND p.utc_timestamp >= u.joined_at AND p.utc_timestamp < ?
                    )), 0),
                    COALESCE(SUM(EXISTS (
                        SELECT 1 FROM yookassa_payments y WHERE y.user_id = u.user_id
                          AND y.kind = 'initial' AND y.status = 'succeeded'
                          AND y.applied_at >= CAST(strftime('%s', u.joined_at) AS INTEGER)
                          AND y.applied_at < CAST(strftime('%s', ?) AS INTEGER)
                    )), 0)
                FROM users u WHERE u.is_active = 1 AND u.user_id NOT IN ({excluded_params})
                    AND u.joined_at >= ? AND u.joined_at < ?
                """,
                (end, end, *excluded, start, end),
            ).fetchone()
            return {
                "date": day.isoformat(), "joined": joined, "profiles_now": profiles,
                "recorded": recorded, "paid": paid,
                "rate_percent": round(100 * recorded / joined, 1) if joined else None,
                "tracking_complete": useful_since < day.isoformat(),
            }

        launch_days = [first_day(as_of), first_day(as_of - timedelta(days=1))]

        earliest = max(as_of - timedelta(days=29), date.fromisoformat(useful_since) + timedelta(days=1))
        latest = as_of - timedelta(days=1)
        activation = conn.execute(
            f"""
            WITH cohort AS (
                SELECT user_id, joined_at FROM users WHERE user_id IN ({users_sql})
                  AND joined_at >= ? AND joined_at <= ?
            )
            SELECT COUNT(*), COALESCE(SUM(EXISTS (
                SELECT 1 FROM product_events p WHERE p.user_id = cohort.user_id
                  AND p.utc_timestamp >= cohort.joined_at
                  AND p.utc_timestamp < datetime(cohort.joined_at, '+24 hours')
            )), 0)
            FROM cohort
            """,
            (*excluded, local_midnight_utc(earliest), local_midnight_utc(latest)),
        ).fetchone()
    weekly_windows = [
        {"start": start, "end": end, "wau": count, "complete": bool(since and since < start)}
        for start, end, count in weekly
    ]
    complete_weeks = all(week["complete"] for week in weekly_windows)
    return {
        "dau": counts[0], "wau": counts[1], "mau": counts[2], "active_3_days_7d": regular,
        "excluded_test_admin_count": excluded_count,
        "new_wau": new_wau, "returning_wau": counts[1] - new_wau,
        "launch_days": launch_days,
        "activation_24h": {
            "eligible": activation[0], "activated": activation[1],
            "rate_percent": round(100 * activation[1] / activation[0], 1) if activation[0] else None,
        },
        "completed_week_wau": weekly_windows,
        "goal_1000_wau_four_weeks": (
            all(week["wau"] >= 1000 for week in weekly_windows) if complete_weeks else None
        ),
        "tracking_coverage": {
            "earliest_activity": since, "useful_tracking_since": useful_since,
            "wau_complete": bool(since and since < cutoff_7),
            "mau_complete": bool(since and since < cutoff_30),
            "useful_7d_complete": useful_since < cutoff_7,
        },
    }


def get_admin_summary(now: int | None = None) -> Dict:
    """Return aggregate operational metrics without personal user details."""
    current_time = int(time.time()) if now is None else now
    month_ago = get_moscow_time() - timedelta(days=30)
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        users = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active_30d
            FROM users WHERE is_active = 1
            """,
            (month_ago.strftime("%Y-%m-%d %H:%M:%S"),),
        ).fetchone()
        shifts = conn.execute("SELECT COUNT(*) FROM work_shifts WHERE source <> 'screenshot_orders'").fetchone()[0]
        reports = conn.execute(
            """
            SELECT COUNT(*)
            FROM driver_reports
            WHERE status = 'active' AND expires_at > ?
            """,
            (get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),),
        ).fetchone()[0]
        profile_directions = conn.execute(
            """
            SELECT work_type, COUNT(*)
            FROM driver_profiles
            GROUP BY work_type
            """
        ).fetchall()
        both_direction_users = conn.execute(
            """
            SELECT COUNT(*)
            FROM (
                SELECT user_id
                FROM driver_profiles
                GROUP BY user_id
                HAVING COUNT(DISTINCT work_type) = 2
            )
            """
        ).fetchone()[0]
        subscriptions_count = conn.execute(
            """
            SELECT COUNT(*) FROM user_subscriptions
            WHERE paid_until > ? OR trial_expires_at > ?
            """,
            (current_time, current_time),
        ).fetchone()[0]
    profile_directions_by_type = {
        row[0]: int(row[1]) for row in profile_directions
    }
    forecast_quality = get_forecast_quality_summary()
    trend_now = datetime.fromtimestamp(
        current_time, timezone.utc
    ).astimezone(config.MOSCOW_TZ).replace(tzinfo=None)
    return {
        "total_users": int(users[0] or 0),
        "active_30d": int(users[1] or 0),
        **get_activity_metrics(trend_now.date()),
        "taxi_profiles": profile_directions_by_type.get("taxi", 0),
        "courier_profiles": profile_directions_by_type.get("courier", 0),
        "both_direction_users": int(both_direction_users),
        "work_shifts": int(shifts),
        "active_reports": int(reports),
        "active_subscriptions": int(subscriptions_count),
        "retention": get_user_retention_summary(current_time),
        "forecast_quality": forecast_quality,
        "forecast_quality_trend": get_forecast_quality_trend(trend_now),
        "forecast_quality_by_district": {
            "taxi": get_forecast_quality_by_district("taxi"),
            "courier": get_forecast_quality_by_district("courier"),
            "courier_orders_per_hour": get_forecast_quality_by_district(
                "courier", metric_type="orders_per_hour"
            ),
        },
        "district_coverage": {
            "taxi": get_district_coverage("taxi"),
            "courier": get_district_coverage("courier"),
        },
    }


def record_forecast_snapshot(
    user_id: int,
    work_type: str,
    forecast: Dict,
    now: datetime | None = None,
) -> int | None:
    """Persist recent district signals for later comparison with observed outcomes."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    current_time = now or get_moscow_time()
    generated_at = current_time.strftime("%Y-%m-%d %H:%M:%S")
    recent_since = (
        current_time - FORECAST_SNAPSHOT_MIN_INTERVAL
    ).strftime("%Y-%m-%d %H:%M:%S")
    default_metric_type = (
        "coefficient" if work_type == "taxi" else "net_income_per_hour"
    )
    horizon_minutes = (
        int(TAXI_FORECAST_EVALUATION_DELAY.total_seconds() // 60)
        if work_type == "taxi"
        else 0
    )
    items = forecast.get("items") or []
    records = []
    for item in items:
        district = item.get("district")
        metric_type = (
            item.get("metric_type") or default_metric_type
            if work_type == "courier" else default_metric_type
        )
        metric = (
            item.get("predicted_coefficient")
            if work_type == "taxi" and item.get("predicted_coefficient") is not None
            else item.get("current_coefficient")
            if work_type == "taxi" and item.get("current_coefficient") is not None
            else item.get("historical_coefficient")
            if work_type == "taxi"
            else item.get("ranking_rate")
            if item.get("ranking_rate") is not None
            else item.get(metric_type)
        )
        if (
            not isinstance(district, str)
            or not isinstance(metric, (int, float))
            or isinstance(metric, bool)
        ):
            continue
        records.append((
            district,
            int(item.get("score") or 0),
            int(item.get("confidence") or 0),
            metric_type,
            float(metric),
        ))
    if not records:
        return None

    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            retained_since = (
                current_time - timedelta(days=180)
            ).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                DELETE FROM forecast_evaluations
                WHERE run_id IN (
                    SELECT id FROM forecast_runs WHERE generated_at < ?
                )
                """,
                (retained_since,),
            )
            conn.execute(
                "DELETE FROM forecast_runs WHERE generated_at < ?",
                (retained_since,),
            )
            recent = conn.execute(
                """
                SELECT id FROM forecast_runs
                WHERE user_id = ? AND work_type = ? AND generated_at >= ?
                ORDER BY generated_at DESC LIMIT 1
                """,
                (user_id, work_type, recent_since),
            ).fetchone()
            if recent:
                return int(recent[0])

            cursor = conn.execute(
                """
                INSERT INTO forecast_runs (
                    user_id, work_type, generated_at, horizon_minutes
                )
                VALUES (?, ?, ?, ?)
                """,
                (user_id, work_type, generated_at, horizon_minutes),
            )
            run_id = int(cursor.lastrowid)
            conn.executemany(
                """
                INSERT INTO forecast_evaluations (
                    run_id, district, predicted_score, confidence,
                    metric_type, predicted_metric
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(run_id, *record) for record in records],
            )
    return run_id


def evaluate_forecast_snapshots(now: datetime | None = None) -> Dict[str, int]:
    """Compare eligible saved signals with later observations from the app."""
    current_time = now or get_moscow_time()
    current_text = current_time.strftime("%Y-%m-%d %H:%M:%S")
    evaluated = {"taxi": 0, "courier": 0}
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            runs = conn.execute(
                """
                SELECT id, user_id, work_type, generated_at, horizon_minutes
                FROM forecast_runs
                WHERE status = 'pending'
                ORDER BY generated_at
                """
            ).fetchall()
            for run in runs:
                generated_at = datetime.strptime(
                    run["generated_at"], "%Y-%m-%d %H:%M:%S"
                )
                start = generated_at + timedelta(minutes=run["horizon_minutes"])
                window = (
                    TAXI_FORECAST_EVALUATION_WINDOW
                    if run["work_type"] == "taxi"
                    else COURIER_FORECAST_EVALUATION_WINDOW
                )
                end = start + window
                if current_time < end:
                    continue
                start_text = start.strftime("%Y-%m-%d %H:%M:%S")
                end_text = end.strftime("%Y-%m-%d %H:%M:%S")
                items = conn.execute(
                    """
                    SELECT district, metric_type, predicted_metric
                    FROM forecast_evaluations
                    WHERE run_id = ? AND status = 'pending'
                    """,
                    (run["id"],),
                ).fetchall()
                for item in items:
                    if run["work_type"] == "taxi":
                        observation = conn.execute(
                            """
                            SELECT AVG(reporter_coefficient)
                            FROM (
                                SELECT AVG(coefficient) AS reporter_coefficient
                                FROM coefficients
                                WHERE work_type = 'taxi' AND district = ? AND timestamp >= ? AND timestamp <= ?
                                  AND coefficient BETWEEN 0.5 AND 5
                                GROUP BY user_id
                            )
                            """,
                            (item["district"], start_text, end_text),
                        ).fetchone()[0]
                    else:
                        if item["metric_type"] == "orders_per_hour":
                            observation = conn.execute(
                                """
                                SELECT SUM(orders_count) / NULLIF(SUM(hours_worked), 0)
                                FROM work_shifts
                                WHERE user_id = ? AND work_type = 'courier'
                                  AND district = ?
                                  AND COALESCE(NULLIF(started_at, ''), timestamp) >= ?
                                  AND COALESCE(NULLIF(started_at, ''), timestamp) <= ?
                                  AND hours_worked > 0 AND orders_count_known = 1
                                """,
                                (
                                    run["user_id"],
                                    item["district"],
                                    start_text,
                                    end_text,
                                ),
                            ).fetchone()[0]
                        else:
                            observation = conn.execute(
                                """
                                SELECT
                                    SUM(gross_income + tips - fuel_cost
                                        - commission_cost - maintenance_cost - other_cost
                                        - rental_cost - insurance_cost - tax_cost
                                        - charging_cost - connectivity_cost)
                                        / NULLIF(SUM(hours_worked), 0)
                                FROM work_shifts
                                WHERE user_id = ? AND work_type = 'courier'
                                  AND district = ?
                                  AND COALESCE(NULLIF(started_at, ''), timestamp) >= ?
                                  AND COALESCE(NULLIF(started_at, ''), timestamp) <= ?
                                  AND hours_worked > 0 AND cash_expenses_known = 1
                                """,
                                (
                                    run["user_id"],
                                    item["district"],
                                    start_text,
                                    end_text,
                                ),
                            ).fetchone()[0]
                    status = "evaluated" if observation is not None else "insufficient_data"
                    error = (
                        abs(float(observation) - float(item["predicted_metric"]))
                        if observation is not None else None
                    )
                    conn.execute(
                        """
                        UPDATE forecast_evaluations
                        SET observed_metric = ?, absolute_error = ?,
                            status = ?, evaluated_at = ?
                        WHERE run_id = ? AND district = ?
                        """,
                        (
                            observation,
                            error,
                            status,
                            current_text,
                            run["id"],
                            item["district"],
                        ),
                    )
                    if observation is not None:
                        evaluated[run["work_type"]] += 1
                conn.execute(
                    "UPDATE forecast_runs SET status = 'evaluated' WHERE id = ?",
                    (run["id"],),
                )
    return evaluated


def get_forecast_quality_summary() -> Dict[str, Dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT r.work_type, e.metric_type,
                   COUNT(*) AS predictions,
                   SUM(CASE WHEN e.status = 'evaluated' THEN 1 ELSE 0 END) AS evaluated,
                   SUM(CASE WHEN e.status = 'insufficient_data' THEN 1 ELSE 0 END)
                       AS insufficient,
                   AVG(CASE WHEN e.status = 'evaluated' THEN e.absolute_error END)
                       AS mean_absolute_error
            FROM forecast_runs AS r
            JOIN forecast_evaluations AS e ON e.run_id = r.id
            GROUP BY r.work_type, e.metric_type
            """
        ).fetchall()
    result = {
        "taxi": {
            "metric": "coefficient",
            "predictions": 0,
            "evaluated": 0,
            "insufficient": 0,
            "mean_absolute_error": None,
        },
        "courier": {
            "metric": "net_income_per_hour",
            "predictions": 0,
            "evaluated": 0,
            "insufficient": 0,
            "mean_absolute_error": None,
            "metrics": {},
        },
    }
    for row in rows:
        item = {
            "metric": row["metric_type"],
            "predictions": int(row["predictions"] or 0),
            "evaluated": int(row["evaluated"] or 0),
            "insufficient": int(row["insufficient"] or 0),
            "mean_absolute_error": (
                round(float(row["mean_absolute_error"]), 2)
                if row["mean_absolute_error"] is not None else None
            ),
        }
        if row["work_type"] == "taxi":
            result["taxi"].update(item)
        else:
            result["courier"]["metrics"][row["metric_type"]] = item
            if row["metric_type"] == "net_income_per_hour":
                result["courier"].update(item)
    return result


def get_forecast_quality_trend(now: datetime | None = None) -> Dict:
    """Compare evaluated forecast errors over the last 30 days with the prior 30."""
    current_time = now or get_moscow_time()
    current_time_text = current_time.strftime("%Y-%m-%d %H:%M:%S")
    recent_start_text = (
        current_time - timedelta(days=30)
    ).strftime("%Y-%m-%d %H:%M:%S")
    previous_start_text = (
        current_time - timedelta(days=60)
    ).strftime("%Y-%m-%d %H:%M:%S")
    metrics = {
        "taxi": {"coefficient": None},
        "courier": {
            "net_income_per_hour": None,
            "orders_per_hour": None,
        },
    }
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT r.work_type, e.metric_type,
                   COUNT(CASE WHEN e.evaluated_at >= ? THEN 1 END)
                       AS recent_evaluated,
                   AVG(CASE WHEN e.evaluated_at >= ? THEN e.absolute_error END)
                       AS recent_error,
                   COUNT(CASE WHEN e.evaluated_at < ? THEN 1 END)
                       AS previous_evaluated,
                   AVG(CASE WHEN e.evaluated_at < ? THEN e.absolute_error END)
                       AS previous_error
            FROM forecast_runs AS r
            JOIN forecast_evaluations AS e ON e.run_id = r.id
            WHERE e.status = 'evaluated'
              AND e.evaluated_at >= ?
              AND e.evaluated_at < ?
            GROUP BY r.work_type, e.metric_type
            """,
            (
                recent_start_text,
                recent_start_text,
                recent_start_text,
                recent_start_text,
                previous_start_text,
                current_time_text,
            ),
        ).fetchall()
    for row in rows:
        recent_evaluated = int(row["recent_evaluated"] or 0)
        previous_evaluated = int(row["previous_evaluated"] or 0)
        recent_error_raw = (
            float(row["recent_error"])
            if row["recent_error"] is not None else None
        )
        previous_error_raw = (
            float(row["previous_error"])
            if row["previous_error"] is not None else None
        )
        recent_error = (
            round(recent_error_raw, 2)
            if recent_error_raw is not None else None
        )
        previous_error = (
            round(previous_error_raw, 2)
            if previous_error_raw is not None else None
        )
        change_percent = None
        if recent_error_raw is not None and previous_error_raw is not None:
            if previous_error_raw == 0:
                change_percent = 0.0 if recent_error_raw == 0 else None
            else:
                change_percent = round(
                    (recent_error_raw - previous_error_raw)
                    / previous_error_raw * 100,
                    1,
                )
        work_metrics = metrics.get(row["work_type"])
        if work_metrics is None or row["metric_type"] not in work_metrics:
            continue
        work_metrics[row["metric_type"]] = {
            "recent_evaluated": recent_evaluated,
            "recent_mean_absolute_error": recent_error,
            "previous_evaluated": previous_evaluated,
            "previous_mean_absolute_error": previous_error,
            "change_percent": change_percent,
        }
    return {"window_days": 30, **metrics}


def get_forecast_quality_by_district(
    work_type: str, limit: int = 8, metric_type: str | None = None
) -> List[Dict]:
    """Худшие по точности районы — где модель ошибается сильнее всего (ТЗ, п. 19)."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    metric_type = metric_type or (
        "coefficient" if work_type == "taxi" else "net_income_per_hour"
    )
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT e.district AS district,
                   COUNT(*) AS evaluated,
                   AVG(e.absolute_error) AS mean_absolute_error,
                   MAX(e.evaluated_at) AS last_evaluated_at
            FROM forecast_evaluations AS e
            JOIN forecast_runs AS r ON r.id = e.run_id
            WHERE r.work_type = ? AND e.metric_type = ?
              AND e.status = 'evaluated'
            GROUP BY e.district
            ORDER BY mean_absolute_error DESC
            LIMIT ?
            """,
            (work_type, metric_type, int(limit)),
        ).fetchall()
    return [
        {
            "district": row["district"],
            "evaluated": int(row["evaluated"] or 0),
            "mean_absolute_error": (
                round(float(row["mean_absolute_error"]), 2)
                if row["mean_absolute_error"] is not None else None
            ),
            "last_evaluated_at": row["last_evaluated_at"],
        }
        for row in rows
    ]


def get_district_coverage(work_type: str, now: datetime | None = None) -> Dict:
    """Сколько районов вообще имеют данные для прогноза (ТЗ, п. 19)."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    current_time = now or get_moscow_time()
    total = len(config.MOSCOW_DISTRICTS)
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        if work_type == "taxi":
            since = (current_time - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            districts = conn.execute(
                """
                SELECT DISTINCT district FROM coefficients
                WHERE work_type = 'taxi' AND timestamp >= ? AND timestamp <= ?
                """,
                (
                    since,
                    current_time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            ).fetchall()
        else:
            since = (current_time - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
            districts = conn.execute(
                f"""
                SELECT DISTINCT district FROM work_shifts
                WHERE work_type = 'courier' AND district IS NOT NULL
                  AND district <> '' AND hours_worked > 0
                  AND (cash_expenses_known = 1 OR orders_count_known = 1)
                  AND {SHIFT_PERIOD_SQL} >= ?
                  AND {SHIFT_PERIOD_SQL} <= ?
                """,
                (
                    since,
                    current_time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            ).fetchall()
    covered_districts = {
        row[0] for row in districts if row[0] in config.MOSCOW_DISTRICTS
    }
    without_recent_data = [
        district
        for district in config.MOSCOW_DISTRICTS
        if district not in covered_districts
    ]
    covered = len(covered_districts)
    return {
        "covered": covered,
        "total": total,
        "share": round(covered / total * 100, 1) if total else 0.0,
        "districts_without_recent_data": without_recent_data,
    }


def get_courier_ocr_demand(user_id: int, now: datetime) -> list[dict]:
    """A personal 72-hour series, distinct from public reports and payout amounts."""
    since = (now - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        rows = conn.execute(
            """SELECT courier_demand, COALESCE(completed_at, started_at) AS observed_at
               FROM work_orders
               WHERE user_id = ? AND work_type = 'courier' AND source = 'telegram_screenshot'
                 AND verification_status = 'confirmed' AND courier_demand IS NOT NULL
                 AND COALESCE(completed_at, started_at) BETWEEN ? AND ?
               ORDER BY observed_at DESC""",
            (user_id, since, now.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchall()
    grouped = {}
    for value, observed_at in rows:
        data = courier_bonus.safe_observation(_ocr_json_object(value))
        if (not data or data["status"] != "valid" or not data["district"]
                or data["demand_pp"] is None or data.get("program") == "outside_moscow"):
            continue
        grouped.setdefault(data["district"], []).append((data["demand_pp"], observed_at))
    return [{
        "district": district, "orders": len(samples), "days": len({stamp[:10] for _, stamp in samples}),
        "median_pp": median(value for value, _ in samples), "latest_at": samples[0][1],
        "source": "personal_courier_order_ocr",
    } for district, samples in grouped.items()]


def get_demand_forecast_inputs(
    user_id: int,
    work_type: str,
    now: datetime | None = None,
) -> Dict[str, List[Dict]]:
    """Load bounded, privacy-safe inputs for the selected forecast model."""
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")

    current_time = now or get_moscow_time()
    lookback_days = 30 if work_type == "taxi" else 90
    since = (current_time - timedelta(days=lookback_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        if work_type == "taxi":
            rows = conn.execute(
                """
                SELECT user_id, district, coefficient, timestamp
                FROM coefficients
                WHERE work_type = 'taxi' AND timestamp >= ? AND timestamp <= ?
                ORDER BY timestamp DESC
                """,
                (since, current_time.strftime("%Y-%m-%d %H:%M:%S")),
            ).fetchall()
            return {"reports": [dict(row) for row in rows], "shifts": []}

        rows = conn.execute(
            f"""
            SELECT district, gross_income, tips, fuel_cost, commission_cost,
                   maintenance_cost, other_cost, rental_cost, insurance_cost,
                   tax_cost, depreciation_cost, charging_cost, connectivity_cost,
                   hours_worked, distance_km, orders_count, orders_count_known,
                   started_at, vehicle_type, timestamp, work_date, cash_expenses_known
            FROM work_shifts
            WHERE user_id = ?
              AND work_type = ?
              AND district IS NOT NULL
              AND (cash_expenses_known = 1 OR orders_count_known = 1)
              AND hours_worked > 0
              AND {SHIFT_PERIOD_SQL} >= ?
              AND {SHIFT_PERIOD_SQL} <= ?
            ORDER BY {SHIFT_PERIOD_SQL} DESC
            """,
            (
                user_id,
                work_type,
                since,
                current_time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchall()
        # Смены, которые не попадут в прогноз, считаем отдельно: иначе
        # пользователь не понимает, почему его смена «не видна» (ТЗ, п. 8).
        counts = conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN district IS NULL OR district = '' THEN 1 ELSE 0 END)
                    AS no_district,
                SUM(CASE WHEN district IS NOT NULL AND district <> ''
                              AND hours_worked <= 0 THEN 1 ELSE 0 END)
                    AS no_hours,
                SUM(CASE WHEN district IS NOT NULL AND district <> ''
                              AND hours_worked > 0
                              AND orders_count_known = 0 THEN 1 ELSE 0 END)
                    AS orders_count_unknown
            FROM work_shifts
            WHERE user_id = ? AND work_type = ?
              AND {SHIFT_PERIOD_SQL} >= ?
              AND {SHIFT_PERIOD_SQL} <= ?
            """,
            (
                user_id,
                work_type,
                since,
                current_time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchone()
        other_direction = conn.execute(
            f"""
            SELECT COUNT(*) FROM work_shifts
            WHERE user_id = ? AND work_type <> ?
              AND {SHIFT_PERIOD_SQL} >= ?
            """,
            (user_id, work_type, since),
        ).fetchone()[0]
        return {
            "reports": [],
            "shifts": [dict(row) for row in rows],
            "excluded": {
                "no_district": int(counts["no_district"] or 0),
                "no_hours": int(counts["no_hours"] or 0),
                "orders_count_unknown": int(counts["orders_count_unknown"] or 0),
            },
            "other_direction_shifts": int(other_direction or 0),
        }


def get_driver_directions(user_id: int) -> List[str]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        rows = conn.execute(
            """
            SELECT work_type
            FROM driver_profiles
            WHERE user_id = ?
            ORDER BY rowid
            """,
            (user_id,),
        ).fetchall()
    return [row[0] for row in rows]


def add_driver_direction(user_id: int, work_type: str) -> bool:
    if work_type not in {"taxi", "courier"}:
        raise ValueError("Unsupported work type")
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO driver_profiles (user_id, work_type, updated_at)
                VALUES (?, ?, ?)
                """,
                (
                    user_id,
                    work_type,
                    get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
    return cursor.rowcount == 1


def get_notification_preferences(user_id: int) -> Dict:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO notification_preferences (user_id, city_events)
                VALUES (?, 0)
                """,
                (user_id,),
            )
        row = conn.execute(
            "SELECT * FROM notification_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    preferences = dict(row)
    try:
        preferences["watched_districts"] = json.loads(
            preferences.get("watched_districts") or "[]"
        )
    except (TypeError, ValueError):
        preferences["watched_districts"] = []
    for field in NOTIFICATION_BOOLEAN_FIELDS:
        preferences[field] = bool(preferences[field])
    return preferences


def save_notification_preferences(user_id: int, preferences: Dict) -> None:
    fields = (
        *NOTIFICATION_BOOLEAN_FIELDS, "frequency", "quiet_start", "quiet_end",
        "watched_districts", "work_start", "work_end",
    )
    values = [
        int(preferences[field]) if field in NOTIFICATION_BOOLEAN_FIELDS
        else json.dumps(preferences[field], ensure_ascii=False)
        if field == "watched_districts"
        else preferences[field]
        for field in fields
    ]
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                f"""
                INSERT INTO notification_preferences (
                    user_id, {", ".join(fields)}
                )
                VALUES (?, {", ".join("?" for _ in fields)})
                ON CONFLICT(user_id) DO UPDATE SET
                    {", ".join(f"{field} = excluded.{field}" for field in fields)}
                """,
                (user_id, *values),
            )


NOTIFICATION_RECIPIENT_FIELDS = (
    "demand_changes",
    "promising_areas",
    "weather_changes",
    "city_events",
    "traffic_events",
    "personal_recommendations",
    "financial_reminders",
    "watched_districts",
)


def get_notification_recipients() -> List[Dict]:
    """Пользователи с профилем и настройками уведомлений (ТЗ, п. 16)."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO notification_preferences (user_id, city_events)
                SELECT user_id, 0 FROM driver_profiles
                """
            )
        rows = conn.execute(
            f"""
            SELECT p.user_id AS user_id,
                   p.work_type AS work_type,
                   {", ".join(f"n.{field} AS {field}" for field in NOTIFICATION_RECIPIENT_FIELDS)},
                   n.frequency AS frequency,
                   n.quiet_start AS quiet_start,
                   n.quiet_end AS quiet_end,
                   n.work_start AS work_start,
                   n.work_end AS work_end
            FROM driver_profiles p
            JOIN notification_preferences n ON n.user_id = p.user_id
            JOIN users u ON u.user_id = p.user_id AND COALESCE(u.is_active, 1) = 1
            """
        ).fetchall()
    recipients = []
    for row in rows:
        record = dict(row)
        for field in NOTIFICATION_BOOLEAN_FIELDS:
            record[field] = bool(record[field])
        try:
            record["watched_districts"] = json.loads(
                record.get("watched_districts") or "[]"
            )
        except (TypeError, ValueError):
            record["watched_districts"] = []
        recipients.append(record)
    return recipients


def get_last_notification_at(user_id: int, kind: str) -> str | None:
    """Когда пользователю последний раз уходило уведомление этого вида."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            "SELECT MAX(sent_at) FROM notifications WHERE user_id = ? AND kind = ?",
            (user_id, kind),
        ).fetchone()
    return row[0] if row and row[0] else None


def notification_was_sent(user_id: int, kind: str, payload: str) -> bool:
    """Check whether a specific one-time notification payload was sent."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM notifications
            WHERE user_id = ? AND kind = ? AND payload = ?
            LIMIT 1
            """,
            (user_id, kind, payload),
        ).fetchone()
    return row is not None


def log_notification(
    user_id: int,
    kind: str,
    text: str,
    sent_at: str,
    payload: str = "",
) -> None:
    """Сохраняет факт отправки — история уведомлений и защита от повторов."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO notifications (user_id, kind, text, sent_at, payload)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, kind, text, sent_at, payload),
            )


def has_active_paid_subscription(user_id: int, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        row = conn.execute(
            "SELECT 1 FROM user_subscriptions WHERE user_id = ? AND paid_until > ?",
            (user_id, current_time),
        ).fetchone()
    return row is not None


def get_courier_planner_preferences(user_id: int, work_type: str = "courier") -> Dict | None:
    table = {"courier": "courier_planner_preferences", "taxi": "taxi_planner_preferences"}[work_type]
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f"""SELECT district, vehicle_type, start_hour, end_hour
               FROM {table} WHERE user_id = ?""", (user_id,),
        ).fetchone()
    return dict(row) if row else None


def save_courier_planner_preferences(user_id: int, preferences: Dict, work_type: str = "courier") -> bool:
    table = {"courier": "courier_planner_preferences", "taxi": "taxi_planner_preferences"}[work_type]
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        cursor = conn.execute(
            f"""INSERT INTO {table} (user_id, district, vehicle_type, start_hour, end_hour)
               SELECT user_id, ?, ?, ?, ? FROM users WHERE user_id = ? AND is_active = 1
               ON CONFLICT(user_id) DO UPDATE SET district = excluded.district,
                  vehicle_type = excluded.vehicle_type, start_hour = excluded.start_hour,
                  end_hour = excluded.end_hour""",
            (preferences["district"], preferences["vehicle_type"],
             preferences["start_hour"], preferences["end_hour"], user_id),
        )
    return cursor.rowcount == 1


def get_courier_planner_shifts(user_id: int, district: str, vehicle_type: str, since: datetime,
                               work_type: str = "courier") -> List[Dict]:
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT started_at, timestamp, hours_worked, orders_count, orders_count_known,
                      CASE WHEN cash_expenses_known = 1 THEN
                      gross_income + tips - fuel_cost - commission_cost - maintenance_cost - other_cost
                          - rental_cost - insurance_cost - tax_cost - charging_cost - connectivity_cost END AS net_income,
                      CASE WHEN cash_expenses_known = 1 AND depreciation_cost > 0 THEN
                      gross_income + tips - fuel_cost - commission_cost - maintenance_cost - other_cost
                          - rental_cost - insurance_cost - tax_cost - charging_cost - connectivity_cost - depreciation_cost END AS economic_income
               FROM work_shifts WHERE user_id = ? AND work_type = ?
                   AND district = ? AND vehicle_type = ? AND source <> 'screenshot_orders'
                   AND started_at >= ? ORDER BY started_at DESC""",
            (user_id, work_type, district, vehicle_type, since.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchall()
    return [dict(row) for row in rows]


class OrderRewardConflict(ValueError):
    """The account is not eligible for the requested reward action."""


class OrderRewardAccountUnavailable(Exception):
    """The user account was disabled or removed before reward processing."""


def order_reward_snapshot(user_id: int, action: str | None = None, enabled: bool = False) -> Dict:
    """Read eligibility and update this account's one-time reward atomically."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if action else "BEGIN")
        if not conn.execute(
            """SELECT 1 FROM users WHERE user_id = ? AND COALESCE(is_active, 1) = 1
               AND onboarding_complete = 1 AND trim(preferred_name) <> ''""",
            (user_id,),
        ).fetchone():
            raise OrderRewardAccountUnavailable()
        count = conn.execute(
            """SELECT COUNT(*) FROM financial_orders WHERE user_id = ?
               AND status = 'completed' AND gross_payment_amount_kopeks > 0
               AND accounting_status IN ('counted', 'included')""",
            (user_id,),
        ).fetchone()[0]
        claimed_at, redeemed_at, frame_enabled = conn.execute(
            "SELECT claimed_at, redeemed_at, frame_enabled FROM order_rewards WHERE user_id = ?",
            (user_id,),
        ).fetchone() or (None, None, False)
        eligible = count >= ORDER_REWARD_TARGET
        if action in ("claim", "redeem") and not eligible:
            raise OrderRewardConflict("not_enough_orders")
        if action == "claim" and claimed_at is None:
            claimed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO order_rewards (user_id, claimed_at) VALUES (?, ?)",
                (user_id, claimed_at),
            )
        if action == "redeem":
            if claimed_at is None:
                raise OrderRewardConflict("reward_not_claimed")
            if redeemed_at is None:
                redeemed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                frame_enabled = True
                conn.execute(
                    "UPDATE order_rewards SET redeemed_at = ?, frame_enabled = 1 WHERE user_id = ?",
                    (redeemed_at, user_id),
                )
                conn.execute("UPDATE reward_journey_preferences SET frame_id = NULL WHERE user_id = ?", (user_id,))
        if action == "frame":
            if enabled and (redeemed_at is None or not eligible):
                raise OrderRewardConflict("frame_unavailable")
            if redeemed_at is not None and enabled != frame_enabled:
                conn.execute(
                    "UPDATE order_rewards SET frame_enabled = ? WHERE user_id = ?",
                    (enabled, user_id),
                )
                frame_enabled = enabled
            if enabled:
                conn.execute("UPDATE reward_journey_preferences SET frame_id = NULL WHERE user_id = ?", (user_id,))

        balance = 0
        if claimed_at and eligible:
            balance = ORDER_REWARD_POINTS - (PROFILE_FRAME_COST if redeemed_at else 0)
        return {
            "count": count,
            "target": ORDER_REWARD_TARGET,
            "award": ORDER_REWARD_POINTS,
            "price": PROFILE_FRAME_COST,
            "balance": balance,
            "claimed_at": claimed_at,
            "redeemed_at": redeemed_at,
            "frame_enabled": bool(eligible and frame_enabled),
            "suspended": bool(claimed_at and not eligible),
        }


def _journey_progress(conn, user_id, today):
    """Use the same reconciliation and cash-expense data as the work journal."""
    orders = conn.execute(
        """SELECT work_date AS day, accounting_status, source, cash_cost_kopeks, distance_km
           FROM financial_orders WHERE user_id = ?
               AND status = 'completed' AND gross_payment_amount_kopeks > 0""",
        (user_id,),
    )
    cash_cost = " + ".join(field for field in SHIFT_EXPENSES if field != "depreciation_cost")
    shifts = conn.execute(
        f"""SELECT substr({SHIFT_PERIOD_SQL}, 1, 10) AS day, source, work_type, district, vehicle_type,
                   gross_income + tips AS gross, {cash_cost} AS expenses, cash_expenses_known,
                   hours_worked, orders_count, orders_count_known
            FROM financial_shifts WHERE user_id = ?""",
        (user_id,),
    )
    profiles = conn.execute(
        "SELECT work_type, weekly_income_goal FROM driver_profiles WHERE user_id = ?", (user_id,)
    ).fetchall()
    has_goal = any(row["weekly_income_goal"] > 0 for row in profiles) or bool(conn.execute(
        "SELECT 1 FROM work_goals WHERE user_id = ? AND active = 1 AND target_value > 0", (user_id,)
    ).fetchone())
    planner = conn.execute(
        "SELECT district, vehicle_type FROM courier_planner_preferences WHERE user_id = ?", (user_id,)
    ).fetchone()
    known_districts = set(config.MOSCOW_DISTRICTS)
    has_plan = bool(planner and planner["district"] in known_districts and planner["vehicle_type"])
    progress, weekly, districts = rewards_journey.journal_progress(
        today, orders, shifts, has_goal, has_plan, known_districts
    )
    return progress, weekly, {row["work_type"] for row in profiles}, districts


def reward_journey_snapshot(user_id: int, action: str | None = None, item_id: str | None = None) -> Dict:
    """Evaluate claims and preferences together with their evidence in one SQLite transaction."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE" if action else "BEGIN")
        if not conn.execute(
            """SELECT 1 FROM users WHERE user_id = ? AND COALESCE(is_active, 1) = 1
               AND onboarding_complete = 1 AND trim(preferred_name) <> ''""",
            (user_id,),
        ).fetchone():
            raise OrderRewardAccountUnavailable()
        progress, weekly, profiles, districts = _journey_progress(conn, user_id, get_moscow_time().date())
        claims = dict(conn.execute(
            "SELECT mission_id, claimed_at FROM reward_journey_claims WHERE user_id = ?", (user_id,)
        ))
        selected_id, frame_id = conn.execute(
            "SELECT selected_id, frame_id FROM reward_journey_preferences WHERE user_id = ?", (user_id,)
        ).fetchone() or (None, None)

        missions = rewards_journey.mission_snapshot(progress, claims, profiles)
        if action == "select" and item_id == "default":
            selected_id = None
        elif action in {"claim", "select"}:
            mission = next((entry for entry in missions if entry["id"] == item_id), None)
            if mission is None or not mission["selectable"]:
                raise OrderRewardConflict("mission_unavailable")
            if action == "select":
                selected_id = item_id
            elif mission["state"] not in {"ready", "claimed"}:
                raise OrderRewardConflict("mission_not_ready")
            elif mission["state"] == "ready":
                claimed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                conn.execute(
                    "INSERT INTO reward_journey_claims (user_id, mission_id, claimed_at) VALUES (?, ?, ?)",
                    (user_id, item_id, claimed_at),
                )
                mission.update(claimed_at=claimed_at, state="claimed")
        if action == "claim" and selected_id == item_id:
            selected_id = None
            conn.execute("UPDATE reward_journey_preferences SET selected_id = NULL WHERE user_id = ?", (user_id,))

        frames = rewards_journey.frame_snapshot(missions)
        available_frames = {frame["id"] for frame in frames if frame["unlocked"]}
        if action == "equip":
            if item_id != "default" and item_id not in available_frames:
                raise OrderRewardConflict("frame_unavailable")
            frame_id = None if item_id == "default" else item_id
            if frame_id:
                conn.execute("UPDATE order_rewards SET frame_enabled = 0 WHERE user_id = ?", (user_id,))
        if action in {"select", "equip"}:
            conn.execute(
                """INSERT INTO reward_journey_preferences (user_id, selected_id, frame_id)
                   VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET
                   selected_id = excluded.selected_id, frame_id = excluded.frame_id""",
                (user_id, selected_id, frame_id),
            )
        return {
            "missions": missions, "selected_id": selected_id, "frames": frames,
            "frame_id": frame_id if frame_id in available_frames else None, "weekly": weekly,
            "districts": districts,
        }


def export_user_data(user_id: int) -> Dict:
    """Return records owned by one Telegram user for a personal data export."""
    table_queries = {
        "profiles": ("driver_profiles", "user_id"),
        "activity_days": ("user_activity_days", "user_id"),
        "courier_planner_preferences": ("courier_planner_preferences", "user_id"),
        "taxi_planner_preferences": ("taxi_planner_preferences", "user_id"),
        "consents": ("consent_events", "user_id"),
        "policy_acknowledgements": ("policy_acknowledgements", "user_id"),
        "support_requests": ("support_requests", "user_id"),
        "support_status_history": ("support_request_events", "user_id"),
        "product_events": ("product_events", "user_id"),
        "notification_preferences": ("notification_preferences", "user_id"),
        "coefficients": ("coefficients", "user_id"),
        "shifts": ("work_shifts", "user_id"),
        "orders": ("work_orders", "user_id"),
        "order_candidates": ("work_order_candidates", "user_id"),
        "order_history": ("work_order_history", "user_id"),
        "reports": ("driver_reports", "user_id"),
        "subscriptions": ("user_subscriptions", "user_id"),
        "payments": ("telegram_star_payments", "user_id"),
        "yookassa_payments": ("yookassa_payments", "user_id"),
        "notifications": ("notifications", "user_id"),
        "reminder_history": ("document_reminder_log", "user_id"),
        "locations": ("locations", "user_id"),
        "goals": ("work_goals", "user_id"),
        "active_shifts": ("active_work_shifts", "user_id"),
        "activity_streaks": ("activity_streaks", "user_id"),
        "xp_events": ("xp_events", "user_id"),
        "achievements": ("user_achievements", "user_id"),
        "order_rewards": ("order_rewards", "user_id"),
        "reward_journey_claims": ("reward_journey_claims", "user_id"),
        "reward_journey_preferences": ("reward_journey_preferences", "user_id"),
        "task_progress": ("gamification_task_progress", "user_id"),
        "task_events": ("gamification_task_events", "user_id"),
        "shift_edit_history": ("work_shift_edit_log", "user_id"),
        "news_submissions": ("news_submissions", "user_id"),
    }
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        user = conn.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        result = {"user": dict(user) if user else None}
        for key, (table, owner_column) in table_queries.items():
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {owner_column} = ?",
                (user_id,),
            ).fetchall()
            if key == "orders":
                result[key] = [_public_work_order(row) for row in rows]
            elif key == "order_history":
                result[key] = []
                for row in rows:
                    event = _public_order_history(row)
                    for field in ("before_data", "after_data"):
                        event[field] = json.dumps(event[field], ensure_ascii=False)
                    result[key].append(event)
            elif key == "order_candidates":
                result[key] = [
                    {field: row[field] for field in ("id", "work_type", "status", "created_at", "expires_at")}
                    for row in rows
                ]
            else:
                private_fields = {
                    "support_status_history": {"staff_id"},
                    "shifts": {"request_key", "active_source_id"},
                    "subscriptions": {"yookassa_payment_method_id", "payment_method_id"},
                    "payments": {"invoice_payload", "telegram_payment_charge_id"},
                    "yookassa_payments": {"payment_method_id", "idempotence_key", "confirmation_url",
                                         "provider_payment_id", "promo_ambassador_user_id"},
                }.get(key, set())
                result[key] = [
                    {field: row[field] for field in row.keys() if field not in private_fields}
                    for row in rows
                ]
        result["account_admin_actions"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM user_admin_actions WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        ]
        runs = conn.execute(
            "SELECT * FROM forecast_runs WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        result["forecast_runs"] = [dict(row) for row in runs]
        result["forecast_evaluations"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT e.* FROM forecast_evaluations AS e
                JOIN forecast_runs AS r ON r.id = e.run_id
                WHERE r.user_id = ?
                """,
                (user_id,),
            ).fetchall()
        ]
    return result


def delete_user_data(user_id: int) -> None:
    """Erase application records owned by one user in a single transaction."""
    user_tables = (
        "coefficients", "locations", "user_activity_days", "work_shifts",
        "courier_planner_preferences", "taxi_planner_preferences",
        "consent_events", "policy_acknowledgements", "support_request_events", "support_requests",
        "product_events",
        "work_orders", "work_order_candidates", "work_order_history",
        "api_rate_limits", "driver_reports",
        "driver_profiles", "user_subscriptions", "payment_support_pending",
        "document_reminder_log", "telegram_star_payments",
        "yookassa_payments", "notifications",
        "notification_preferences",
        "work_goals", "active_work_shifts", "activity_streaks",
        "xp_events", "user_achievements", "order_rewards", "gamification_task_progress",
        "reward_journey_claims", "reward_journey_preferences",
        "gamification_task_events", "work_shift_edit_log", "news_submissions",
    )
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                """
                DELETE FROM user_admin_actions
                WHERE user_id = ? OR admin_user_id = ?
                """,
                (user_id, user_id),
            )
            conn.execute(
                """
                DELETE FROM forecast_evaluations
                WHERE run_id IN (SELECT id FROM forecast_runs WHERE user_id = ?)
                """,
                (user_id,),
            )
            conn.execute("DELETE FROM forecast_runs WHERE user_id = ?", (user_id,))
            for table in user_tables:
                conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))


def get_driver_profile(user_id: int, work_type: str | None = None) -> Dict:
    """Return one saved direction profile and document dates."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT u.first_name, u.last_name, u.preferred_name,
                   u.onboarding_complete, p.*,
                   EXISTS(SELECT 1 FROM ambassadors a WHERE a.user_id = u.user_id AND a.active = 1)
                       AS partner_enabled
            FROM users AS u
            LEFT JOIN driver_profiles AS p
              ON p.user_id = u.user_id
             AND (? IS NULL OR p.work_type = ?)
            WHERE u.user_id = ?
            ORDER BY p.rowid
            LIMIT 1
            """,
            (work_type, work_type, user_id),
        ).fetchone()
    if row is None:
        return {}
    profile = dict(row)
    profile["onboarding_complete"] = bool(profile["onboarding_complete"])
    if profile["user_id"] is None:
        profile.update({
            "work_type": "taxi",
            "vehicle_type": "",
            "vehicle_make": "",
            "vehicle_model": "",
            "city": "",
            "base_bonus_level": "",
            "vehicle_year": None,
            "fuel_type": "",
            "weekly_income_goal": 0,
            "reminders_enabled": 1,
            **{field: None for field in DOCUMENT_FIELDS},
        })
    profile["reminders_enabled"] = bool(profile["reminders_enabled"])
    return profile


def save_driver_profile(user_id: int, profile: Dict) -> None:
    """Insert or update a validated driver profile."""
    fields = (
        "work_type", "vehicle_type", "vehicle_make", "vehicle_model", "city",
        "base_bonus_level", "vehicle_year", "fuel_type", "weekly_income_goal",
        "reminders_enabled",
        *DOCUMENT_FIELDS,
    )
    values = [profile[field] for field in fields]
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            conn.execute(
                f"""
                INSERT INTO driver_profiles (
                    user_id, {", ".join(fields)}, updated_at
                )
                VALUES (?, {", ".join("?" for _ in fields)}, ?)
                ON CONFLICT(user_id, work_type) DO UPDATE SET
                    {", ".join(f"{field} = excluded.{field}" for field in fields)},
                    updated_at = excluded.updated_at
                """,
                (user_id, *values, get_moscow_time().strftime("%Y-%m-%d %H:%M:%S")),
            )
    work_type = profile["work_type"]
    award_gamification_xp(
        user_id,
        "transport_added",
        f"transport_added:{user_id}:{work_type}",
        work_type,
    )


def get_due_document_reminders(today: date) -> List[Dict]:
    """Return unsent document reminders due today for enabled driver profiles."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        profiles = conn.execute(
            """
            SELECT p.user_id, p.reminders_enabled,
                   p.medical_book_expiry, p.license_expiry, p.osago_expiry,
                   p.inspection_expiry, p.taxi_permit_expiry
            FROM driver_profiles AS p
            JOIN users AS u ON u.user_id = p.user_id
            LEFT JOIN notification_preferences AS n ON n.user_id = p.user_id
            WHERE p.reminders_enabled = 1 AND u.is_active = 1
              AND COALESCE(n.financial_reminders, 1) = 1
            """
        ).fetchall()
        sent = {
            (row["user_id"], row["document_key"], row["expiry_date"], row["days_before"])
            for row in conn.execute(
                """
                SELECT user_id, document_key, expiry_date, days_before
                FROM document_reminder_log
                """
            )
        }

    reminders = []
    pending = set(sent)
    for profile in profiles:
        for field, (document_key, label) in DOCUMENT_FIELDS.items():
            expiry_value = profile[field]
            if not expiry_value:
                continue
            expiry = date.fromisoformat(expiry_value)
            days_left = (expiry - today).days
            if days_left not in REMINDER_OFFSETS:
                continue
            key = (profile["user_id"], document_key, expiry_value, days_left)
            if key not in pending:
                reminders.append({
                    "user_id": profile["user_id"],
                    "document_key": document_key,
                    "document_label": label,
                    "expiry_date": expiry_value,
                    "days_left": days_left,
                })
                pending.add(key)
    return reminders


def log_document_reminder(reminder: Dict) -> bool:
    """Record a sent reminder once, keyed to its document expiry date."""
    with closing(sqlite3.connect(config.DB_PATH)) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO document_reminder_log (
                    user_id, document_key, expiry_date, days_before, sent_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    reminder["user_id"],
                    reminder["document_key"],
                    reminder["expiry_date"],
                    reminder["days_left"],
                    get_moscow_time().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            return cursor.rowcount == 1
