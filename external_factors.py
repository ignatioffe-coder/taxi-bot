"""Внешние факторы спроса: погода и плотность заведений.

Слой отделён от движка прогноза намеренно: `demand_forecasting` остаётся
чистой функцией, а эти данные подаются снаружи. Так прогноз можно тестировать
без сети, а при недоступности источника — работать без него.

Источники:
  * Open-Meteo — погода, бесплатно и без ключа (ТЗ, п. 12);
  * OpenStreetMap — плотность заведений по районам, снимок в
    static/district-poi.json (ТЗ, п. 8.2), строится tools/build_poi_density.py.
"""

import json
import logging
import math
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

import config

ROOT = Path(__file__).resolve().parent
POI_PATH = ROOT / "static" / "district-poi.json"
COMMUNITY_SIGNALS_PATH = ROOT / "static" / "telegram-community-signals.json"
DISTRICT_CENTERS_PATH = ROOT / "static" / "district-centers.json"
LOGGER = logging.getLogger(__name__)

MOSCOW_LAT = 55.7558
MOSCOW_LON = 37.6173

# Первый этап — Москва (ТЗ, п. 2.3). Если в конфиге появится TZ, возьмём его.
TIMEZONE = getattr(config, "TZ", "Europe/Moscow")

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_TIMEOUT = 8
WEATHER_CACHE_TTL = 600

# Коды WMO -> (описание, эмодзи, насколько усиливает спрос 0..1)
WMO = {
    0: ("Ясно", "☀️", 0.0),
    1: ("Преимущественно ясно", "🌤️", 0.0),
    2: ("Переменная облачность", "⛅", 0.0),
    3: ("Пасмурно", "☁️", 0.1),
    45: ("Туман", "🌫️", 0.2),
    48: ("Изморозь", "🌫️", 0.2),
    51: ("Слабая морось", "🌦️", 0.3),
    53: ("Морось", "🌦️", 0.4),
    55: ("Сильная морось", "🌧️", 0.5),
    56: ("Ледяная морось", "🌧️", 0.5),
    57: ("Сильная ледяная морось", "🌧️", 0.6),
    61: ("Небольшой дождь", "🌦️", 0.4),
    63: ("Дождь", "🌧️", 0.6),
    65: ("Сильный дождь", "🌧️", 0.8),
    66: ("Ледяной дождь", "🌧️", 0.7),
    67: ("Сильный ледяной дождь", "🌧️", 0.9),
    71: ("Небольшой снег", "🌨️", 0.5),
    73: ("Снег", "🌨️", 0.7),
    75: ("Сильный снег", "❄️", 0.9),
    77: ("Снежная крупа", "🌨️", 0.6),
    80: ("Небольшой ливень", "🌦️", 0.5),
    81: ("Ливень", "🌧️", 0.7),
    82: ("Сильный ливень", "⛈️", 0.9),
    85: ("Небольшой снегопад", "🌨️", 0.6),
    86: ("Сильный снегопад", "❄️", 0.9),
    95: ("Гроза", "⛈️", 0.9),
    96: ("Гроза с градом", "⛈️", 1.0),
    99: ("Сильная гроза с градом", "⛈️", 1.0),
}

_lock = threading.Lock()
_weather_cache: dict = {"value": None, "at": 0.0}
_poi_cache: dict = {"value": None}
_community_signals_cache: dict = {"value": None}


def describe_weather(code: int | None) -> tuple[str, str, float]:
    """Возвращает (описание, эмодзи, коэффициент влияния на спрос)."""
    if code is None:
        return ("нет данных", "", 0.0)
    return WMO.get(int(code), ("Неизвестно", "🌡️", 0.1))


