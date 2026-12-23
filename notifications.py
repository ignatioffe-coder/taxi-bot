"""Уведомления пользователям (ТЗ, п. 16).

Правила:
  * уважаем настройки из профиля (какие уведомления включены);
  * уважаем «время тишины» и частоту (сразу / раз в час / раз в день);
  * не повторяем одно и то же чаще, чем позволяет частота;
  * пишем коротко — это сообщение в Telegram, а не отчёт.

Вся логика отбора вынесена в чистые функции, чтобы её можно было
проверять тестами без сети и без базы.
"""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta

import config
import crowd_signals
import database
import demand_forecasting
import events
import external_factors

logger = logging.getLogger(__name__)

# Минимальный промежуток между уведомлениями одного вида
FREQUENCY_MINUTES = {"immediate": 15, "hourly": 60, "daily": 1440}

# Какие настройки включают каждый вид уведомления
KIND_PREFERENCES = {
    "demand": ("demand_changes", "promising_areas"),
    "weather": ("weather_changes",),
    "traffic": ("traffic_events",),
    "events": ("city_events",),
}

# Сообщения о дорожной обстановке (ТЗ, п. 14)
TRAFFIC_CATEGORIES = {"traffic", "accident", "road_closure"}
TRAFFIC_LABELS = {
    "traffic": "пробки",
    "accident": "ДТП",
    "road_closure": "перекрытие",
}
TRAFFIC_MIN_FRESHNESS = 0.4
TRAFFIC_MAX_HIGHLIGHTS = 3

# Порог, ниже которого район не упоминаем
MIN_SCORE = 60
# Заметная разница между «сейчас» и горизонтом 30 минут
HORIZON_NOTICE_DELTA = 5
# Погода начинает интересовать, когда влияние достаточно сильное
WEATHER_MIN_IMPACT = 0.5

DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def _clock_minutes(value: str | None) -> int | None:
    """«22:30» -> 1350. Пустая строка или мусор -> None."""
    if not value:
        return None
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hours, minutes = int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours * 60 + minutes


def in_quiet_hours(now: datetime, quiet_start: str | None, quiet_end: str | None) -> bool:
    """Попадает ли время в «тихие часы». Понимает переход через полночь."""
    start = _clock_minutes(quiet_start)
    end = _clock_minutes(quiet_end)
    if start is None or end is None or start == end:
        return False
    current = now.hour * 60 + now.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def in_working_hours(now: datetime, work_start: str | None, work_end: str | None) -> bool:
    """Whether courier notifications fall in the configured work window."""
    start = _clock_minutes(work_start)
    end = _clock_minutes(work_end)
    if start is None or end is None or start == end:
        return True
    current = now.hour * 60 + now.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def is_due(frequency: str | None, now: datetime, last_sent_at: datetime | None) -> bool:
    """Пора ли отправлять, если учитывать частоту."""
    if last_sent_at is None:
        return True
    interval = FREQUENCY_MINUTES.get(frequency or "daily", 1440)
    return now - last_sent_at >= timedelta(minutes=interval)


def _parse_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], DATETIME_FORMAT)
    except ValueError:
        return None


def build_demand_message(
    work_type: str,
    forecast: dict,
    watched_districts: list[str] | None = None,
) -> str | None:
    """Короткое сообщение о перспективных районах. None, если хвастаться нечем."""
    items = forecast.get("items") or []
    watched = set(watched_districts or [])
    # Context and cold-start ranks are not evidence of a demand increase.
    if forecast.get("status") in {"baseline", "insufficient_data", "limited"}:
        return None
    leaders = [
        item for item in items
        if int(item.get("score") or 0) >= MIN_SCORE
        and int(item.get("confidence") or 0) >= 45
        and item.get("method") not in {"poi_baseline", "taxi_context_baseline"}
        and (not watched or item.get("district") in watched)
    ]
    if not leaders:
        return None

    subject = "такси" if work_type == "taxi" else "доставку"
    lines = [f"📈 Относительная оценка спроса на {subject}"]
    for item in leaders[:3]:
        district = item.get("district") or "район"
        score = int(item.get("score") or 0)
        horizon = (item.get("horizons") or {}).get("30")
        if horizon is not None and int(horizon) - score >= HORIZON_NOTICE_DELTA:
            lines.append(f"• {district} — {score} (через 30 мин: {int(horizon)})")
        else:
            lines.append(f"• {district} — {score}")
    lines.append("Открой MOVENTA, чтобы увидеть карту.")
    return "\n".join(lines)


