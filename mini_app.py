"""Telegram Mini App HTTP endpoints and Telegram initData verification."""

import asyncio
import html
import hashlib
import hmac
import json
import logging
import math
import sqlite3
import uuid
import time
from urllib.parse import urlparse
from datetime import date, datetime, time as datetime_time, timedelta
from pathlib import Path
from zipfile import BadZipFile
from urllib.parse import parse_qsl

from aiohttp import web

import courier_bonus
import config
import crowd_signals
import database
import courier_planner
import events
import legal_documents
import local_ocr_assets
import demand_forecasting
import external_factors
import heatmap
import subscriptions
import weather
import yookassa

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"
WEATHER_OPTIONS = {"", "Ясно", "Облачно", "Дождь", "Снег", "Туман", "Гроза"}
WORK_TYPES = {"taxi", "courier"}
VEHICLE_TYPES = {"", "car", "motorcycle", "bicycle", "scooter", "foot", "other"}
FUEL_TYPES = {"", "petrol", "diesel", "electric", "hybrid", "other"}
BASE_BONUS_LEVELS = {"", "bronze", "silver", "gold", "platinum"}
PERIODS = {"day", "week", "month"}
REPORT_CATEGORIES = {
    "taxi": {
        "high_demand", "low_demand", "airport_queue", "few_cars",
        "traffic", "accident", "road_closure",
    },
    "courier": {
        "high_demand", "low_activity", "many_orders", "long_wait",
        "few_couriers", "many_couriers",
        "restaurant_busy", "pickup_delay", "order_problem", "delivery_problem",
        "traffic", "accident", "road_closure",
    },
}
AMOUNT_FIELDS = {
    "gross_income",
    "tips",
    "fuel_cost",
    "commission_cost",
    "maintenance_cost",
    "other_cost",
    "rental_cost",
    "insurance_cost",
    "tax_cost",
    "depreciation_cost",
    "charging_cost",
    "connectivity_cost",
}
MAX_INIT_DATA_AGE_SECONDS = 24 * 60 * 60


def validate_init_data(init_data: str, bot_token: str, now: int | None = None) -> dict:
    """Validate Telegram Web App initData and return its decoded user."""
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("duplicate initData fields")
        received_hash = values.pop("hash")
        auth_date = int(values["auth_date"])
        current_time = int(time.time()) if now is None else now
        if auth_date > current_time + 60 or current_time - auth_date > MAX_INIT_DATA_AGE_SECONDS:
            raise ValueError("expired initData")

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )
        secret_key = hmac.new(
            b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
        ).digest()
        expected_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            raise ValueError("invalid initData hash")

        user = json.loads(values["user"])
        if not isinstance(user, dict) or type(user.get("id")) is not int:
            raise ValueError("invalid Telegram user")
        return user
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise web.HTTPUnauthorized(text="Telegram authorization is invalid or expired")


def _authenticated_user(request: web.Request) -> dict:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data:
        raise web.HTTPUnauthorized(text="Telegram authorization is required")
    return validate_init_data(init_data, config.BOT_TOKEN)


async def _require_feature(user: dict, feature: str) -> dict:
    access = await asyncio.to_thread(database.get_subscription_access, user["id"])
    if not subscriptions.has_feature(access["plan_id"], feature):
        raise web.HTTPPaymentRequired(
            text=f"This feature requires a higher plan: {feature}"
        )
    return access


async def _onboarded_user(request: web.Request) -> dict:
    user = _authenticated_user(request)
    if not await asyncio.to_thread(database.is_user_onboarded, user["id"]):
        raise web.HTTPForbidden(text="Complete your profile before using MOVENTA")
    access = await asyncio.to_thread(database.get_subscription_access, user["id"])
    if not access["active"]:
        raise web.HTTPPaymentRequired(text="A current subscription is required")
    return user


@web.middleware
async def api_rate_limit_middleware(
    request: web.Request,
    handler,
) -> web.StreamResponse:
    if not request.path.startswith("/api/") or request.path in {
        "/api/map-config",
        "/api/yookassa/webhook",
        "/api/news",
    }:
        return await handler(request)

    user = _authenticated_user(request)
    if not await asyncio.to_thread(database.is_user_active, user["id"]):
        raise web.HTTPForbidden(text="This account is disabled")
    resource = getattr(request.match_info.route, "resource", None)
    route = getattr(resource, "canonical", request.path)
    retry_after = await asyncio.to_thread(
        database.check_api_rate_limit,
        user["id"],
        f"{request.method} {route}",
        request.method in {"POST", "PUT", "PATCH", "DELETE"},
    )
    if retry_after is not None:
        raise web.HTTPTooManyRequests(
            text="Too many requests; try again shortly",
            headers={"Retry-After": str(retry_after)},
        )
    response = await handler(request)
    if response.status < 400 and request.path != "/api/privacy/delete":
        await asyncio.to_thread(database.record_user_activity, user["id"])
    return response


@web.middleware
async def static_no_store_middleware(
    request: web.Request,
    handler,
) -> web.StreamResponse:
    response = await handler(request)
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _admin_user(request: web.Request) -> dict:
    user = _authenticated_user(request)
    if user["id"] not in config.ADMIN_IDS:
        raise web.HTTPForbidden(text="Administrator access is required")
    return user


def _is_http_url(value: str, *, require_https: bool = False) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    schemes = {"https"} if require_https else {"http", "https"}
    return parsed.scheme in schemes and bool(parsed.netloc)