def get_weather(force: bool = False) -> dict | None:
    """Текущая погода и ближайший почасовой прогноз в Москве."""
    with _lock:
        cached = _weather_cache["value"]
        if cached and not force and time.monotonic() - _weather_cache["at"] < WEATHER_CACHE_TTL:
            return dict(cached)

    try:
        response = requests.get(
            WEATHER_URL,
            params={
                "latitude": MOSCOW_LAT,
                "longitude": MOSCOW_LON,
                "current": "temperature_2m,precipitation,weather_code,wind_speed_10m",
                "hourly": (
                    "temperature_2m,precipitation_probability,precipitation,rain,"
                    "snowfall,weather_code,wind_speed_10m,wind_gusts_10m"
                ),
                "timezone": TIMEZONE,
            },
            timeout=WEATHER_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        current = payload.get("current") or {}
        code = current.get("weather_code")
        text, emoji, impact = describe_weather(code)
        hourly = payload.get("hourly") or {}
        forecast = []
        times = hourly.get("time") or []
        current_time = current.get("time")
        for index, forecast_time in enumerate(times):
            if current_time and forecast_time < current_time:
                continue
            forecast_code = _hourly_value(hourly, "weather_code", index)
            forecast_text, forecast_emoji, forecast_impact = describe_weather(
                forecast_code
            )
            forecast.append({
                "time": forecast_time.split("T")[-1][:5],
                "valid_at": forecast_time,
                "temperature": _hourly_value(hourly, "temperature_2m", index),
                "precipitation_probability": _hourly_value(
                    hourly, "precipitation_probability", index
                ),
                "precipitation": _hourly_value(hourly, "precipitation", index),
                "rain": _hourly_value(hourly, "rain", index),
                "snowfall": _hourly_value(hourly, "snowfall", index),
                "wind": _hourly_value(hourly, "wind_speed_10m", index),
                "wind_gusts": _hourly_value(hourly, "wind_gusts_10m", index),
                "code": forecast_code,
                "text": forecast_text,
                "emoji": forecast_emoji,
                "impact": forecast_impact,
            })
            if len(forecast) == 3:
                break
        value = {
            "observed_at": current_time,
            "temperature": current.get("temperature_2m"),
            "precipitation": current.get("precipitation"),
            "wind": current.get("wind_speed_10m"),
            "code": code,
            "text": text,
            "emoji": emoji,
            "impact": impact,
            "forecast": forecast,
            "source": "open-meteo",
        }
    except Exception:  # noqa: BLE001 - погода не должна ронять прогноз
        return None

    with _lock:
        _weather_cache["value"] = value
        _weather_cache["at"] = time.monotonic()
    return dict(value)


def _hourly_value(hourly: dict, key: str, index: int):
    values = hourly.get(key) or []
    return values[index] if index < len(values) else None


def load_poi_density() -> dict:
    """Плотность заведений по районам из локального снимка OSM."""
    with _lock:
        if _poi_cache["value"] is not None:
            return _poi_cache["value"]
    if not POI_PATH.exists():
        with _lock:
            _poi_cache["value"] = {}
        return {}
    snapshot_date = None
    try:
        payload = json.loads(POI_PATH.read_text(encoding="utf-8"))
        districts = payload.get("districts") or {}
        stamp = payload.get("generated_at")
        if isinstance(stamp, str):
            snapshot_date = datetime.fromisoformat(stamp).date().isoformat()
    except Exception:  # noqa: BLE001 - битый снимок не должен ломать прогноз
        districts = {}
    with _lock:
        _poi_cache["value"] = districts
        _poi_cache["snapshot_date"] = snapshot_date
    return districts


POI_WEIGHTS = {"food": 1.0, "shop": 0.6, "education": 0.4, "service": 0.2}


def poi_scores(density: dict | None = None) -> dict[str, float]:
    """Нормированная 0..1 насыщенность районов заведениями.

    Считается один раз на словарь: ранг района относительно остальных,
    чтобы один аномальный район не сжимал шкалу для всех.
    """
    rows = density if density is not None else load_poi_density()
    if not rows:
        return {}
    raw = {
        name: sum(values.get(category, 0) * weight for category, weight in POI_WEIGHTS.items())
        for name, values in rows.items()
    }
    ordered = sorted(value for value in raw.values() if value > 0)
    if not ordered:
        return {}
    import bisect

    return {
        name: bisect.bisect_right(ordered, value) / len(ordered)
        for name, value in raw.items()
        if value > 0
    }


def poi_index(district: str, density: dict | None = None) -> float | None:
    """0..1 — насколько район насыщен точками питания, магазинами и вузами."""
    return poi_scores(density).get(district)


def load_community_signals() -> dict:
    """Агрегированный и обезличенный снимок Telegram-сигналов."""
    with _lock:
        if _community_signals_cache["value"] is not None:
            return _community_signals_cache["value"]
    try:
        payload = json.loads(
            COMMUNITY_SIGNALS_PATH.read_text(encoding="utf-8")
        )
        value = payload if isinstance(payload, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        value = {}
    with _lock:
        _community_signals_cache["value"] = value
    return value


def community_demand_impacts(now=None) -> tuple[dict[str, float], dict[str, dict]]:
    """Короткий осторожный множитель по району и часу.

    Возвращает только слабые сигналы из месячного обезличенного экспорта:
    от -3% до +3%. Грубый сетевой контекст не считается фактическим спросом.
    """
    snapshot = load_community_signals()
    moment = now or config.get_moscow_time()
    age_days = _snapshot_age_days(snapshot.get("date_to"), moment)
    if snapshot.get("date_to") and (age_days is None or age_days < 0 or age_days >= 60):
        return {}, {}
    # An archived community signal is not a live observation. Preserve the
    # existing small bound and taper it after two weeks.
    freshness = 1.0 if age_days is None or age_days <= 14 else (60 - age_days) / 46
    hour = str(moment.hour)
    impacts: dict[str, float] = {}
    details: dict[str, dict] = {}
    for district, rows in (snapshot.get("district_hourly") or {}).items():
        row = rows.get(hour) or {}
        try:
            score = float(row.get("demand_score") or 0)
            messages = int(row.get("messages") or 0)
        except (TypeError, ValueError):
            continue
        if messages < 3 or not math.isfinite(score) or abs(score) < 0.25:
            continue
        impact = max(-0.03, min(0.03, score * 0.03)) * freshness
        impacts[district] = round(impact, 4)
        details[district] = {
            "messages": messages,
            "demand_score": round(score, 3),
            "age_days": age_days,
            "freshness_weight": round(freshness, 3),
            "categories": row.get("categories") or {},
        }
    return impacts, details


def _read_source_snapshot(path: Path) -> tuple[str, dict | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", None
    except (OSError, json.JSONDecodeError):
        return "invalid", None
    if not isinstance(payload, dict):
        return "invalid", None
    return "available", payload


def _snapshot_age_days(value, now: datetime) -> int | None:
    if not value:
        return None
    try:
        raw = str(value)
        if "T" in raw:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if moment.tzinfo is not None:
                moment = moment.astimezone(config.MOSCOW_TZ).replace(tzinfo=None)
        else:
            moment = datetime.strptime(raw, "%d.%m.%Y")
    except (TypeError, ValueError):
        return None
    return (now.date() - moment.date()).days


def get_data_source_status(now: datetime | None = None) -> list[dict]:
    """Describe configured sources and local snapshots without network requests."""
    moment = now or config.get_moscow_time()
    if moment.tzinfo is not None:
        moment = moment.astimezone(config.MOSCOW_TZ).replace(tzinfo=None)
    sources = [
        {
            "name": "Погода · Open-Meteo",
            "status": "Без API-ключа",
            "details": "Подключение проверяется при запросе погоды.",
        },
        {
            "name": "Пробки · TomTom",
            "status": (
                "Настроен" if config.TOMTOM_TRAFFIC_API_KEY else "Не настроен"
            ),
            "details": "Ключ не отображается; проверка API выполняется при прогнозе.",
        },
    ]

    import airports

    sources.append({
        "name": "Расписание прилётов",
        "status": (
            "Настроено" if airports.FLIGHTS_API_URL else "Не настроено"
        ),
        "details": "Используется только при задании FLIGHTS_API_URL.",
    })

    poi_status, poi = _read_source_snapshot(POI_PATH)
    poi_districts = (poi or {}).get("districts") or {}
    if not isinstance(poi_districts, dict):
        poi_districts = {}
    poi_generated = (poi or {}).get("generated_at")
    poi_age = _snapshot_age_days(poi_generated, moment)
    poi_details = f"Районов: {len(poi_districts)}."
    if poi_generated:
        poi_details += f" Снимок от {poi_generated}."
    if poi_age is not None:
        poi_details += f" Возраст: {poi_age} дн."
    sources.append({
        "name": "Плотность точек · OpenStreetMap",
        "status": (
            "Готов" if poi_status == "available" and poi_districts
            else "Нет снимка" if poi_status == "missing"
            else "Ошибка снимка"
        ),
        "details": poi_details,
    })

    centers_status, centers = _read_source_snapshot(
        DISTRICT_CENTERS_PATH
    )
    center_districts = (centers or {}).get("districts") or {}
    if not isinstance(center_districts, dict):
        center_districts = {}
    sources.append({
        "name": "Центры районов · OpenStreetMap",
        "status": (
            "Готов" if centers_status == "available" and center_districts
            else "Нет снимка" if centers_status == "missing"
            else "Ошибка снимка"
        ),
        "details": f"Районов: {len(center_districts)}.",
    })

    import events

    events_status, event_snapshot = _read_source_snapshot(events.EVENTS_PATH)
    event_list = (event_snapshot or {}).get("events")
    if not isinstance(event_list, list):
        event_list = []
        events_status = "invalid"

    local_now = moment
    upcoming = 0
    for event in event_list:
        if not isinstance(event, dict):
            continue
        _, end = events.event_window(event)
        if end is not None and end >= local_now:
            upcoming += 1
    checked_dates = [
        str(event.get("source_checked_at"))
        for event in event_list
        if isinstance(event, dict) and event.get("source_checked_at")
    ]
    events_details = (
        f"Ручной список: {len(event_list)} событий, будущих или текущих: {upcoming}."
    )
    if checked_dates:
        events_details += f" Последняя проверка источника: {max(checked_dates)}."
    sources.append({
        "name": "Городские события",
        "status": (
            "Нет снимка" if events_status == "missing"
            else "Ошибка снимка" if events_status == "invalid"
            else "Нет актуальных событий" if upcoming == 0
            else "Есть актуальные события"
        ),
        "details": events_details,
    })

    community_status, community = _read_source_snapshot(COMMUNITY_SIGNALS_PATH)
    if (
        community_status == "available"
        and not ((community or {}).get("date_from") and (community or {}).get("date_to"))
    ):
        community_status = "invalid"
    period_end = (community or {}).get("date_to")
    community_age = _snapshot_age_days(period_end, moment)
    community_details = "Агрегированный обезличенный снимок."
    if (community or {}).get("date_from") and period_end:
        community_details += (
            f" Период: {(community or {}).get('date_from')} — {period_end}."
        )
    if community_age is not None:
        community_details += f" Возраст данных: {community_age} дн."
    sources.append({
        "name": "Сигналы сообщества",
        "status": (
            "Исторические данные устарели" if community_status == "available" and community_age is not None and community_age >= 60
            else "Исторические данные (пониженный вес)" if community_status == "available" and community_age is not None and community_age > 14
            else "Готов" if community_status == "available"
            else "Нет снимка" if community_status == "missing"
            else "Ошибка снимка"
        ),
        "details": community_details,
    })
    return sources


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками в километрах."""
    radius = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lon / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(a))


def load_live_factors(now=None) -> dict:
    """Факторы для передачи в demand_forecasting.build_forecast."""
    moment = now or config.get_moscow_time()
    airport_impacts: dict = {}
    event_impacts: dict = {}
    traffic_impacts: dict = {}
    community_impacts: dict = {}
    community_details: dict = {}
    centers: dict = {}
    try:
        # Импорт внутри функции: airports и events сами используют этот модуль
        import airports
        import events

        centers = airports.load_centers()
        if centers:
            airport_impacts = airports.load_airport_impacts(moment, centers)
            event_impacts = events.load_event_impacts(moment, centers)
    except Exception:  # noqa: BLE001 - слой факторов не должен ронять прогноз
        airport_impacts, event_impacts = {}, {}

    try:
        import tomtom_traffic

        if centers:
            traffic_impacts = tomtom_traffic.load_traffic_impacts(centers)
    except Exception:  # noqa: BLE001 - внешний источник не должен ронять прогноз
        LOGGER.exception("Не удалось загрузить фактор пробок TomTom")

    try:
        community_impacts, community_details = community_demand_impacts(moment)
    except Exception:  # noqa: BLE001 - локальный снимок не должен ронять прогноз
        LOGGER.exception("Не удалось загрузить Telegram-сигналами")

    poi_density = load_poi_density()
    return {
        "weather": get_weather(),
        "poi_density": poi_density,
        "poi_snapshot_date": _poi_cache.get("snapshot_date") if poi_density else None,
        "airports": airport_impacts,
        "events": event_impacts,
        "traffic": traffic_impacts,
        "community": community_impacts,
        "community_details": community_details,
    }