def build_weather_message(work_type: str, weather: dict | None) -> str | None:
    """Сообщение о погоде, если она заметно влияет на спрос."""
    if not weather:
        return None
    try:
        impact = float(weather.get("impact") or 0)
    except (TypeError, ValueError):
        return None
    if impact < WEATHER_MIN_IMPACT:
        return None

    emoji = weather.get("emoji") or "🌧️"
    text = (weather.get("text") or "непогода").lower()
    subject = "такси" if work_type == "taxi" else "доставку"
    return (
        f"{emoji} Сейчас {text}. В такую погоду спрос на {subject} обычно растёт — "
        "хорошее время выйти на смену."
    )


def build_traffic_message(
    report_stats: dict | None,
    now: datetime,
    watched_districts: list[str] | None = None,
) -> str | None:
    """Свежие сообщения о пробках, ДТП и перекрытиях (ТЗ, п. 14, 16)."""
    highlights: list[str] = []
    watched = set(watched_districts or [])
    for district, row in (report_stats or {}).items():
        if watched and district not in watched:
            continue
        category_details = row.get("category_details") or {}
        categories = []
        for category in row.get("report_categories") or []:
            if category not in TRAFFIC_CATEGORIES:
                continue
            detail = category_details.get(category) or row
            updated = detail.get("last_report_update") or row.get(
                "last_report_update"
            )
            if crowd_signals.freshness(updated, now) >= TRAFFIC_MIN_FRESHNESS:
                categories.append(category)
        if not categories:
            continue
        labels = ", ".join(TRAFFIC_LABELS[category] for category in categories)
        highlights.append(f"{district} — {labels}")
        if len(highlights) >= TRAFFIC_MAX_HIGHLIGHTS:
            break

    if not highlights:
        return None
    return (
        "🚗 Дорожная обстановка: " + "; ".join(highlights) + ". "
        "Учти при выборе маршрута и времени выхода."
    )


def build_event_alerts(
    event_list: list[dict],
    now: datetime,
    centers: dict[str, dict],
) -> list[dict]:
    """Prepare only upcoming or in-progress events that affect mapped districts."""
    alerts = []
    for event in event_list:
        start, end = events.event_window(event)
        if start is None or end is None or now > end:
            continue
        impacts = {
            district: impact
            for district, impact in events.event_impacts([event], now, centers).items()
            if impact > 0
        }
        title = (
            str(event.get("title") or "")
            .strip()
            .replace("\n", " ")
            .replace("\r", " ")[:120]
        )
        if not title or not impacts:
            continue
        venue = (
            str(event.get("venue") or "")
            .strip()
            .replace("\n", " ")
            .replace("\r", " ")[:80]
        )
        event_key = hashlib.sha256(
            f"{title}\0{start.isoformat()}\0{venue}".encode("utf-8")
        ).hexdigest()[:16]
        alerts.append({
            "key": event_key,
            "title": title,
            "venue": venue,
            "start": start,
            "district_impacts": impacts,
        })
    alerts.sort(
        key=lambda alert: (
            -max(alert["district_impacts"].values()),
            alert["start"],
        )
    )
    return alerts


def build_event_messages(
    work_type: str,
    alerts: list[dict],
    watched_districts: list[str] | None = None,
    now: datetime | None = None,
) -> list[tuple[str, str]]:
    """Build event alerts relevant to a recipient's working areas."""
    watched = set(watched_districts or [])
    moment = now or config.get_moscow_time()
    messages = []
    for alert in alerts:
        impacts = alert["district_impacts"]
        relevant = {
            district: impact
            for district, impact in impacts.items()
            if not watched or district in watched
        }
        if not relevant:
            continue
        districts = [
            district for district, _ in sorted(
                relevant.items(), key=lambda item: item[1], reverse=True
            )[:2]
        ]
        start = alert["start"]
        start_text = (
            "Событие уже идёт."
            if start <= moment
            else f"Начало {start.strftime('%d.%m в %H:%M')}."
        )
        activity = "спроса на такси" if work_type == "taxi" else "активности доставки"
        venue = f" · {alert['venue']}" if alert["venue"] else ""
        text = (
            f"🎟 Рядом событие: {alert['title']}{venue}.\n"
            f"{start_text} Затронутые районы: {', '.join(districts)}.\n"
            f"Оно может повлиять на {activity}; это ориентир, не гарантия заказов."
        )
        messages.append((f"city_event:{alert['key']}", text))
    return messages