def _recommendations(work_type: str = "taxi") -> list[dict]:
    now = config.get_moscow_time()
    month_ago = config.moscow_time_str(timedelta(days=-30))

    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT district, coefficient
            FROM coefficients
            WHERE work_type = ? AND day_of_week = ?
              AND hour BETWEEN ? AND ?
              AND timestamp > ?
            ORDER BY timestamp DESC
            """,
            (work_type, now.weekday(), max(0, now.hour - 2), min(23, now.hour + 2), month_ago),
        ).fetchall()
    finally:
        conn.close()

    district_values: dict[str, list[float]] = {}
    for row in rows:
        district_values.setdefault(row["district"], []).append(row["coefficient"])

    result = []
    valid_districts = set(config.MOSCOW_DISTRICTS)
    for district, coefficients in district_values.items():
        if district in valid_districts and len(coefficients) >= 3:
            result.append({
                "district": district,
                "avg_coefficient": round(sum(coefficients) / len(coefficients), 2),
                "max_coefficient": round(max(coefficients), 2),
                "data_points": len(coefficients),
                "reliability": min(round(len(coefficients) * 10), 100),
            })
    return sorted(result, key=lambda item: item["avg_coefficient"], reverse=True)[:7]


async def legal_document(request: web.Request) -> web.Response:
    name = request.match_info["document"]
    if name not in legal_documents.DOCUMENTS:
        raise web.HTTPNotFound()
    document = await asyncio.to_thread(legal_documents.load_document, name)
    headers = {"Cache-Control": "no-store"}
    if document is None:
        return web.Response(status=503, text="Документ пока недоступен.", headers=headers)
    title = html.escape(document["title"])
    version = html.escape(document["version"])
    effective_date = html.escape(document["effective_date"])
    body = html.escape(document["text"])
    return web.Response(
        text=f'<!doctype html><html lang="ru"><meta charset="utf-8">'
             f'<meta name="viewport" content="width=device-width, initial-scale=1">'
             f'<title>{title}</title><h1>{title}</h1><p>Версия {version} · {effective_date}</p>'
             f'<div style="white-space: pre-wrap">{body}</div></html>',
        content_type="text/html", headers=headers,
    )


async def legal_index(_request: web.Request) -> web.Response:
    labels = {"terms": "Пользовательское соглашение", "privacy": "Политика обработки данных",
              "geolocation": "Геолокация", "ocr": "Распознавание скриншотов", "marketing": "Реклама"}
    links = "".join(f'<li><a href="/legal/{key}">{label}</a></li>' for key, label in labels.items())
    return web.Response(
        text='<!doctype html><html lang="ru"><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width, initial-scale=1">'
             f'<title>Правовая информация MOVENTA</title><h1>Правовая информация</h1><ul>{links}</ul></html>',
        content_type="text/html", headers={"Cache-Control": "no-store"},
    )


async def privacy_consents(request: web.Request) -> web.Response:
    user_id = _authenticated_user(request)["id"]
    documents = ("terms", "privacy", *legal_documents.OPTIONAL_CONSENTS)
    headers = {"Cache-Control": "no-store"}
    if request.method == "GET":
        result = {}
        for name in documents:
            document = await asyncio.to_thread(legal_documents.load_document, name)
            version = document["version"] if document else None
            last = await asyncio.to_thread(database.last_consent, user_id, name)
            accepted = bool(version and last == (version, "accepted"))
            if name == "privacy":
                accepted = bool(version and await asyncio.to_thread(database.policy_acknowledged, user_id, version))
            result[name] = {
                "version": version, "accepted": accepted,
                "effective_date": document["effective_date"] if document else None,
                "revocable_version": last[0] if last and last[1] == "accepted"
                    and name in legal_documents.OPTIONAL_CONSENTS else None,
                "revoked": bool(last and last[1] == "revoked"),
            }
        return web.json_response(result, headers=headers)
    payload = await _order_json(request)
    name, action, version = payload.get("document"), payload.get("action"), payload.get("version")
    if name not in documents or not isinstance(version, str):
        raise web.HTTPBadRequest()
    if action == "revoked" and name in legal_documents.OPTIONAL_CONSENTS:
        ok = await asyncio.to_thread(database.save_consent, user_id, name, version, action)
    elif (action == "acknowledged" and name == "privacy") or (action == "accepted" and name != "privacy"):
        document = await asyncio.to_thread(legal_documents.load_document, name)
        if not document or document["version"] != version:
            raise web.HTTPConflict(text="Document version has changed or is unavailable")
        if name == "privacy":
            ok = await asyncio.to_thread(database.acknowledge_policy, user_id, version)
        else:
            ok = await asyncio.to_thread(database.save_consent, user_id, name, version, action)
    else:
        raise web.HTTPBadRequest()
    if not ok:
        raise web.HTTPConflict(text="Consent state has changed or profile is unavailable")
    return web.json_response({"ok": True}, headers=headers)


async def support_request(request: web.Request) -> web.Response:
    user_id = _authenticated_user(request)["id"]
    headers = {"Cache-Control": "no-store"}
    if request.method == "GET":
        cases = await asyncio.to_thread(database.support_requests, user_id)
        return web.json_response({"requests": cases, "contact": config.GENERAL_SUPPORT_URL,
                                  "staff": user_id in config.LEGAL_SUPPORT_IDS}, headers=headers)
    payload = await _order_json(request)
    category = payload.get("category")
    if set(payload) != {"category"} or category not in ("app", "forecast", "data", "deletion", "other"):
        raise web.HTTPBadRequest(text="Choose a category and omit personal details")
    case_id = await asyncio.to_thread(database.submit_support_request, user_id, category)
    return web.json_response({"id": case_id}, status=201, headers=headers)


async def admin_support_request(request: web.Request) -> web.Response:
    staff_id = _authenticated_user(request)["id"]
    if staff_id not in config.LEGAL_SUPPORT_IDS:
        raise web.HTTPForbidden()
    headers = {"Cache-Control": "no-store"}
    if request.method == "GET":
        cases = await asyncio.to_thread(database.support_requests, None)
        return web.json_response({"requests": cases}, headers=headers)
    payload = await _order_json(request)
    status = payload.get("status")
    if status not in ("in_review", "closed"):
        raise web.HTTPBadRequest()
    if not await asyncio.to_thread(database.set_support_status, staff_id, int(request.match_info["id"]), status):
        raise web.HTTPConflict()
    return web.json_response({"ok": True}, headers=headers)


async def recommendation_open(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await asyncio.to_thread(database.record_recommendation_open, user["id"])
    return web.json_response({"ok": True})


async def index(_request: web.Request) -> web.FileResponse:
    response = web.FileResponse(STATIC_DIR / "index.html")
    response.headers["Cache-Control"] = "no-store"
    return response
def _build_district_groups(
    market_stats: dict,
    report_stats: dict | None = None,
) -> list[dict]:
    report_stats = report_stats or {}
    return [
        {
            "name": okrug,
            "districts": [
                {
                    "name": district,
                    **market_stats.get(district, {
                        "avg_coefficient": None,
                        "records": 0,
                        "last_update": None,
                    }),
                    **report_stats.get(district, {
                        "report_count": 0,
                        "reporters": 0,
                        "last_report_update": None,
                        "report_categories": [],
                    }),
                }
                for district in districts
            ],
        }
        for okrug, districts in config.MOSCOW_DISTRICTS_BY_OKRUG.items()
    ]


async def district_catalog(_request: web.Request) -> web.Response:
    user = await _onboarded_user(_request)
    await _require_feature(user, "map")
    work_type = _request.query.get("work_type", "taxi")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    market_stats = await asyncio.to_thread(database.get_market_district_stats, work_type)
    report_stats = await asyncio.to_thread(
        database.get_driver_report_district_stats,
        work_type,
    )
    return web.json_response(
        {"district_groups": _build_district_groups(market_stats, report_stats)},
        headers={"Cache-Control": "no-store"},
    )


async def map_config(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "map")
    return web.json_response(
        {"yandex_maps_api_key": config.YANDEX_MAPS_API_KEY},
        headers={"Cache-Control": "no-store"},
    )


def _period_start(period: str) -> datetime:
    now = config.get_moscow_time()
    if period == "day":
        date = now.date()
    elif period == "week":
        date = now.date() - timedelta(days=now.weekday())
    else:
        date = now.date().replace(day=1)
    return datetime.combine(date, datetime_time.min)


async def city_weather(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "weather")
    conditions = await asyncio.to_thread(weather.get_weather)
    return web.json_response(
        conditions,
        headers={"Cache-Control": "no-store"},
    )


def _courier_planner_context(district: str, day: date, now: datetime) -> dict:
    food = (external_factors.load_poi_density().get(district) or {}).get("food", 0)
    context = {"poi_food_present": isinstance(food, (int, float)) and food > 0, "events": []}
    try:
        point = json.loads((STATIC_DIR / "district-centers.json").read_text(encoding="utf-8"))["districts"][district]
    except (OSError, ValueError, KeyError):
        return context
    day_start = datetime.combine(day, datetime_time.min)
    for event in events.load_events():
        start, end = events.event_window(event)
        try:
            checked = date.fromisoformat(event["source_checked_at"])
            distance = external_factors.haversine_km(
                float(point["lat"]), float(point["lon"]), float(event["lat"]), float(event["lon"]),
            )
        except (KeyError, ValueError, TypeError):
            continue
        if (
            start and end and end > max(now, day_start) and start < day_start + timedelta(days=1)
            and 0 <= (now.date() - checked).days <= 7 and distance <= 1.2
            and isinstance(event.get("source_url"), str)
            and _is_http_url(event["source_url"], require_https=True)
            and isinstance(event.get("title"), str)
        ):
            context["events"].append({
                "title": event["title"], "start": start.isoformat(), "source_url": event["source_url"],
            })
    context["events"] = sorted(context["events"], key=lambda item: item["start"])[:3]
    return context


async def courier_shift_planner(request: web.Request) -> web.Response:
    return await _shift_planner(request, "courier")


async def taxi_shift_planner(request: web.Request) -> web.Response:
    return await _shift_planner(request, "taxi")


async def _shift_planner(request: web.Request, work_type: str) -> web.Response:
    if not (config.TAXI_PLANNER_ENABLED if work_type == "taxi" else config.COURIER_PLANNER_ENABLED):
        raise web.HTTPNotFound()
    user = await _onboarded_user(request)
    user_id = user["id"]
    if work_type not in await asyncio.to_thread(database.get_driver_directions, user_id):
        raise web.HTTPForbidden(text=f"A {work_type} profile is required")
    headers = {"Cache-Control": "no-store"}
    if request.method == "PUT":
        payload = await _order_json(request)
        if set(payload) != {"district", "vehicle_type", "start_hour", "end_hour"}:
            raise web.HTTPBadRequest(text="Choose district, vehicle and available hours")
        district, vehicle = payload["district"], payload["vehicle_type"]
        start, end = payload["start_hour"], payload["end_hour"]
        if (
            not isinstance(district, str) or district not in config.MOSCOW_DISTRICTS
            or vehicle not in (("car",) if work_type == "taxi" else courier_planner.VEHICLES)
            or type(start) is not int or type(end) is not int or not 0 <= start < end <= 24
        ):
            raise web.HTTPBadRequest(text="Choose a known district and hours within one day")
        if not await asyncio.to_thread(database.save_courier_planner_preferences, user_id, payload, work_type):
            raise web.HTTPConflict(text="Profile is unavailable")
        return web.json_response({"preferences": payload}, headers=headers)

    day = request.query.get("day", "today")
    if day not in ("today", "tomorrow"):
        raise web.HTTPBadRequest(text="Choose today or tomorrow")
    now = config.get_moscow_time()
    offset = int(day == "tomorrow")
    prefs = await asyncio.to_thread(database.get_courier_planner_preferences, user_id, work_type)
    if not prefs:
        profile = await asyncio.to_thread(database.get_driver_profile, user_id, work_type)
        result = courier_planner.build_plan(None, [], now, offset, work_type=work_type)
        result["default_vehicle"] = "car" if work_type == "taxi" else profile.get("vehicle_type") or ""
        return web.json_response(result, headers=headers)
    rows, meteo, context = await asyncio.gather(
        asyncio.to_thread(database.get_courier_planner_shifts, user_id, prefs["district"],
                          prefs["vehicle_type"], now - timedelta(days=courier_planner.HISTORY_DAYS + 1), work_type),
        asyncio.to_thread(external_factors.get_weather),
        asyncio.to_thread(_courier_planner_context, prefs["district"], now.date() + timedelta(days=offset), now),
    )
    result = courier_planner.build_plan(prefs, rows, now, offset, weather=meteo, context=context, work_type=work_type)
    if work_type == "taxi":
        result["context"].pop("poi_food_present", None)
    return web.json_response(result, headers=headers)


async def overview_insights(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    work_type = request.query.get("work_type")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    result = await asyncio.to_thread(
        database.get_overview_insights, user["id"], work_type, config.get_moscow_time().date()
    )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def dashboard(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    access = await asyncio.to_thread(database.get_subscription_access, user["id"])
    work_type = request.query.get("work_type", "taxi")
    period = request.query.get("period", "week")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    if period not in PERIODS:
        raise web.HTTPBadRequest(text="Choose day, week, or month")

    courier_order_demand = []
    if work_type == "courier":
        courier_order_demand = await asyncio.to_thread(
            database.get_courier_ocr_demand, user["id"], config.get_moscow_time(),
        )

    if not subscriptions.has_feature(access["plan_id"], "forecast"):
        summary, profile = await asyncio.gather(
            asyncio.to_thread(
                database.get_work_summary,
                user["id"],
                work_type,
                _period_start(period),
            ),
            asyncio.to_thread(
                database.get_driver_profile,
                user["id"],
                work_type,
            ),
        )
        order_summary = await asyncio.to_thread(
            database.get_work_orders_summary,
            user["id"],
            work_type,
            _period_start(period),
        )
        weekly_summary = summary
        if period != "week":
            weekly_summary = await asyncio.to_thread(
                database.get_work_summary,
                user["id"],
                work_type,
                _period_start("week"),
            )
        summary = _summary_for_plan(summary, access["plan_id"])
        return web.json_response({
            "user": {
                "first_name": profile.get("preferred_name") or user.get("first_name", ""),
                "username": user.get("username", ""),
            },
            "work_type": work_type,
            "period": period,
            "summary": summary,
            "order_summary": order_summary,
            "courier_order_demand": courier_order_demand,
            "weekly_goal": {
                "target": profile.get("weekly_income_goal") or 0,
                "net_income": weekly_summary["net_income"],
            },
            "recommendations": None,
            "forecast": None,
            "district_groups": [],
            "plan_access": access,
        })

    (
        summary,
        recommendations,
        market_stats,
        forecast_inputs,
        live_factors,
        report_stats,
        profile,
        order_summary,
    ) = await asyncio.gather(
        asyncio.to_thread(
            database.get_work_summary,
            user["id"],
            work_type,
            _period_start(period),
        ),
        asyncio.to_thread(_recommendations, work_type),
        asyncio.to_thread(database.get_market_district_stats, work_type),
        asyncio.to_thread(
            database.get_demand_forecast_inputs,
            user["id"],
            work_type,
        ),
        asyncio.to_thread(external_factors.load_live_factors),
        asyncio.to_thread(
            database.get_driver_report_district_stats,
            work_type,
        ),
        asyncio.to_thread(
            database.get_driver_profile,
            user["id"],
            work_type,
        ),
        asyncio.to_thread(
            database.get_work_orders_summary,
            user["id"],
            work_type,
            _period_start(period),
        ),
    )
    forecast_inputs["vehicle_type"] = profile.get("vehicle_type") or ""
    # Сообщения водителей превращаем в множитель к баллу (ТЗ, п. 9.2, 10, 14)
    live_factors["reports"] = crowd_signals.district_multipliers(
        report_stats, config.get_moscow_time(), work_type=work_type
    )
    live_factors["report_details"] = report_stats
    forecast = await asyncio.to_thread(
        demand_forecasting.build_forecast,
        work_type,
        forecast_inputs,
        factors=live_factors,
    )
    if not subscriptions.has_feature(access["plan_id"], "long_forecast"):
        forecast["horizons_minutes"] = [30, 60]
        # Apply the entitlement to every forecast payload, not just the
        # citywide cards. Nearby and map data must not expose paid scores.
        for collection in ("items", "after_delivery_candidates"):
            for item in forecast.get(collection, []):
                for key in ("horizons", "ranking_horizons"):
                    horizons = item.get(key)
                    if isinstance(horizons, dict):
                        horizons.pop("120", None)
    summary = _summary_for_plan(summary, access["plan_id"])
    forecast_event_key = (
        f"forecast_view:{user['id']}:{work_type}:"
        f"{config.get_moscow_time().strftime('%Y-%m-%d')}"
    )
    await asyncio.to_thread(
        database.award_gamification_xp,
        user["id"],
        "forecast_view",
        forecast_event_key,
        work_type,
    )
    await asyncio.to_thread(
        database.update_gamification_task,
        user["id"],
        "forecast_view",
        work_type,
        forecast_event_key,
    )
    await asyncio.to_thread(
        database.record_forecast_snapshot,
        user["id"],
        work_type,
        forecast,
    )
    await asyncio.to_thread(database.evaluate_forecast_snapshots)
    coefficient_stats = await asyncio.to_thread(database.get_user_stats, user["id"], work_type)
    weekly_summary = summary
    if period != "week":
        weekly_summary = await asyncio.to_thread(
            database.get_work_summary,
            user["id"],
            work_type,
            _period_start("week"),
        )
    report_stats = await asyncio.to_thread(
        database.get_driver_report_district_stats,
        work_type,
    )
    district_groups = _build_district_groups(market_stats, report_stats)
    return web.json_response({
        "user": {
            "first_name": profile.get("preferred_name") or user.get("first_name", ""),
            "username": user.get("username", ""),
        },
        "work_type": work_type,
        "period": period,
        "summary": summary,
        "order_summary": order_summary,
        "courier_order_demand": courier_order_demand,
        "weekly_goal": {
            "target": profile.get("weekly_income_goal") or 0,
            "net_income": weekly_summary["net_income"],
        },
        "coefficient_stats": {
            "total_records": coefficient_stats.get("total_records", 0) or 0,
            "avg_coefficient": round(coefficient_stats.get("avg_coef") or 0, 2),
        },
        "recommendations": recommendations,
        "forecast": forecast,
        "district_groups": district_groups,
        "plan_access": access,
    })


def _summary_for_plan(summary: dict, plan_id: str) -> dict:
    result = dict(summary)
    if not subscriptions.has_feature(plan_id, "advanced_analytics"):
        result["chart"] = []
        result["weekday_efficiency"] = []
        result["courier_insights"] = {}
        result["hourly_income_change"] = None
        result["previous_period_shifts"] = 0
        result["previous_period_hours_worked"] = 0
    return result


def _validated_amount(payload: dict, field: str, maximum: float = 1_000_000) -> float:
    value = payload.get(field, 0)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= maximum
    ):
        raise web.HTTPBadRequest(text=f"{field} must be between 0 and {maximum}")
    return round(float(value), 2)


def _yookassa_payment_expired(payment: dict) -> bool:
    expires_at = payment.get("expires_at")
    if expires_at is None:
        return False
    if not isinstance(expires_at, str) or not expires_at:
        raise ValueError("Invalid YooKassa payment expiration time")
    try:
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Invalid YooKassa payment expiration time") from exc
    if expires.tzinfo is None:
        raise ValueError("YooKassa payment expiration time has no timezone")
    return expires.timestamp() <= time.time()


def _parse_shift_started_at(
    value: object,
    allow_older_than: str | None = None,
) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise web.HTTPBadRequest(text="started_at must be a local date and time")
    try:
        parsed_start = datetime.fromisoformat(value)
    except ValueError:
        raise web.HTTPBadRequest(text="started_at must be a local date and time")
    if parsed_start.tzinfo is None:
        parsed_start = parsed_start.replace(tzinfo=config.MOSCOW_TZ)
    parsed_start = parsed_start.astimezone(config.MOSCOW_TZ)
    now = config.get_moscow_time().replace(tzinfo=config.MOSCOW_TZ)
    if parsed_start > now + timedelta(minutes=5):
        raise web.HTTPBadRequest(text="started_at cannot be in the future")
    if (
        parsed_start < now - timedelta(days=180)
        and (
            not allow_older_than
            or parsed_start.strftime("%Y-%m-%d %H:%M") != allow_older_than[:16]
        )
    ):
        raise web.HTTPBadRequest(text="started_at cannot be older than 180 days")
    return parsed_start.strftime("%Y-%m-%d %H:%M:%S")


def _parse_shift_work_date(
    value: object,
    allow_older_than: str | None = None,
) -> str:
    if value in (None, ""):
        parsed_date = config.get_moscow_time().date()
    elif not isinstance(value, str):
        raise web.HTTPBadRequest(text="work_date must be a calendar date")
    else:
        try:
            parsed_date = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            raise web.HTTPBadRequest(text="work_date must be a calendar date")
        if parsed_date.isoformat() != value:
            raise web.HTTPBadRequest(text="work_date must be a calendar date")

    today = config.get_moscow_time().date()
    if parsed_date > today:
        raise web.HTTPBadRequest(text="work_date cannot be in the future")
    if (
        parsed_date < today - timedelta(days=180)
        and parsed_date.isoformat() != (allow_older_than or "")[:10]
    ):
        raise web.HTTPBadRequest(text="work_date cannot be older than 180 days")
    return parsed_date.isoformat()


async def set_active_work_profile(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if (
        not isinstance(payload, dict)
        or set(payload) != {"work_type"}
        or payload.get("work_type") not in WORK_TYPES
    ):
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    directions = await asyncio.to_thread(database.get_driver_directions, user["id"])
    if payload["work_type"] not in directions:
        raise web.HTTPNotFound(text="This work direction is not set up")
    await asyncio.to_thread(
        database.set_active_work_profile,
        user["id"],
        payload["work_type"],
    )
    return web.json_response({"saved": True, "work_type": payload["work_type"]})


async def get_gamification(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    summary = await asyncio.to_thread(
        database.get_gamification_summary,
        user["id"],
    )
    return web.json_response(summary)


async def rewards(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    action = request.match_info.get("action")
    enabled = False
    if action == "frame":
        payload = await _order_json(request)
        if set(payload) != {"enabled"} or not isinstance(payload["enabled"], bool):
            raise web.HTTPBadRequest(text="Expected a frame preference")
        enabled = payload["enabled"]
    headers = {"Cache-Control": "no-store"}
    try:
        result = await asyncio.to_thread(database.order_reward_snapshot, user["id"], action, enabled)
    except database.OrderRewardAccountUnavailable:
        raise web.HTTPForbidden(text="This account is unavailable", headers=headers)
    except database.OrderRewardConflict as exc:
        return web.json_response({"reason": str(exc)}, status=409, headers=headers)
    return web.json_response(result, headers=headers)


async def reward_journey_cache_control(request: web.Request, response: web.StreamResponse) -> None:
    if request.path == "/api/rewards/journey" or request.path.startswith("/api/rewards/journey/"):
        response.headers["Cache-Control"] = "no-store"


async def reward_journey(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    action = request.match_info.get("action")
    item_id = None
    if action:
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="A JSON object is required")
        try:
            # Preserve the top-level pairs so repeated keys cannot hide extra input.
            payload = await request.json(loads=lambda raw: json.loads(raw, object_pairs_hook=tuple))
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            raise web.HTTPBadRequest(text="A JSON object is required")
        if (not isinstance(payload, tuple) or len(payload) != 1 or payload[0][0] != "id"
                or not isinstance(payload[0][1], str) or not 1 <= len(payload[0][1]) <= 64):
            raise web.HTTPBadRequest(text="Expected one journey item id")
        item_id = payload[0][1]
    try:
        result = await asyncio.to_thread(database.reward_journey_snapshot, user["id"], action, item_id)
    except database.OrderRewardAccountUnavailable:
        raise web.HTTPForbidden(text="This account is unavailable")
    except database.OrderRewardConflict as exc:
        return web.json_response({"reason": str(exc)}, status=409)
    return web.json_response(result)


async def record_gamification_action(request: web.Request) -> web.Response:
    await _onboarded_user(request)
    raise web.HTTPBadRequest(
        text="Gamification actions are recorded from verified app events"
    )


async def get_work_goals(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    work_type = request.query.get("work_type", "")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    goals = await asyncio.to_thread(database.get_work_goals, user["id"], work_type)
    return web.json_response({"goals": goals})


async def save_work_goal(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    required = {"work_type", "period_type", "metric_type", "target_value"}
    if set(payload) != required:
        raise web.HTTPBadRequest(text="Goal fields are incomplete or unsupported")
    work_type = payload["work_type"]
    period_type = payload["period_type"]
    metric_type = payload["metric_type"]
    target_value = payload["target_value"]
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    if period_type not in {"day", "week", "month"}:
        raise web.HTTPBadRequest(text="Choose day, week or month")
    if metric_type not in {"net_profit", "gross_income", "orders", "shifts"}:
        raise web.HTTPBadRequest(text="Unsupported goal metric")
    if (
        isinstance(target_value, bool)
        or not isinstance(target_value, int)
        or not 0 <= target_value <= 1_000_000
    ):
        raise web.HTTPBadRequest(text="target_value must be an integer from 0 to 1000000")
    try:
        goal = await asyncio.to_thread(
            database.upsert_work_goal,
            user["id"],
            work_type,
            period_type,
            metric_type,
            target_value,
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response({"saved": True, "goal": goal})


async def deactivate_work_goal(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    work_type = payload.get("work_type")
    period_type = payload.get("period_type")
    metric_type = payload.get("metric_type")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    if period_type not in {"day", "week", "month"}:
        raise web.HTTPBadRequest(text="Choose day, week or month")
    if metric_type not in {"net_profit", "gross_income", "orders", "shifts"}:
        raise web.HTTPBadRequest(text="Unsupported goal metric")
    deleted = await asyncio.to_thread(
        database.deactivate_work_goal,
        user["id"],
        work_type,
        period_type,
        metric_type,
    )
    if not deleted:
        raise web.HTTPNotFound(text="Goal not found")
    return web.json_response({"saved": True})


async def get_active_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    work_type = request.query.get("work_type", "")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    shift = await asyncio.to_thread(
        database.get_active_work_shift,
        user["id"],
        work_type,
    )
    return web.json_response({"shift": shift})


async def start_active_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    work_type = payload.get("work_type") if isinstance(payload, dict) else None
    district = payload.get("district") if isinstance(payload, dict) else None
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    if district is not None and district not in config.MOSCOW_DISTRICTS:
        raise web.HTTPBadRequest(text="Choose a district from the list")
    shift = await asyncio.to_thread(
        database.start_active_work_shift,
        user["id"],
        work_type,
        district,
    )
    return web.json_response({"saved": True, "shift": shift})


async def update_active_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    shift_id = int(request.match_info["shift_id"])
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    action = payload.get("action") if isinstance(payload, dict) else None
    if action not in {"pause", "resume"}:
        raise web.HTTPBadRequest(text="Action must be pause or resume")
    status = "paused" if action == "pause" else "active"
    shift = await asyncio.to_thread(
        database.set_active_work_shift_status,
        user["id"],
        shift_id,
        status,
    )
    if not shift:
        raise web.HTTPNotFound(text="Active shift not found")
    return web.json_response({"saved": True, "shift": shift})


async def complete_active_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    shift_id = int(request.match_info["shift_id"])
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    if "cash_expenses_known" in payload and type(payload["cash_expenses_known"]) is not bool:
        raise web.HTTPBadRequest(text="cash_expenses_known must be true or false")
    for field in AMOUNT_FIELDS:
        payload[field] = _validated_amount(payload, field)
    payload["distance_km"] = _validated_amount(payload, "distance_km", maximum=2000)
    orders_count = payload.get("orders_count", 0)
    if (
        isinstance(orders_count, bool)
        or not isinstance(orders_count, int)
        or not 0 <= orders_count <= 1000
    ):
        raise web.HTTPBadRequest(text="orders_count must be an integer from 0 to 1000")
    orders_count_known = payload.get("orders_count_known", False)
    if not isinstance(orders_count_known, bool):
        raise web.HTTPBadRequest(text="orders_count_known must be true or false")
    result = await asyncio.to_thread(
        database.complete_active_work_shift,
        user["id"],
        shift_id,
        {
            **payload,
            "work_date": _parse_shift_work_date(payload.get("work_date")),
        },
    )
    if not result:
        raise web.HTTPNotFound(text="Active shift not found")
    return web.json_response({"saved": True, **result})


async def edit_completed_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    shift_id = int(request.match_info["shift_id"])
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    reason = payload.pop("reason", "")
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        raise web.HTTPBadRequest(text="A reason of 3 to 500 characters is required")
    shift = await asyncio.to_thread(
        database.get_work_shift,
        user["id"],
        shift_id,
    )
    if not shift:
        raise web.HTTPNotFound(text="Shift not found")
    allowed_fields = AMOUNT_FIELDS | {
        "district", "hours_worked", "distance_km", "orders_count",
        "orders_count_known", "cash_expenses_known", "started_at", "work_date", "work_type",
    }
    if set(payload) - allowed_fields:
        raise web.HTTPBadRequest(text="Unsupported shift field")
    if payload.get("work_type", shift["work_type"]) != shift["work_type"]:
        raise web.HTTPBadRequest(text="A shift's work type cannot be changed")
    updates = {}
    for field in AMOUNT_FIELDS:
        if field in payload:
            updates[field] = _validated_amount(payload, field)
    if "hours_worked" in payload:
        updates["hours_worked"] = _validated_amount(
            payload,
            "hours_worked",
            maximum=24,
        )
    if "distance_km" in payload:
        updates["distance_km"] = _validated_amount(
            payload,
            "distance_km",
            maximum=2000,
        )
    if "orders_count" in payload:
        orders_count = payload["orders_count"]
        if (
            isinstance(orders_count, bool)
            or not isinstance(orders_count, int)
            or not 0 <= orders_count <= 1000
        ):
            raise web.HTTPBadRequest(
                text="orders_count must be an integer from 0 to 1000"
            )
        updates["orders_count"] = orders_count
    if "cash_expenses_known" in payload:
        if type(payload["cash_expenses_known"]) is not bool:
            raise web.HTTPBadRequest(text="cash_expenses_known must be true or false")
        updates["cash_expenses_known"] = payload["cash_expenses_known"]
    if "orders_count_known" in payload:
        if not isinstance(payload["orders_count_known"], bool):
            raise web.HTTPBadRequest(text="orders_count_known must be true or false")
        updates["orders_count_known"] = payload["orders_count_known"]
    if "district" in payload:
        district = payload["district"]
        if district in ("", None):
            district = None
        elif not isinstance(district, str) or district not in config.MOSCOW_DISTRICTS:
            raise web.HTTPBadRequest(text="Choose a district from the list")
        updates["district"] = district
    if "started_at" in payload:
        updates["started_at"] = _parse_shift_started_at(
            payload["started_at"],
            shift.get("started_at"),
        )
    if "work_date" in payload:
        updates["work_date"] = _parse_shift_work_date(
            payload["work_date"],
            shift.get("work_date") or shift.get("timestamp"),
        )
    updated = await asyncio.to_thread(
        database.update_work_shift,
        user["id"],
        shift_id,
        updates,
        reason.strip(),
    )
    if not updated:
        raise web.HTTPNotFound(text="Shift not found")
    return web.json_response({"saved": True, "shift": updated})


async def get_work_orders(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    work_type = request.query.get("work_type")
    if work_type not in (None, "", "taxi", "courier"):
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    work_type = work_type or None
    try:
        limit = int(request.query.get("limit", "100"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Invalid limit")
    period = request.query.get("period")
    if period is not None and period not in {"day", "week", "month"}:
        raise web.HTTPBadRequest(text="Invalid order period")
    dates = (_period_start(period).date().isoformat(), config.get_moscow_time().date().isoformat()) if period else None
    orders = await asyncio.to_thread(
        database.get_work_orders,
        user["id"],
        work_type,
        limit,
        include_cancelled=request.query.get("include_cancelled") == "1",
        work_dates=dates,
        review_only=request.query.get("review") == "1",
    )
    summary = await asyncio.to_thread(
        database.get_work_orders_summary,
        user["id"],
        work_type,
    )
    return web.json_response({"orders": orders, "summary": summary})


async def _order_json(request: web.Request) -> dict:
    try:
        payload = await request.json()
    except (ValueError, web.HTTPException):
        raise web.HTTPBadRequest(text="A JSON object is required")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="A JSON object is required")
    return payload


def _order_revision(payload: dict) -> int:
    value = payload.get("revision")
    if type(value) is not int or not 0 <= value < 2**63:
        raise web.HTTPBadRequest(text="A valid revision is required")
    return value


def _reviewed_order_matches(payload: dict) -> tuple[int, ...]:
    ids = payload.get("reviewed_matches", [])
    if not isinstance(ids, list) or len(ids) > 1000 or any(type(item) is not int for item in ids):
        raise web.HTTPBadRequest(text="A valid list of reviewed matches is required")
    return tuple(ids)


def _order_details(payload: dict, *, require_date: bool = False) -> dict:
    if {"origin_address", "destination_address", "recipient_address", "ocr_text"} & payload.keys():
        raise web.HTTPBadRequest(text="Use only the pickup district, without addresses or OCR text")
    details = {key: payload.get(key) for key in database.ORDER_EDIT_FIELDS}
    for key, minimum in (("gross_payment_amount_kopeks", 1), ("cash_cost_kopeks", 0)):
        value = details[key]
        if key == "cash_cost_kopeks" and value is None:
            continue
        if type(value) is not int or not minimum <= value <= 100_000_000:
            raise web.HTTPBadRequest(text="Amounts must be integer kopeks within range")
    distance = details["distance_km"]
    if distance is not None and (type(distance) not in (int, float) or not 0 <= distance <= 5000):
        raise web.HTTPBadRequest(text="Distance must be between 0 and 5000 km")

    def validate_day(day):
        if not date(2000, 1, 1) <= day <= config.get_moscow_time().date():
            raise ValueError("date outside supported range")

    try:
        entered = details["entered_work_date"]
        if entered is not None:
            parsed = date.fromisoformat(entered)
            validate_day(parsed)
            details["entered_work_date"] = parsed.isoformat()
        times = {}
        for key in ("started_at", "completed_at"):
            value = details[key]
            if value is None:
                continue
            if not isinstance(value, str) or len(value) not in (16, 19):
                raise ValueError("timestamp requires a local date and time")
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                raise ValueError("expected Moscow local time without offset")
            validate_day(timestamp.date())
            times[key] = timestamp
            details[key] = timestamp.strftime("%Y-%m-%d %H:%M:%S")
        if len(times) == 2 and times["started_at"] > times["completed_at"]:
            raise ValueError("completion precedes start")
        order_time = times.get("completed_at") or times.get("started_at")
        if entered is not None and order_time and details["entered_work_date"] != order_time.date().isoformat():
            raise ValueError("entered date differs from the date of the order")
        if require_date and entered is None and order_time is None:
            raise ValueError("missing order date")
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Check the order date and times")
    if "demand_context" in payload:
        context = payload["demand_context"]
        if not isinstance(context, dict) or set(context) - {"source", "district", "base_override", "program", "format", "order_level"}:
            raise web.HTTPBadRequest(text="Invalid OCR observation details")
        if "source" in context and context["source"] not in (None, "yandex_pro"):
            raise web.HTTPBadRequest(text="Invalid OCR source")
        district = context.get("district")
        if district is not None and (not isinstance(district, str) or district not in config.MOSCOW_DISTRICTS):
            raise web.HTTPBadRequest(text="Choose a supported district")
        base = context.get("base_override")
        if base is not None and (type(base) not in (int, float) or not 0 <= base <= 100):
            raise web.HTTPBadRequest(text="Base bonus must be between 0 and 100 percent")
        for key, options in (
            ("program", courier_bonus.PROGRAMS), ("format", courier_bonus.FORMATS),
            ("order_level", courier_bonus.BASE_LEVELS),
        ):
            if context.get(key) is not None and (not isinstance(context[key], str) or context[key] not in options):
                raise web.HTTPBadRequest(text="Invalid courier programme, format or level")
        details["demand_context"] = context
    return details


def _order_result(result: dict) -> web.Response:
    reason = result.get("reason")
    if reason in ("not_found", "candidate_not_found"):
        raise web.HTTPNotFound()
    if reason == "missing_payment":
        raise web.HTTPBadRequest(text="Enter the payout before confirming")
    return web.json_response(result, status=200 if result["saved"] else 409,
                             headers={"Cache-Control": "no-store"})


async def manual_order(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    payload = await _order_json(request)
    work_type = payload.get("work_type")
    if work_type not in ("taxi", "courier") or payload.get("completed") is not True:
        raise web.HTTPBadRequest(text="Choose the work type and confirm completion")
    try:
        key = str(uuid.UUID(payload.get("request_key", "")))
    except (AttributeError, TypeError, ValueError):
        raise web.HTTPBadRequest(text="A valid request key is required")
    result = await asyncio.to_thread(
        database.save_manual_work_order, user["id"], work_type, key,
        _order_details(payload, require_date=True), _reviewed_order_matches(payload),
    )
    return _order_result(result)


async def individual_order(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    order_id = int(request.match_info["order_id"])
    if request.method == "GET":
        order = await asyncio.to_thread(database.get_work_order, user["id"], order_id)
        history = await asyncio.to_thread(database.list_order_history, user["id"], order_id)
        if order is None and not history:
            raise web.HTTPNotFound()
        return web.json_response({"order": order, "history": history},
                                 headers={"Cache-Control": "no-store"})
    payload = await _order_json(request)
    revision = _order_revision(payload)
    if request.method == "DELETE" and payload.get("confirm") is not True:
        raise web.HTTPBadRequest(text="Explicit cancellation is required")
    details = None if request.method == "DELETE" else _order_details(payload)
    return _order_result(await asyncio.to_thread(
        database.revise_work_order, user["id"], order_id, revision, details,
        _reviewed_order_matches(payload),
    ))


async def order_candidate(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    user_id = user["id"]
    candidate_id = int(request.match_info["candidate_id"])
    document = await asyncio.to_thread(legal_documents.load_document, "ocr")
    if not document or not await asyncio.to_thread(
        database.get_consent, user_id, "ocr", document["version"]
    ):
        raise web.HTTPForbidden(text="Current OCR consent required")
    if request.method == "GET":
        candidate = await asyncio.to_thread(database.order_candidate_for_review, user_id, candidate_id)
        if candidate is None:
            raise web.HTTPNotFound()
        return web.json_response(candidate, headers={"Cache-Control": "no-store"})
    payload = await _order_json(request)
    revision = _order_revision(payload)
    if request.method == "PATCH":
        saved = await asyncio.to_thread(
            database.update_order_candidate, user_id, candidate_id, revision, _order_details(payload)
        )
        if not saved:
            if not await asyncio.to_thread(database.get_work_order_candidate, candidate_id, user_id):
                raise web.HTTPNotFound()
            return _order_result({"saved": False, "reason": "stale_revision"})
        return web.json_response({"revision": revision + 1})
    if request.method == "DELETE":
        if payload.get("confirm") is not True:
            raise web.HTTPBadRequest(text="Explicit cancellation is required")
        if not await asyncio.to_thread(database.cancel_work_order_candidate, candidate_id, user_id, revision):
            if not await asyncio.to_thread(database.get_work_order_candidate, candidate_id, user_id):
                raise web.HTTPNotFound()
            return _order_result({"saved": False, "reason": "stale_revision"})
        return web.json_response({"saved": True})
    if payload.get("completed") is not True:
        raise web.HTTPBadRequest(text="Explicit completion is required")
    return _order_result(await asyncio.to_thread(
        database.confirm_work_order_candidate, candidate_id, user_id, confirmed_completed=True,
        expected_revision=revision, reviewed_matches=_reviewed_order_matches(payload),
        consent_version=document["version"],
    ))


async def reconcile_order(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    order_id = int(request.match_info["order_id"])
    order = await asyncio.to_thread(database.get_work_order, user["id"], order_id)
    if order is None:
        raise web.HTTPNotFound()
    if request.method == "GET":
        shifts = await asyncio.to_thread(database.order_reconciliation_shifts, user["id"], order_id)
        return web.json_response({"shifts": shifts})
    payload = await _order_json(request)
    if set(payload) == {"cash_cost_kopeks"}:
        valid = await asyncio.to_thread(
            database.set_work_order_cash_cost, user["id"], order_id, payload["cash_cost_kopeks"]
        )
        if not valid:
            raise web.HTTPBadRequest(text="Enter costs as integer kopeks or null")
        return web.json_response({"ok": True})
    shift_id = payload.get("shift_id")
    if shift_id is not None and type(shift_id) is not int:
        raise web.HTTPBadRequest()
    ok = await asyncio.to_thread(
        database.reconcile_work_order, user["id"], order_id, payload.get("mode"), shift_id,
        _order_revision(payload) if "revision" in payload else None,
    )
    if not ok:
        raise web.HTTPBadRequest(text="Choose an owned shift or additional income")
    return web.json_response({"ok": True})


async def get_work_orders_summary(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    work_type = request.query.get("work_type")
    if work_type not in (None, "", "taxi", "courier"):
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    summary = await asyncio.to_thread(
        database.get_work_orders_summary,
        user["id"],
        work_type or None,
    )
    return web.json_response(summary)


async def submit_shift(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")

    work_type = payload.get("work_type")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")

    district = payload.get("district") or None
    if district is not None and district not in config.MOSCOW_DISTRICTS:
        raise web.HTTPBadRequest(text="Choose a district from the list")

    amounts = {
        field: _validated_amount(payload, field)
        for field in AMOUNT_FIELDS
    }
    hours_worked = _validated_amount(payload, "hours_worked", maximum=24)
    distance_km = _validated_amount(payload, "distance_km", maximum=2000)
    orders_count = payload.get("orders_count", 0)
    if (
        isinstance(orders_count, bool)
        or not isinstance(orders_count, int)
        or not 0 <= orders_count <= 1000
    ):
        raise web.HTTPBadRequest(text="orders_count must be an integer from 0 to 1000")
    orders_count_known = payload.get(
        "orders_count_known", "orders_count" in payload
    )
    if not isinstance(orders_count_known, bool):
        raise web.HTTPBadRequest(text="orders_count_known must be true or false")

    started_at = _parse_shift_started_at(payload.get("started_at"))
    work_date_value = payload.get("work_date")
    if work_date_value in (None, "") and started_at:
        work_date_value = started_at[:10]
    work_date = _parse_shift_work_date(work_date_value)

    cash_expenses_known = payload.get("cash_expenses_known")
    if "cash_expenses_known" in payload and type(cash_expenses_known) is not bool:
        raise web.HTTPBadRequest(text="cash_expenses_known must be true or false")
    request_key = payload.get("request_key")
    if request_key is not None:
        if not isinstance(request_key, str):
            raise web.HTTPBadRequest(text="Invalid shift request key")
        try:
            request_key = str(uuid.UUID(request_key))
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid shift request key")
    profile = await asyncio.to_thread(
        database.get_driver_profile,
        user["id"],
        work_type,
    )
    shift_id = await asyncio.to_thread(
        database.add_work_shift,
        user["id"],
        work_type,
        district,
        amounts["gross_income"],
        amounts["tips"],
        amounts["fuel_cost"],
        amounts["commission_cost"],
        amounts["maintenance_cost"],
        amounts["other_cost"],
        hours_worked,
        rental_cost=amounts["rental_cost"],
        insurance_cost=amounts["insurance_cost"],
        tax_cost=amounts["tax_cost"],
        depreciation_cost=amounts["depreciation_cost"],
        charging_cost=amounts["charging_cost"],
        connectivity_cost=amounts["connectivity_cost"],
        distance_km=distance_km,
        orders_count=orders_count,
        orders_count_known=orders_count_known,
        started_at=started_at,
        vehicle_type=profile.get("vehicle_type") or "",
        work_date=work_date,
        request_key=request_key,
        cash_expenses_known=cash_expenses_known,
    )
    return web.json_response({"saved": True, "shift_id": shift_id})


def _profile_response(
    profile: dict,
    subscription_access: dict | None = None,
    directions: list[str] | None = None,
    notifications: dict | None = None,
) -> dict:
    fields = (
        "work_type", "vehicle_type", "vehicle_make", "vehicle_model", "city",
        "base_bonus_level", "vehicle_year", "fuel_type", "weekly_income_goal",
        "reminders_enabled",
        *database.DOCUMENT_FIELDS,
    )
    result = {}
    for field in fields:
        value = profile.get(field)
        if field == "reminders_enabled":
            result[field] = bool(value)
        elif field == "weekly_income_goal":
            result[field] = value or 0
        elif field == "vehicle_year":
            result[field] = value
        else:
            result[field] = value or ""
    result.update({
        "first_name": profile.get("first_name") or "",
        "last_name": profile.get("last_name") or "",
        "preferred_name": profile.get("preferred_name") or "",
        "onboarding_complete": bool(profile.get("onboarding_complete")),
        "subscription": subscription_access,
        "directions": directions or [],
        "notifications": notifications or {},
    })
    return result


async def get_profile(request: web.Request) -> web.Response:
    user = _authenticated_user(request)
    requested_work_type = request.query.get("work_type")
    work_type = requested_work_type
    if work_type is None:
        work_type = await asyncio.to_thread(
            database.get_active_work_profile,
            user["id"],
        )
    if work_type is not None and work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    directions = await asyncio.to_thread(database.get_driver_directions, user["id"])
    if requested_work_type is not None and work_type not in directions:
        raise web.HTTPNotFound(text="This work direction is not set up")
    profile = await asyncio.to_thread(
        database.get_driver_profile,
        user["id"],
        work_type,
    )
    if not profile:
        profile = {"work_type": "taxi", "reminders_enabled": True}
    subscription_access = None
    if profile.get("onboarding_complete") and profile.get("preferred_name"):
        subscription_access = await asyncio.to_thread(
            database.get_subscription_access, user["id"]
        )
        subscription_access.update({
            "period_days": subscriptions.SUBSCRIPTION_PERIOD_SECONDS // (24 * 60 * 60),
            "auto_renew_available": config.YOOKASSA_RECURRING_ENABLED,
            "plans": [
                {
                    "id": plan_id,
                    "name": plan["name"],
                    "price_rub": plan["price_rub"],
                    "period_days": (
                        subscriptions.SUBSCRIPTION_PERIOD_SECONDS
                        // (24 * 60 * 60)
                        if plan["price_rub"] else 0
                    ),
                    "features": list(plan["features"]),
                }
                for plan_id, plan in subscriptions.PLANS.items()
            ],
        })
    notifications = (
        await asyncio.to_thread(database.get_notification_preferences, user["id"])
        if profile.get("onboarding_complete") else {}
    )
    result = _profile_response(profile, subscription_access, directions, notifications)
    # Navigation hints only. Privileged routes still check permissions on each request.
    if subscription_access and subscription_access.get("active"):
        result["sections"] = {
            "admin": user["id"] in config.ADMIN_IDS,
            "partner": bool(profile.get("partner_enabled")),
        }
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def add_profile_direction(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if (
        not isinstance(payload, dict)
        or set(payload) != {"work_type"}
        or not isinstance(payload["work_type"], str)
        or payload["work_type"] not in WORK_TYPES
    ):
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    added = await asyncio.to_thread(
        database.add_driver_direction,
        user["id"],
        payload["work_type"],
    )
    directions = await asyncio.to_thread(database.get_driver_directions, user["id"])
    return web.json_response({"added": added, "directions": directions})


async def save_notification_preferences(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "notifications")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    required = {
        *database.NOTIFICATION_BOOLEAN_FIELDS,
    }
    targeted_fields = {
        "frequency", "quiet_start", "quiet_end",
        "watched_districts", "work_start", "work_end",
    }
    if (
        not isinstance(payload, dict)
        or not required.issubset(payload)
        or set(payload) - required - targeted_fields
    ):
        raise web.HTTPBadRequest(text="Notification preferences are incomplete")
    saved_preferences = await asyncio.to_thread(
        database.get_notification_preferences, user["id"]
    )
    payload.setdefault("frequency", saved_preferences["frequency"])
    payload.setdefault("quiet_start", saved_preferences["quiet_start"])
    payload.setdefault("quiet_end", saved_preferences["quiet_end"])
    payload.setdefault("watched_districts", saved_preferences["watched_districts"])
    payload.setdefault("work_start", saved_preferences["work_start"])
    payload.setdefault("work_end", saved_preferences["work_end"])
    for field in database.NOTIFICATION_BOOLEAN_FIELDS:
        if not isinstance(payload[field], bool):
            raise web.HTTPBadRequest(text=f"{field} must be true or false")
    if (
        not isinstance(payload["frequency"], str)
        or payload["frequency"] not in {"immediate", "hourly", "daily"}
    ):
        raise web.HTTPBadRequest(text="Choose a supported notification frequency")
    for field in ("quiet_start", "quiet_end"):
        value = payload[field]
        if not isinstance(value, str) or len(value) not in {0, 5}:
            raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
        if value:
            try:
                parsed_time = datetime.strptime(value, "%H:%M")
            except ValueError:
                raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
            if parsed_time.strftime("%H:%M") != value:
                raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
    districts = payload["watched_districts"]
    if (
        not isinstance(districts, list)
        or len(districts) > len(config.MOSCOW_DISTRICTS)
        or any(
            not isinstance(district, str)
            or district not in config.MOSCOW_DISTRICTS
            for district in districts
        )
        or len(set(districts)) != len(districts)
    ):
        raise web.HTTPBadRequest(text="Choose valid watched districts")
    if bool(payload["work_start"]) != bool(payload["work_end"]):
        raise web.HTTPBadRequest(text="Set both working-hours bounds or leave both empty")
    for field in ("work_start", "work_end"):
        value = payload[field]
        if not isinstance(value, str) or len(value) not in {0, 5}:
            raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
        if value:
            try:
                parsed_time = datetime.strptime(value, "%H:%M")
            except ValueError:
                raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
            if parsed_time.strftime("%H:%M") != value:
                raise web.HTTPBadRequest(text=f"{field} must use HH:MM format")
    await asyncio.to_thread(
        database.save_notification_preferences,
        user["id"],
        payload,
    )
    return web.json_response({"saved": True})


def _onboarding_document_versions() -> dict | None:
    terms = legal_documents.load_document("terms")
    privacy = legal_documents.load_document("privacy")
    if terms is None or privacy is None:
        return None
    return {"terms_version": terms["version"], "privacy_version": privacy["version"]}


async def onboarding_documents(request: web.Request) -> web.Response:
    _authenticated_user(request)
    documents = await asyncio.to_thread(_onboarding_document_versions)
    return web.json_response({"documents": documents, "required": config.LEGAL_REQUIRE_DOCUMENTS},
                             headers={"Cache-Control": "no-store"})


async def complete_onboarding(request: web.Request) -> web.Response:
    user = _authenticated_user(request)
    payload = await _order_json(request)
    if not {"name", "work_type"} <= payload.keys() or payload.keys() - {
        "name", "work_type", "acceptance", "vehicle_type",
    }:
        raise web.HTTPBadRequest(text="Name and work type are required")
    if await asyncio.to_thread(database.is_user_onboarded, user["id"]):
        return web.json_response({"completed": True})
    documents = await asyncio.to_thread(_onboarding_document_versions)
    acceptance = payload.get("acceptance")
    if config.LEGAL_REQUIRE_DOCUMENTS and not documents:
        raise web.HTTPServiceUnavailable(text="Approved registration documents are unavailable")
    if documents and (
        not isinstance(acceptance, dict) or acceptance.get("accepted") is not True
        or acceptance.get("policy_acknowledged") is not True
        or any(acceptance.get(key) != version for key, version in documents.items())
    ):
        return web.json_response({"completed": False, "documents": documents}, status=409,
                                 headers={"Cache-Control": "no-store"})

    name = payload["name"]
    work_type = payload["work_type"]
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        raise web.HTTPBadRequest(text="Name must be between 1 and 40 characters")
    if not isinstance(work_type, str) or work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")

    vehicle = payload.get("vehicle_type", "")
    if not isinstance(vehicle, str) or vehicle not in VEHICLE_TYPES:
        raise web.HTTPBadRequest(text="Choose an available transport type")
    await asyncio.to_thread(
        database.add_user,
        user["id"],
        user.get("username", ""),
        user.get("first_name", ""),
        user.get("last_name", ""),
    )
    await asyncio.to_thread(
        database.complete_onboarding,
        user["id"],
        name.strip(),
        work_type,
        vehicle_type=vehicle,
        **(documents or {}),
    )
    await asyncio.to_thread(database.get_subscription_access, user["id"])
    return web.json_response({"completed": True})


def _purchase_plan(payload: dict) -> str:
    plan = payload.get("plan_id", subscriptions.PAID_PLAN)
    if not isinstance(plan, str):
        raise web.HTTPBadRequest(text="Invalid plan")
    if plan in subscriptions.RETIRED_PRICES:
        # A legacy client has not confirmed the new tariff or its price.
        raise web.HTTPConflict(text="Тариф изменился. Открой MOVENTA заново и подтверди цену Premium.")
    if plan != subscriptions.PAID_PLAN:
        raise web.HTTPBadRequest(text="Choose Premium")
    return plan


async def preview_partner_promo(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Invalid promo payload")
    promo_code = payload.get("promo_code", "")
    plan_id = _purchase_plan(payload)
    if not isinstance(promo_code, str) or len(promo_code) > 40:
        raise web.HTTPBadRequest(text="Invalid promo code")
    preview = await asyncio.to_thread(
        database.get_partner_promo_preview,
        promo_code,
        user["id"],
    )
    if preview["valid"]:
        base = subscriptions.checkout_amount_kopeks(plan_id)
        amount = subscriptions.checkout_amount_kopeks(plan_id, preview["discount_percent"])
        if amount <= 0:
            preview = {"valid": False, "reason": "Zero amount is not supported"}
        else:
            preview.update(plan_id=plan_id, amount_kopeks=amount, base_amount_kopeks=base)
    return web.json_response(preview, headers={"Cache-Control": "no-store"})


async def get_partner_dashboard(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    dashboard = await asyncio.to_thread(
        database.get_partner_dashboard,
        user["id"],
    )
    if not dashboard["active"]:
        raise web.HTTPForbidden(text="Ambassador role is not enabled")
    return web.json_response(dashboard)


async def request_partner_payout(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payout = await asyncio.to_thread(
            database.request_partner_payout,
            user["id"],
        )
    except ValueError as exc:
        raise web.HTTPConflict(text=str(exc))
    return web.json_response({"requested": True, "payout": payout})


async def admin_partner_register(request: web.Request) -> web.Response:
    _admin_user(request)
    week_start = request.query.get("week_start")
    try:
        register = await asyncio.to_thread(
            database.get_partner_weekly_register,
            week_start,
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response(
        register,
        headers={"Cache-Control": "no-store"},
    )


async def admin_partner(request: web.Request) -> web.Response:
    admin = _admin_user(request)
    if request.method == "GET":
        overview = await asyncio.to_thread(database.get_partner_admin_overview)
        return web.json_response(
            overview,
            headers={"Cache-Control": "no-store"},
        )
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    action = payload.get("action")
    if action == "assign_ambassador":
        user_id = payload.get("user_id")
        active = payload.get("active", True)
        reason = payload.get("reason", "")
        if (
            type(user_id) is not int
            or not isinstance(active, bool)
            or not isinstance(reason, str)
        ):
            raise web.HTTPBadRequest(text="Invalid ambassador payload")
        try:
            result = await asyncio.to_thread(
                database.assign_ambassador,
                user_id,
                admin["id"],
                active,
                reason,
            )
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"saved": True, "ambassador": result})
    if action == "create_promo":
        ambassador_user_id = payload.get("ambassador_user_id")
        code = payload.get("code")
        discount_percent = payload.get("discount_percent")
        if (
            not isinstance(ambassador_user_id, int)
            or not isinstance(code, str)
            or not isinstance(discount_percent, int)
        ):
            return web.json_response({"error": "invalid_promo"}, status=400)
        try:
            result = await asyncio.to_thread(
                database.create_partner_promo_code,
                ambassador_user_id,
                code,
                discount_percent,
                admin["id"],
            )
        except ValueError as exc:
            error = "inactive_partner" if str(exc) == "Promo code requires an active ambassador" else "invalid_promo"
            return web.json_response({"error": error}, status=400)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                raise
            return web.json_response({"error": "duplicate_promo"}, status=409)
        return web.json_response({"saved": True, "promo": result})
    if action == "update_promo":
        code = payload.get("code")
        discount_percent = payload.get("discount_percent")
        active = payload.get("active")
        reason = payload.get("reason")
        if (
            not isinstance(code, str)
            or type(discount_percent) is not int
            or not isinstance(active, bool)
            or not isinstance(reason, str)
        ):
            raise web.HTTPBadRequest(text="Invalid promo update payload")
        try:
            result = await asyncio.to_thread(
                database.update_partner_promo_code,
                code,
                discount_percent,
                active,
                admin["id"],
                reason,
            )
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"saved": True, "promo": result})
    if action == "save_reward_rule":
        try:
            result = await asyncio.to_thread(
                database.save_partner_reward_rule,
                payload.get("rule_id"),
                payload.get("ambassador_user_id"),
                payload.get("city", ""),
                payload.get("tariff", "subscription_30"),
                payload.get("discount_percent", 15),
                payload.get("reward_kopeks", 0),
                payload.get("first_payment_only", True),
                payload.get("renewal_reward", False),
                payload.get("valid_from"),
                payload.get("valid_until"),
                payload.get("active", True),
                admin["id"],
                payload.get("reason", ""),
            )
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"saved": True, "reward_rule": result})
    if action == "correct_accrual":
        payment_ref = payload.get("payment_ref")
        reward_kopeks = payload.get("reward_kopeks")
        reason = payload.get("reason")
        if (
            not isinstance(payment_ref, str)
            or type(reward_kopeks) is not int
            or not isinstance(reason, str)
        ):
            raise web.HTTPBadRequest(text="Invalid accrual correction payload")
        try:
            result = await asyncio.to_thread(
                database.correct_partner_accrual,
                payment_ref,
                reward_kopeks,
                admin["id"],
                reason,
            )
        except database.PartnerAccrualConflict as exc:
            raise web.HTTPConflict(text=str(exc))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"corrected": result["changed"], "attribution": result})
    if action == "reprocess_accrual":
        payment_ref = payload.get("payment_ref")
        if not isinstance(payment_ref, str):
            raise web.HTTPBadRequest(text="Invalid payment reference")
        try:
            result = await asyncio.to_thread(
                database.reprocess_partner_accrual,
                payment_ref,
                admin["id"],
            )
        except database.PartnerAccrualConflict as exc:
            raise web.HTTPConflict(text=str(exc))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({
            "applied": result["applied"],
            "message": result.get("message", ""),
            "attribution": result,
        })
    if action == "resolve_payout":
        payout_id = payload.get("payout_id")
        status = payload.get("status")
        internal_comment = payload.get("internal_comment", "")
        if (
            type(payout_id) is not int
            or not isinstance(status, str)
            or not isinstance(internal_comment, str)
        ):
            raise web.HTTPBadRequest(text="Invalid payout resolution payload")
        try:
            result = await asyncio.to_thread(
                database.resolve_partner_payout,
                payout_id,
                status,
                admin["id"],
                internal_comment,
            )
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc))
        return web.json_response({"resolved": True, "payout": result})
    raise web.HTTPBadRequest(text="Unsupported partner action")


async def admin_gamification(request: web.Request) -> web.Response:
    admin = _admin_user(request)
    if request.method == "GET":
        settings = await asyncio.to_thread(database.get_gamification_admin_config)
        return web.json_response(
            settings,
            headers={"Cache-Control": "no-store"},
        )
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    action = payload.get("action")
    if not isinstance(action, str):
        raise web.HTTPBadRequest(text="Unsupported gamification action")
    save_functions = {
        "save_xp_setting": (
            database.save_gamification_xp_setting,
            (
                payload.get("event_action"),
                payload.get("xp"),
                payload.get("daily_limit"),
                payload.get("active"),
                admin["id"],
            ),
        ),
        "save_level": (
            database.save_gamification_level,
            (
                payload.get("level"),
                payload.get("title"),
                payload.get("min_xp"),
                admin["id"],
            ),
        ),
        "save_achievement": (
            database.save_gamification_achievement,
            (
                payload.get("slug"),
                payload.get("title"),
                payload.get("description"),
                payload.get("work_type"),
                payload.get("target_count"),
                payload.get("xp_reward"),
                payload.get("hidden"),
                payload.get("active"),
                admin["id"],
            ),
        ),
        "save_task": (
            database.save_gamification_task,
            (
                payload.get("task_id"),
                payload.get("title"),
                payload.get("description"),
                payload.get("work_type"),
                payload.get("period"),
                payload.get("event_action"),
                payload.get("target_count"),
                payload.get("xp_reward"),
                payload.get("active"),
                admin["id"],
            ),
        ),
    }
    save = save_functions.get(action)
    if not save:
        raise web.HTTPBadRequest(text="Unsupported gamification action")
    try:
        result = await asyncio.to_thread(save[0], *save[1])
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response({"saved": True, "item": result})


def _yookassa_payment_matches_order(
    payment: dict,
    local_payment: dict,
) -> bool:
    metadata = payment.get("metadata") or {}
    amount = payment.get("amount") or {}
    plan_id = local_payment.get("plan_id")
    try:
        expected_amount = subscriptions.format_payment_amount(subscriptions.payment_amount_kopeks(local_payment))
    except (TypeError, ValueError):
        return False
    expected_purpose = (
        "subscription"
        if local_payment.get("kind") == "initial"
        else "subscription_renewal"
    )
    provider_payment_id = local_payment.get("provider_payment_id")
    return (
        (not provider_payment_id or payment.get("id") == provider_payment_id)
        and metadata.get("payment_ref") == local_payment.get("payment_ref")
        and str(metadata.get("user_id", "")) == str(local_payment.get("user_id"))
        and metadata.get("purpose") == expected_purpose
        and metadata.get("plan_id", "legacy") == plan_id
        and amount.get("currency") == "RUB"
        and amount.get("value") == expected_amount
    )


async def _refresh_conflicting_yookassa_payment(user_id: int) -> bool:
    local_payment = await asyncio.to_thread(
        database.get_pending_yookassa_payment,
        user_id,
    )
    if not local_payment:
        return False
    if not local_payment.get("provider_payment_id"):
        if local_payment.get("amount_kopeks") is None:
            raise web.HTTPConflict(text="A previous payment requires support verification")
        return False

    provider_payment_id = local_payment["provider_payment_id"]
    try:
        provider_payment = await asyncio.to_thread(
            yookassa.get_payment,
            provider_payment_id,
        )
    except yookassa.YooKassaError as exc:
        logger.warning(
            "Could not refresh conflicting YooKassa payment (HTTP %s)",
            exc.status_code,
        )
        raise web.HTTPBadGateway(
            text="Не удалось проверить статус предыдущего платежа. Попробуй ещё раз."
        )
    if not _yookassa_payment_matches_order(provider_payment, local_payment):
        logger.error("Conflicting YooKassa payment does not match the stored order")
        raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")

    provider_status = provider_payment.get("status")
    if provider_status == "succeeded":
        if not await _confirm_yookassa_payment(provider_payment_id):
            raise web.HTTPBadGateway(text="Не удалось подтвердить статус платежа.")
        raise web.HTTPConflict(text="Платёж уже выполнен. Обнови профиль.")
    if provider_status not in {"pending", "waiting_for_capture", "canceled"}:
        logger.error("YooKassa returned an unsupported payment status")
        raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")
    try:
        payment_expired = _yookassa_payment_expired(provider_payment)
    except ValueError:
        logger.error("YooKassa returned an invalid payment expiration time")
        raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")
    if provider_status != "canceled" and not payment_expired:
        return False

    updated = await asyncio.to_thread(
        database.update_yookassa_payment,
        local_payment["payment_ref"],
        provider_payment_id,
        "canceled",
        local_payment.get("confirmation_url", ""),
    )
    if not updated:
        logger.error("Could not sync canceled YooKassa payment")
        raise web.HTTPBadGateway(text="Не удалось обновить статус предыдущего платежа.")
    return True


async def create_subscription_payment(request: web.Request) -> web.Response:
    user = _authenticated_user(request)
    if not await asyncio.to_thread(database.is_user_onboarded, user["id"]):
        raise web.HTTPForbidden(text="Complete your profile before subscribing")

    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict) or payload.get("accept_terms") is not True:
        raise web.HTTPBadRequest(text="Accept the subscription terms before paying")
    plan_id = _purchase_plan(payload)
    access = await asyncio.to_thread(database.get_subscription_access, user["id"])
    promo_code = payload.get("promo_code", "")
    if not isinstance(promo_code, str) or len(promo_code) > 40:
        raise web.HTTPBadRequest(text="Invalid promo code")
    promo_code = promo_code.strip()
    expected_amount = payload.get("expected_amount_kopeks")
    if expected_amount is not None and (type(expected_amount) is not int or expected_amount <= 0):
        raise web.HTTPBadRequest(text="Invalid quoted amount")
    if promo_code:
        promo_preview = await asyncio.to_thread(
            database.get_partner_promo_preview,
            promo_code,
            user["id"],
        )
        if not promo_preview["valid"]:
            raise web.HTTPBadRequest(text=promo_preview["reason"])
        if promo_preview["discount_percent"] == 100:
            raise web.HTTPBadRequest(text="Zero amount is not supported")

    if access["status"] == "paid" and access["auto_renew"]:
        raise web.HTTPConflict(text="Your subscription is already active")
    if not yookassa.is_configured():
        raise web.HTTPServiceUnavailable(
            text="Оплата ЮKassa пока не настроена. Попробуй позже."
        )
    await asyncio.to_thread(database.save_yookassa_terms, user["id"])
    try:
        local_payment = await asyncio.to_thread(
            database.start_yookassa_payment,
            user["id"],
            "initial",
            None,
            promo_code,
            plan_id,
            expected_amount_kopeks=expected_amount,
        )
    except ValueError as exc:
        if str(exc) not in {
            "A pending payment already exists for another plan",
            "A pending payment already exists with another promo code",
            "A pending payment already exists for another amount",
        }:
            raise web.HTTPConflict(text=str(exc))
        if not await _refresh_conflicting_yookassa_payment(user["id"]):
            raise web.HTTPConflict(text=str(exc))
        try:
            local_payment = await asyncio.to_thread(
                database.start_yookassa_payment,
                user["id"],
                "initial",
                None,
                promo_code,
                plan_id,
                expected_amount_kopeks=expected_amount,
            )
        except ValueError as retry_exc:
            raise web.HTTPConflict(text=str(retry_exc))

    if local_payment["confirmation_url"]:
        provider_payment_id = local_payment["provider_payment_id"]
        if provider_payment_id:
            try:
                provider_payment = await asyncio.to_thread(
                    yookassa.get_payment,
                    provider_payment_id,
                )
            except yookassa.YooKassaError as exc:
                logger.warning(
                    "Could not refresh YooKassa payment (HTTP %s)",
                    exc.status_code,
                )
                raise web.HTTPBadGateway(
                    text="Не удалось проверить статус предыдущего платежа. Попробуй ещё раз."
                )
            if not _yookassa_payment_matches_order(provider_payment, local_payment):
                logger.error("YooKassa payment does not match the stored order")
                raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")
            provider_status = provider_payment.get("status")
            if provider_status == "succeeded":
                if not await _confirm_yookassa_payment(provider_payment_id):
                    raise web.HTTPBadGateway(
                        text="Не удалось подтвердить статус платежа."
                    )
                raise web.HTTPConflict(
                    text="Платёж уже выполнен. Обнови профиль."
                )
            if provider_status not in {"pending", "waiting_for_capture", "canceled"}:
                logger.error("YooKassa returned an unsupported payment status")
                raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")
            try:
                payment_expired = _yookassa_payment_expired(provider_payment)
            except ValueError:
                logger.error("YooKassa returned an invalid payment expiration time")
                raise web.HTTPBadGateway(text="Не удалось проверить статус платежа.")
            if provider_status != "canceled" and not payment_expired:
                return web.json_response({
                    "confirmation_url": local_payment["confirmation_url"],
                    "payment_ref": local_payment["payment_ref"],
                })

        await asyncio.to_thread(
            database.cancel_yookassa_payment,
            local_payment["payment_ref"],
        )
        try:
            local_payment = await asyncio.to_thread(
                database.start_yookassa_payment,
                user["id"],
                "initial",
                None,
                promo_code,
                plan_id,
                expected_amount_kopeks=expected_amount,
            )
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc))

    amount = subscriptions.payment_amount_kopeks(local_payment)
    try:
        payment = await asyncio.to_thread(
            yookassa.create_subscription_payment,
            local_payment["payment_ref"],
            user["id"],
            f"{config.WEBAPP_URL}/?payment=return",
            local_payment["idempotence_key"],
            local_payment["plan_id"],
            amount_kopeks=amount,
        )
    except yookassa.YooKassaError as exc:
        logger.warning(
            "Could not create YooKassa payment (HTTP %s)",
            exc.status_code,
        )
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            await asyncio.to_thread(
                database.cancel_yookassa_payment,
                local_payment["payment_ref"],
            )
        raise web.HTTPBadGateway(text="Не удалось создать платёж ЮKassa.")

    if local_payment["promo_code"] and (not payment.get("id") or not _yookassa_payment_matches_order(payment, local_payment)):
        logger.error("YooKassa promo payment does not match the stored order")
        raise web.HTTPBadGateway(text="Не удалось проверить сумму платежа.")
    confirmation_url = (payment.get("confirmation") or {}).get("confirmation_url", "")
    if not isinstance(confirmation_url, str) or urlparse(confirmation_url).scheme != "https":
        logger.error("YooKassa returned an invalid confirmation URL")
        raise web.HTTPBadGateway(text="ЮKassa вернула некорректную ссылку на оплату.")
    if not await asyncio.to_thread(
        database.update_yookassa_payment,
        local_payment["payment_ref"],
        payment.get("id", ""),
        payment.get("status", "pending"),
        confirmation_url,
    ):
        logger.error("Could not persist YooKassa payment")
        raise web.HTTPInternalServerError(text="Не удалось сохранить платёж.")
    if payment.get("status") == "succeeded":
        await _confirm_yookassa_payment(payment.get("id", ""))
    return web.json_response({
        "confirmation_url": confirmation_url,
        "payment_ref": local_payment["payment_ref"],
    })


async def _confirm_yookassa_payment(payment_id: str) -> bool:
    if not payment_id:
        return False
    try:
        payment = await asyncio.to_thread(yookassa.get_payment, payment_id)
    except yookassa.YooKassaError:
        logger.error("Could not verify YooKassa payment")
        return False
    payment_ref = (payment.get("metadata") or {}).get("payment_ref")
    metadata = payment.get("metadata") or {}
    if (
        payment.get("id") != payment_id
        or not isinstance(payment_ref, str)
        or not str(metadata.get("user_id", "")).isdigit()
    ):
        return False
    local_payment = await asyncio.to_thread(
        database.get_yookassa_payment,
        payment_ref,
    )
    if (
        payment.get("id") != payment_id
        or not local_payment
        or not _yookassa_payment_matches_order(payment, local_payment)
    ):
        return False
    if not await asyncio.to_thread(
        database.update_yookassa_payment,
        payment_ref,
        payment_id,
        payment.get("status", "pending"),
        (payment.get("confirmation") or {}).get("confirmation_url", ""),
    ):
        return False
    if payment.get("status") == "succeeded":
        recorded = await asyncio.to_thread(
            database.record_yookassa_payment,
            payment_ref,
            payment,
        )
        if not recorded:
            logger.error("Could not apply YooKassa payment")
        return recorded
    if payment.get("status") == "canceled":
        await asyncio.to_thread(database.cancel_yookassa_payment, payment_ref)
    return False


async def yookassa_webhook(request: web.Request) -> web.Response:
    if not yookassa.is_configured():
        raise web.HTTPServiceUnavailable(text="Payment provider is not configured")
    try:
        notification = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Invalid notification")
    if not isinstance(notification, dict):
        raise web.HTTPBadRequest(text="Invalid notification")
    event = notification.get("event")
    payment_id = (notification.get("object") or {}).get("id")
    if event not in {"payment.succeeded", "payment.canceled"}:
        return web.json_response({"received": True})
    if not isinstance(payment_id, str) or len(payment_id) > 100:
        raise web.HTTPBadRequest(text="Invalid payment id")
    try:
        payment = await asyncio.to_thread(yookassa.get_payment, payment_id)
    except yookassa.YooKassaError:
        logger.error("Could not retrieve YooKassa payment")
        raise web.HTTPBadGateway(text="Could not verify payment")
    metadata = payment.get("metadata") or {}
    payment_ref = metadata.get("payment_ref")
    if not isinstance(payment_ref, str):
        return web.json_response({"received": True})
    local_payment = await asyncio.to_thread(
        database.get_yookassa_payment,
        payment_ref,
    )
    if not local_payment:
        return web.json_response({"received": True})
    if event == "payment.canceled":
        if (
            payment.get("id") != payment_id
            or payment.get("status") != "canceled"
            or not _yookassa_payment_matches_order(payment, local_payment)
        ):
            raise web.HTTPBadRequest(text="Payment does not match the stored order")
        updated = await asyncio.to_thread(
            database.update_yookassa_payment,
            payment_ref,
            payment_id,
            "canceled",
        )
        if not updated:
            raise web.HTTPBadRequest(text="Payment does not match the stored order")
        await asyncio.to_thread(database.cancel_yookassa_payment, payment_ref)
        return web.json_response({"received": True})
    if payment.get("status") != "succeeded":
        raise web.HTTPBadGateway(text="Payment is not confirmed yet")
    if not await _confirm_yookassa_payment(payment_id):
        raise web.HTTPBadGateway(text="Payment could not be applied")
    return web.json_response({"received": True})


async def cancel_subscription_renewal(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    canceled = await asyncio.to_thread(
        database.cancel_yookassa_auto_renewal,
        user["id"],
    )
    if not canceled:
        raise web.HTTPConflict(text="Автопродление не включено.")
    access = await asyncio.to_thread(database.get_subscription_access, user["id"])
    return web.json_response({
        "canceled": True,
        "paid_until": access["paid_until"],
    })


async def save_profile(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")

    required_fields = {
        "work_type", "vehicle_type", "vehicle_make", "vehicle_model", "city",
        "base_bonus_level", "vehicle_year", "fuel_type", "weekly_income_goal",
        "reminders_enabled",
        *database.DOCUMENT_FIELDS,
    }
    if set(payload) != required_fields:
        raise web.HTTPBadRequest(text="Profile fields are incomplete or unsupported")
    if (
        not isinstance(payload["work_type"], str)
        or payload["work_type"] not in WORK_TYPES
    ):
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    directions = await asyncio.to_thread(database.get_driver_directions, user["id"])
    if payload["work_type"] not in directions:
        raise web.HTTPBadRequest(text="Add this work direction before saving it")
    if (
        not isinstance(payload["vehicle_type"], str)
        or payload["vehicle_type"] not in VEHICLE_TYPES
    ):
        raise web.HTTPBadRequest(text="Choose a supported vehicle type")
    if (
        not isinstance(payload["fuel_type"], str)
        or payload["fuel_type"] not in FUEL_TYPES
    ):
        raise web.HTTPBadRequest(text="Choose a supported fuel type")
    if (
        not isinstance(payload["base_bonus_level"], str)
        or payload["base_bonus_level"] not in BASE_BONUS_LEVELS
    ):
        raise web.HTTPBadRequest(text="Choose a supported base bonus level")
    if not isinstance(payload["reminders_enabled"], bool):
        raise web.HTTPBadRequest(text="reminders_enabled must be true or false")

    profile = {
        "work_type": payload["work_type"],
        "vehicle_type": payload["vehicle_type"],
        "base_bonus_level": payload["base_bonus_level"],
        "fuel_type": payload["fuel_type"],
        "reminders_enabled": int(payload["reminders_enabled"] is True),
        "weekly_income_goal": _validated_amount(
            payload, "weekly_income_goal", maximum=1_000_000
        ),
    }
    for field in ("vehicle_make", "vehicle_model"):
        value = payload[field]
        if not isinstance(value, str) or len(value.strip()) > 80:
            raise web.HTTPBadRequest(text=f"{field} must be a string up to 80 characters")
        profile[field] = value.strip()
    city = payload["city"]
    if not isinstance(city, str) or len(city.strip()) > 80:
        raise web.HTTPBadRequest(text="city must be a string up to 80 characters")
    profile["city"] = city.strip()

    vehicle_year = payload["vehicle_year"]
    if vehicle_year in (None, ""):
        profile["vehicle_year"] = None
    elif (
        isinstance(vehicle_year, bool)
        or not isinstance(vehicle_year, int)
        or not 1980 <= vehicle_year <= 2100
    ):
        raise web.HTTPBadRequest(text="vehicle_year is outside the supported range")
    else:
        profile["vehicle_year"] = vehicle_year

    for field in database.DOCUMENT_FIELDS:
        value = payload[field]
        if value in (None, ""):
            profile[field] = None
            continue
        if not isinstance(value, str):
            raise web.HTTPBadRequest(text=f"{field} must be a date or empty")
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError:
            raise web.HTTPBadRequest(text=f"{field} must use YYYY-MM-DD format")
        if parsed_date.isoformat() != value:
            raise web.HTTPBadRequest(text=f"{field} must use YYYY-MM-DD format")
        profile[field] = value

    await asyncio.to_thread(database.save_driver_profile, user["id"], profile)
    return web.json_response({"saved": True})


async def submit_coefficient(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "observations")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")

    district = payload.get("district") if isinstance(payload, dict) else None
    work_type = payload.get("work_type") if isinstance(payload, dict) else None
    legacy_submission = work_type is None
    if legacy_submission:
        # Old clients sent multipliers without a role. Only a taxi-only account is unambiguous.
        if await asyncio.to_thread(database.get_driver_directions, user["id"]) != ["taxi"]:
            raise web.HTTPBadRequest(text="Choose taxi or courier")
        work_type = "taxi"
    elif not isinstance(work_type, str) or work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    elif work_type not in await asyncio.to_thread(
        database.get_driver_directions,
        user["id"],
    ):
        raise web.HTTPNotFound(text="This work direction is not set up")

    value_field = (
        "increase_percent"
        if work_type == "courier" and not legacy_submission
        else "coefficient"
    )
    coefficient = payload.get(value_field) if isinstance(payload, dict) else None
    weather = payload.get("weather", "") if isinstance(payload, dict) else ""
    if district not in config.MOSCOW_DISTRICTS:
        raise web.HTTPBadRequest(text="Choose a district from the list")
    if isinstance(coefficient, bool) or not isinstance(coefficient, (int, float)):
        if work_type == "courier" and not legacy_submission:
            raise web.HTTPBadRequest(
                text="Coefficient increase must be a percentage from 0 to 400"
            )
        raise web.HTTPBadRequest(text="Coefficient must be a number from 0.5 to 5")
    if work_type == "courier" and not legacy_submission:
        if not math.isfinite(coefficient) or not 0 <= coefficient <= 400:
            raise web.HTTPBadRequest(
                text="Coefficient increase must be a percentage from 0 to 400"
            )
        # Existing consumers store coefficients as multipliers (80% -> 1.8x).
        coefficient = 1 + coefficient / 100
    elif not math.isfinite(coefficient) or not 0.5 <= coefficient <= 5:
        raise web.HTTPBadRequest(text="Coefficient must be a number from 0.5 to 5")
    if weather not in WEATHER_OPTIONS:
        raise web.HTTPBadRequest(text="Choose a supported weather option")

    saved = database.add_coefficient(
        user_id=user["id"],
        username=user.get("username", ""),
        district=district,
        coefficient=float(coefficient),
        work_type=work_type,
        weather=weather,
    )
    if not saved:
        logger.error("Mini App could not save a coefficient")
        raise web.HTTPInternalServerError(text="Could not save coefficient")
    return web.json_response({"saved": True})


async def submit_driver_report(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "observations")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict) or set(payload) != {
        "work_type", "category", "district", "details",
    }:
        raise web.HTTPBadRequest(text="Report fields are incomplete or unsupported")

    work_type = payload["work_type"]
    category = payload["category"]
    district = payload["district"]
    details = payload["details"]
    if not isinstance(work_type, str) or work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    if (
        not isinstance(category, str)
        or category not in REPORT_CATEGORIES[work_type]
    ):
        raise web.HTTPBadRequest(text="Choose a supported report category")
    if not isinstance(district, str) or district not in config.MOSCOW_DISTRICTS:
        raise web.HTTPBadRequest(text="Choose a district from the list")
    if not isinstance(details, str) or len(details.strip()) > 280:
        raise web.HTTPBadRequest(text="Details must be up to 280 characters")

    result = await asyncio.to_thread(
        database.add_driver_report,
        user["id"],
        work_type,
        category,
        district,
        details.strip(),
    )
    if not result["created"]:
        if result["reason"] == "duplicate":
            raise web.HTTPConflict(text="You recently sent the same report")
        raise web.HTTPTooManyRequests(text="Report limit reached; try again later")
    return web.json_response({"saved": True, "report_id": result["report_id"]})


async def get_driver_reports(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    await _require_feature(user, "observations")
    work_type = request.query.get("work_type", "taxi")
    if work_type not in WORK_TYPES:
        raise web.HTTPBadRequest(text="Choose taxi or courier")
    reports = await asyncio.to_thread(
        database.get_active_driver_reports,
        work_type,
    )
    return web.json_response(
        {"reports": reports},
        headers={"Cache-Control": "no-store"},
    )


async def admin_users(request: web.Request) -> web.Response:
    _admin_user(request)
    raw_user_id = request.query.get("user_id", "").strip()
    user_id = None
    if raw_user_id:
        try:
            user_id = int(raw_user_id)
        except ValueError:
            raise web.HTTPBadRequest(text="user_id must be a positive integer")
        if user_id <= 0:
            raise web.HTTPBadRequest(text="user_id must be a positive integer")
    users = await asyncio.to_thread(database.get_admin_users, user_id)
    return web.json_response(
        {"users": users},
        headers={"Cache-Control": "no-store"},
    )


async def admin_user_status(request: web.Request) -> web.Response:
    admin = _admin_user(request)
    user_id = int(request.match_info["user_id"])
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    if set(payload) != {"is_active", "reason"}:
        raise web.HTTPBadRequest(text="Expected is_active and reason")
    try:
        result = await asyncio.to_thread(
            database.set_admin_user_active,
            user_id,
            payload["is_active"],
            admin["id"],
            payload["reason"],
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def admin_summary(request: web.Request) -> web.Response:
    _admin_user(request)
    summary = await asyncio.to_thread(database.get_admin_summary)
    summary["data_sources"] = await asyncio.to_thread(
        external_factors.get_data_source_status
    )
    return web.json_response(summary, headers={"Cache-Control": "no-store"})


async def admin_reports(request: web.Request) -> web.Response:
    _admin_user(request)
    reports = await asyncio.to_thread(database.get_driver_reports_for_admin)
    return web.json_response(
        {"reports": reports},
        headers={"Cache-Control": "no-store"},
    )


async def get_news(request: web.Request) -> web.Response:
    kind = request.query.get("kind", "news")
    work_type = request.query.get("work_type")
    category_slug = request.query.get("category") or None
    try:
        categories = await asyncio.to_thread(database.get_news_categories)
        posts = await asyncio.to_thread(
            database.get_news_posts,
            kind,
            work_type,
            category_slug,
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response({
        "categories": categories,
        "posts": posts,
    })


async def submit_news(request: web.Request) -> web.Response:
    user = await _onboarded_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    title = payload.get("title")
    summary = payload.get("summary")
    category_slug = payload.get("category_slug")
    source_url = payload.get("source_url", "")
    image_url = payload.get("image_url", "")
    if not isinstance(title, str) or not 5 <= len(title.strip()) <= 150:
        raise web.HTTPBadRequest(text="title must contain 5 to 150 characters")
    if not isinstance(summary, str) or not 10 <= len(summary.strip()) <= 4000:
        raise web.HTTPBadRequest(text="summary must contain 10 to 4000 characters")
    if not isinstance(category_slug, str) or not category_slug:
        raise web.HTTPBadRequest(text="Choose a news category")
    if not isinstance(source_url, str) or len(source_url) > 1000:
        raise web.HTTPBadRequest(text="Invalid source_url")
    if not isinstance(image_url, str) or len(image_url) > 1000:
        raise web.HTTPBadRequest(text="Invalid image_url")
    if source_url.strip() and not _is_http_url(source_url.strip()):
        raise web.HTTPBadRequest(text="News links must use http or https")
    if image_url.strip() and not _is_http_url(
        image_url.strip(),
        require_https=True,
    ):
        raise web.HTTPBadRequest(text="News images must use https")
    submission = await asyncio.to_thread(
        database.submit_news,
        user["id"],
        title.strip(),
        summary.strip(),
        category_slug,
        source_url.strip(),
        image_url.strip(),
    )
    return web.json_response({"submitted": True, "submission": submission})


async def admin_news(request: web.Request) -> web.Response:
    admin = _admin_user(request)
    action = request.method
    if action == "GET":
        submissions = await asyncio.to_thread(database.get_pending_news_submissions)
        categories = await asyncio.to_thread(database.get_news_categories, False)
        return web.json_response({
            "submissions": submissions,
            "categories": categories,
        })
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    if payload.get("action") == "upsert_category":
        slug = payload.get("slug")
        title = payload.get("title")
        audience = payload.get("audience")
        sort_order = payload.get("sort_order", 0)
        active = payload.get("active", True)
        if (
            not isinstance(slug, str)
            or not isinstance(title, str)
            or not isinstance(audience, str)
            or not isinstance(sort_order, int)
            or not isinstance(active, bool)
        ):
            raise web.HTTPBadRequest(text="Invalid news category payload")
        try:
            category = await asyncio.to_thread(
                database.upsert_news_category,
                slug.strip(),
                title.strip(),
                audience,
                sort_order,
                active,
                admin["id"],
            )
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"saved": True, "category": category})
    if payload.get("action") == "create_post":
        kind = payload.get("kind")
        title = payload.get("title")
        summary = payload.get("summary", "")
        body = payload.get("body", "")
        category_slug = payload.get("category_slug", "general")
        source_name = payload.get("source_name", "")
        source_url = payload.get("source_url", "")
        image_url = payload.get("image_url", "")
        relevant_profiles = payload.get("relevant_profiles", [])
        publish = payload.get("publish", False)
        if (
            not isinstance(kind, str)
            or not isinstance(title, str)
            or not isinstance(summary, str)
            or not isinstance(body, str)
            or not isinstance(category_slug, str)
            or not isinstance(source_name, str)
            or not isinstance(source_url, str)
            or not isinstance(image_url, str)
            or not isinstance(relevant_profiles, list)
            or not isinstance(publish, bool)
        ):
            raise web.HTTPBadRequest(text="Invalid news post payload")
        if not 3 <= len(title.strip()) <= 150:
            raise web.HTTPBadRequest(text="title must contain 3 to 150 characters")
        if source_url.strip() and not _is_http_url(source_url.strip()):
            raise web.HTTPBadRequest(text="News links must use http or https")
        if image_url.strip() and not _is_http_url(
            image_url.strip(),
            require_https=True,
        ):
            raise web.HTTPBadRequest(text="News images must use https")
        try:
            post = await asyncio.to_thread(
                database.create_news_post,
                admin["id"],
                kind,
                title.strip(),
                summary.strip(),
                body.strip(),
                category_slug,
                source_name.strip(),
                source_url.strip(),
                image_url.strip(),
                relevant_profiles,
                publish,
            )
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({"saved": True, "post": post})
    if "submission_id" in payload:
        submission_id = payload["submission_id"]
        status = payload.get("status")
        comment = payload.get("moderator_comment", "")
        if not isinstance(submission_id, int) or not isinstance(status, str):
            raise web.HTTPBadRequest(text="Invalid moderation payload")
        if not isinstance(comment, str) or len(comment) > 1000:
            raise web.HTTPBadRequest(text="Invalid moderator comment")
        try:
            submission = await asyncio.to_thread(
                database.moderate_news_submission,
                admin["id"],
                submission_id,
                status,
                comment.strip(),
            )
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        if not submission:
            raise web.HTTPNotFound(text="Submission not found")
        return web.json_response({"updated": True, "submission": submission})
    raise web.HTTPBadRequest(text="Unsupported admin news action")


async def moderate_driver_report(request: web.Request) -> web.Response:
    _admin_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict) or set(payload) != {"status"}:
        raise web.HTTPBadRequest(text="A report status is required")
    status = payload["status"]
    if not isinstance(status, str) or status not in {"active", "hidden"}:
        raise web.HTTPBadRequest(text="Choose active or hidden status")
    try:
        report_id = int(request.match_info["report_id"])
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(text="Report ID must be an integer")
    updated = await asyncio.to_thread(
        database.set_driver_report_status,
        report_id,
        status,
    )
    if not updated:
        raise web.HTTPNotFound(text="Report not found")
    return web.json_response({"updated": True})


async def export_personal_data(request: web.Request) -> web.Response:
    user = _authenticated_user(request)
    data = await asyncio.to_thread(database.export_user_data, user["id"])
    return web.json_response(
        data,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="moventa-data-export.json"',
        },
    )


async def delete_personal_data(request: web.Request) -> web.Response:
    user = _authenticated_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        raise web.HTTPBadRequest(text="Request body must be valid JSON")
    if not isinstance(payload, dict) or set(payload) != {"confirm"} or payload["confirm"] is not True:
        raise web.HTTPBadRequest(text="Explicit confirmation is required")
    if await asyncio.to_thread(
        database.has_active_paid_subscription,
        user["id"],
    ):
        raise web.HTTPConflict(
            text="Cancel the active Telegram subscription before deleting the account"
        )
    await asyncio.to_thread(database.delete_user_data, user["id"])
    return web.json_response({"deleted": True})


def create_app(*, discard_order_drafts=None) -> web.Application:
    try:
        local_ocr_assets.restore_local_ocr_assets(Path(config.DB_PATH).parent, STATIC_DIR)
    except (OSError, ValueError, BadZipFile):
        logging.getLogger(__name__).warning("Local OCR preview unavailable; manual order flow retained")
    app = web.Application(
        middlewares=[
            api_rate_limit_middleware,
            static_no_store_middleware,
        ]
    )
    app.router.add_get("/", index)
    app.router.add_static("/static/", path=STATIC_DIR)
    app.router.add_get("/api/districts", district_catalog)
    app.router.add_get("/api/map-config", map_config)
    app.router.add_get("/api/weather", city_weather)
    app.router.add_get("/api/courier/shift-planner", courier_shift_planner)
    app.router.add_put("/api/courier/shift-planner", courier_shift_planner)
    app.router.add_get("/api/taxi/shift-planner", taxi_shift_planner)
    app.router.add_put("/api/taxi/shift-planner", taxi_shift_planner)
    app.router.add_get("/api/dashboard", dashboard)
    app.router.add_get("/api/overview/insights", overview_insights)
    app.router.add_get("/api/profile", get_profile)
    app.router.add_post("/api/subscription/payment", create_subscription_payment)
    app.router.add_post("/api/subscription/promo-preview", preview_partner_promo)
    app.router.add_get("/api/partner/dashboard", get_partner_dashboard)
    app.router.add_post("/api/partner/payout", request_partner_payout)
    app.router.add_get(
        "/api/admin/partners/register",
        admin_partner_register,
    )
    app.router.add_get("/api/admin/partners", admin_partner)
    app.router.add_post("/api/admin/partners", admin_partner)
    app.router.add_get("/api/admin/gamification", admin_gamification)
    app.router.add_post("/api/admin/gamification", admin_gamification)
    app.router.add_post(
        "/api/subscription/cancel-renewal",
        cancel_subscription_renewal,
    )
    app.router.add_post("/api/yookassa/webhook", yookassa_webhook)
    app.router.add_get("/api/onboarding/documents", onboarding_documents)
    app.router.add_post("/api/onboarding", complete_onboarding)
    app.router.add_put("/api/profile", save_profile)
    app.router.add_put("/api/profile/active", set_active_work_profile)
    app.router.add_post("/api/profile/directions", add_profile_direction)
    app.router.add_put(
        "/api/notifications/preferences",
        save_notification_preferences,
    )
    app.router.add_post("/api/coefficients", submit_coefficient)
    app.router.add_post("/api/shifts", submit_shift)
    async def own_history(request):
        user = await _onboarded_user(request)
        version = None
        if request.method == "POST":
            payload = await _order_json(request)
            version = payload.get("version")
            if (set(payload) != {"confirm", "version"} or payload["confirm"] != "УДАЛИТЬ"
                    or not isinstance(version, str) or len(version) != 64):
                raise web.HTTPBadRequest(text="Confirm clearing your own order history")
        result = await asyncio.to_thread(database.own_order_history, user["id"], version)
        if result is None:
            raise web.HTTPConflict(text="History changed")
        if version is not None and discard_order_drafts:
            discard_order_drafts(user["id"])
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    app.router.add_get("/api/orders/clear", own_history)
    app.router.add_post("/api/orders/clear", own_history)
    app.router.add_get("/api/orders", get_work_orders)
    app.router.add_get("/legal", legal_index)
    app.router.add_get("/api/support/requests", support_request)
    app.router.add_post("/api/support/requests", support_request)
    app.router.add_get("/api/admin/support/requests", admin_support_request)
    app.router.add_patch(r"/api/admin/support/requests/{id:[0-9]{1,18}}", admin_support_request)
    app.router.add_get("/legal/{document}", legal_document)
    app.router.add_get("/api/privacy/consents", privacy_consents)
    app.router.add_post("/api/privacy/consents", privacy_consents)
    app.router.add_post("/api/activity/recommendation", recommendation_open)
    app.router.add_get("/api/orders/summary", get_work_orders_summary)
    app.router.add_post("/api/orders/manual", manual_order)
    for method in ("GET", "PATCH", "DELETE"):
        app.router.add_route(method, r"/api/orders/{order_id:\d+}", individual_order)
    for method in ("GET", "PATCH", "POST", "DELETE"):
        app.router.add_route(method, r"/api/order-candidates/{candidate_id:\d+}", order_candidate)
    app.router.add_get(r"/api/orders/{order_id:\d+}/reconcile", reconcile_order)
    app.router.add_post(r"/api/orders/{order_id:\d+}/reconcile", reconcile_order)
    app.router.add_get("/api/shifts/active", get_active_shift)
    app.router.add_post("/api/shifts/start", start_active_shift)
    app.router.add_post("/api/shifts/{shift_id}/active", update_active_shift)
    app.router.add_post("/api/shifts/{shift_id}/complete", complete_active_shift)
    app.router.add_patch("/api/shifts/{shift_id}", edit_completed_shift)
    app.router.add_get("/api/goals", get_work_goals)
    app.router.add_put("/api/goals", save_work_goal)
    app.router.add_post("/api/goals/deactivate", deactivate_work_goal)
    app.router.add_get("/api/gamification", get_gamification)
    app.router.add_post("/api/gamification/action", record_gamification_action)
    app.router.add_get("/api/rewards", rewards)
    app.router.add_post("/api/rewards/{action:claim|redeem|frame}", rewards)
    app.on_response_prepare.append(reward_journey_cache_control)
    app.router.add_get("/api/rewards/journey", reward_journey)
    app.router.add_post("/api/rewards/journey/{action:select|claim|equip}", reward_journey)
    app.router.add_get("/api/reports", get_driver_reports)
    app.router.add_post("/api/reports", submit_driver_report)
    app.router.add_get("/api/news", get_news)
    app.router.add_post("/api/news/submissions", submit_news)
    app.router.add_get("/api/admin/news", admin_news)
    app.router.add_post("/api/admin/news", admin_news)
    app.router.add_get("/api/admin/summary", admin_summary)
    app.router.add_get("/api/admin/users", admin_users)
    app.router.add_patch(
        "/api/admin/users/{user_id:\\d+}",
        admin_user_status,
    )
    app.router.add_get("/api/admin/reports", admin_reports)
    app.router.add_patch(
        "/api/admin/reports/{report_id:\\d+}",
        moderate_driver_report,
    )
    app.router.add_get("/api/privacy/export", export_personal_data)
    app.router.add_post("/api/privacy/delete", delete_personal_data)
    return app