def collect_messages(
    recipient: dict,
    forecast: dict,
    weather: dict | None,
    report_stats: dict | None = None,
    now: datetime | None = None,
    event_alerts: list[dict] | None = None,
) -> list[tuple[str, str]]:
    """Что и в каком виде отправлять этому пользователю с учётом его настроек."""
    work_type = recipient.get("work_type") or "taxi"
    watched_districts = (
        recipient.get("watched_districts") or []
        if work_type == "courier" else []
    )
    messages: list[tuple[str, str]] = []

    if any(recipient.get(field) for field in KIND_PREFERENCES["demand"]):
        text = build_demand_message(work_type, forecast, watched_districts)
        if text:
            messages.append(("demand", text))

    if recipient.get("weather_changes"):
        text = build_weather_message(work_type, weather)
        if text:
            messages.append(("weather", text))

    if any(recipient.get(field) for field in KIND_PREFERENCES["traffic"]) and now:
        text = build_traffic_message(report_stats, now, watched_districts)
        if text:
            messages.append(("traffic", text))

    if any(recipient.get(field) for field in KIND_PREFERENCES["events"]):
        messages.extend(build_event_messages(
            work_type,
            event_alerts or [],
            watched_districts,
            now,
        ))

    return messages


async def send_due_notifications(bot) -> int:
    """Один цикл рассылки. Возвращает число отправленных сообщений."""
    now = config.get_moscow_time()
    factors = await asyncio.to_thread(external_factors.load_live_factors)
    weather = factors.get("weather")
    recipients = await asyncio.to_thread(database.get_notification_recipients)
    # Свежие сообщения о дорожной обстановке считаем один раз на направление
    report_stats_cache: dict[str, dict] = {}
    event_alerts = []
    if any(recipient.get("city_events") for recipient in recipients):
        import airports

        centers = await asyncio.to_thread(airports.load_centers)
        if centers:
            event_list = await asyncio.to_thread(events.load_events)
            event_alerts = build_event_alerts(event_list, now, centers)
    sent = 0

    for recipient in recipients:
        if in_quiet_hours(now, recipient.get("quiet_start"), recipient.get("quiet_end")):
            continue
        work_type = recipient.get("work_type") or "taxi"
        if work_type == "courier" and not in_working_hours(
            now, recipient.get("work_start"), recipient.get("work_end")
        ):
            continue
        try:
            inputs = await asyncio.to_thread(
                database.get_demand_forecast_inputs,
                recipient["user_id"],
                work_type,
            )
            forecast = demand_forecasting.build_forecast(
                work_type, inputs, now=now, factors=factors
            )
        except Exception:
            logger.exception(
                "Не удалось построить прогноз для уведомления, user=%s",
                recipient.get("user_id"),
            )
            continue

        if recipient.get("traffic_events") and work_type not in report_stats_cache:
            report_stats_cache[work_type] = await asyncio.to_thread(
                database.get_driver_report_district_stats, work_type
            )
        report_stats = report_stats_cache.get(work_type)

        for kind, text in collect_messages(
            recipient, forecast, weather, report_stats, now, event_alerts
        ):
            log_kind = kind
            payload = f"work_type={work_type}"
            if kind.startswith("city_event:"):
                event_key = kind.split(":", 1)[1]
                log_kind = "city_events"
                payload = event_key
                already_sent = await asyncio.to_thread(
                    database.notification_was_sent,
                    recipient["user_id"],
                    log_kind,
                    payload,
                )
                if already_sent:
                    continue
            last_raw = await asyncio.to_thread(
                database.get_last_notification_at,
                recipient["user_id"],
                log_kind,
            )
            if not is_due(recipient.get("frequency"), now, _parse_datetime(last_raw)):
                continue
            try:
                await bot.send_message(recipient["user_id"], text)
            except Exception:  # noqa: BLE001 - заблокировал бота и т.п.
                logger.warning(
                    "Не удалось отправить уведомление %s, user=%s",
                    kind,
                    recipient.get("user_id"),
                )
                continue
            await asyncio.to_thread(
                database.log_notification,
                recipient["user_id"],
                log_kind,
                text,
                now.strftime(DATETIME_FORMAT),
                payload,
            )
            sent += 1

    return sent
