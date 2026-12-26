"""Server-owned collection catalogue and progress from the work journal."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite
from typing import Literal


@dataclass(frozen=True)
class Mission:
    id: str
    chapter: str
    title: str
    description: str
    target: int = 1
    role: Literal["all", "taxi", "courier"] = "all"


# Stable IDs identify one-time claims. Week/month chapters have no reset or deadline.
MISSIONS = (
    Mission("first_entry", "start", "Первая запись", "Учтите один завершённый заказ в журнале."),
    Mission("by_hand", "start", "Без скриншота", "Учтите один завершённый заказ вручную."),
    Mission("closed_shift", "start", "Смена за плечами", "Запишите завершённую смену с её рабочим временем."),
    Mission("personal_goal", "start", "Свой ориентир", "Сохраните личную цель в финансах."),
    Mission("three_dates", "start", "Журнал оживает", "Учтите завершённые заказы или смены за три разные даты.", 3),
    Mission("shift_orders", "start", "Счёт известен", "За две разные даты запишите рабочее время смены и фактическое число заказов, включая ноль.", 2),
    Mission("order_costs", "income", "Что осталось", "Укажите фактические расходы трёх учтённых заказов. Явный ноль тоже подходит.", 3),
    Mission("shift_costs", "income", "Итог смены", "В завершённой смене укажите рабочее время и фактические расходы. Явный ноль расходов подходит."),
    Mission("net_hours", "income", "Чистыми за час", "Запишите рабочее время и расходы двух завершённых смен в разные даты.", 2),
    Mission("net_km", "income", "Цена километра", "Укажите фактическое расстояние и расходы двух учтённых заказов.", 2),
    Mission("net_week", "income", "Знай свой доход", "В любой неделе заполните учёт до чистого дохода за три разных дня.", 3),
    Mission("net_month", "income", "Месяц на ладони", "В любом месяце заполните учёт до чистого дохода за пять разных дней.", 5),
    Mission("district_note", "city", "Точка на карте", "Укажите известный район Москвы в уже завершённой смене."),
    Mission("district_return", "city", "Знакомый район", "Отметьте один и тот же известный район в журнале смен за две разные даты.", 2),
    Mission("district_collection", "city", "Город в движении", "Заполните районы в уже имеющейся истории: коллекция отмечает два разных района Москвы.", 2),
    Mission("district_costs", "city", "Итоги по районам", "Укажите район и явные расходы в завершённых сменах за две разные даты.", 2),
    Mission("taxi_district", "city", "Журнал такси", "В смене такси укажите район Москвы и рабочее время.", role="taxi"),
    Mission("courier_zone", "city", "Своя зона доставки", "Сохраните район, транспорт и удобные часы в планировщике курьера.", role="courier"),
    Mission("week_span", "rhythm", "Недели без спешки", "В журнале есть учтённые заказы или смены из трёх разных недель. Подряд считать не нужно.", 3),
    Mission("full_week_span", "rhythm", "Полные недели", "Заполните учёт до чистого дохода минимум за два дня в каждой из двух недель.", 2),
    Mission("month_span", "rhythm", "Сезон журнала", "Соберите учтённые заказы или смены из трёх календарных месяцев в своём темпе, без срока.", 3),
    Mission("same_context", "rhythm", "Свои условия", "Заполните две смены в разные даты, с расходами и временем, в одном районе на одном транспорте.", 2),
    Mission("taxi_rhythm", "rhythm", "Итоги такси", "Запишите расходы и рабочее время смен такси за три разные даты.", 3, "taxi"),
    Mission("courier_rhythm", "rhythm", "Итоги доставки", "Запишите расходы и рабочее время курьерских смен за три разные даты.", 3, "courier"),
)
FRAMES = {
    "start": "Искра",
    "income": "Баланс",
    "city": "Контур города",
    "rhythm": "Ритм",
}
FRAME_REQUIRED = 2


def _eligible_day(value: str | None, today: date) -> date | None:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day if day <= today else None


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _month(day: date) -> tuple[int, int]:
    return day.year, day.month


def _positive(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0


def _net_days(shifts, pending):
    """Compute complete days from the same reconciled totals as the finance screen."""
    by_day = defaultdict(list)
    for day, row in shifts:
        by_day[day].append(row)
    result = {}
    for day, rows in by_day.items():
        if day in pending or any(row["cash_expenses_known"] != 1 for row in rows):
            continue
        gross = sum(row["gross"] for row in rows)
        expenses = sum(row["expenses"] for row in rows)
        if (gross or expenses or any(_positive(row["hours_worked"]) for row in rows)) and isfinite(gross - expenses):
            result[day] = round(gross - expenses, 2)
    return result


def journal_progress(today, orders, shifts, goals, planner, districts):
    """Return catalogue counters and the fully accounted days of the Moscow week."""
    dated_orders = [(day, row) for row in orders if (day := _eligible_day(row["day"], today))]
    counted_orders = [(day, row) for day, row in dated_orders if row["accounting_status"] in ("counted", "included")]
    pending = {day for day, row in dated_orders if row["accounting_status"] == "needs_reconciliation"}
    dated_shifts = [(day, row) for row in shifts if (day := _eligible_day(row["day"], today))]
    journal = [
        (day, row) for day, row in dated_shifts
        if row["source"] != "screenshot_orders"
        and any(_positive(row[field]) for field in ("gross", "expenses", "hours_worked", "orders_count"))
    ]
    time_shifts = [(day, row) for day, row in journal if _positive(row["hours_worked"])]
    complete_shifts = [(day, row) for day, row in time_shifts if row["cash_expenses_known"] == 1]
    district_shifts = [(day, row) for day, row in journal if row["district"] in districts]
    work_days = {day for day, _row in counted_orders + journal}
    net_days = _net_days(dated_shifts, pending)
    net_weeks = Counter(map(_week_start, net_days))
    net_months = Counter(map(_month, net_days))

    district_days = defaultdict(set)
    for day, row in district_shifts:
        district_days[row["district"]].add(day)
    comparable_days = defaultdict(set)
    for day, row in complete_shifts:
        if row["district"] in districts and row["vehicle_type"]:
            key = row["work_type"], row["district"], row["vehicle_type"]
            comparable_days[key].add(day)

    order_costs = [row for _day, row in counted_orders if row["cash_cost_kopeks"] is not None]
    progress = {
        "first_entry": len(counted_orders),
        "by_hand": sum(row["source"] == "manual" for _day, row in counted_orders),
        "closed_shift": len(time_shifts),
        "personal_goal": int(goals),
        "three_dates": len(work_days),
        "shift_orders": len({day for day, row in time_shifts if row["orders_count_known"] == 1}),
        "order_costs": len(order_costs),
        "shift_costs": len(complete_shifts),
        "net_hours": len({day for day, _row in complete_shifts}),
        "net_km": sum(_positive(row["distance_km"]) for row in order_costs),
        "net_week": max(net_weeks.values(), default=0),
        "net_month": max(net_months.values(), default=0),
        "district_note": len(district_shifts),
        "district_return": max(map(len, district_days.values()), default=0),
        "district_collection": len(district_days),
        "district_costs": len({day for day, row in district_shifts if row["cash_expenses_known"] == 1}),
        "taxi_district": sum(row["district"] in districts and row["work_type"] == "taxi" for _day, row in time_shifts),
        "courier_zone": int(planner),
        "week_span": len(set(map(_week_start, work_days))),
        "full_week_span": sum(days >= 2 for days in net_weeks.values()),
        "month_span": len(set(map(_month, work_days))),
        "same_context": max(map(len, comparable_days.values()), default=0),
        "taxi_rhythm": len({day for day, row in complete_shifts if row["work_type"] == "taxi"}),
        "courier_rhythm": len({day for day, row in complete_shifts if row["work_type"] == "courier"}),
    }
    weekly_values = [net for day, net in net_days.items() if day >= _week_start(today)]
    weekly = {"days": len(weekly_values), "net": round(sum(weekly_values), 2) if weekly_values else None}
    return progress, weekly, sorted(district_days)


def mission_snapshot(progress, claims, profiles):
    missions = []
    for definition in MISSIONS:
        selectable = definition.role == "all" or definition.role in profiles
        count = min(progress[definition.id], definition.target) if selectable else 0
        ready = count == definition.target
        claimed_at = claims.get(definition.id)
        if claimed_at:
            state = "claimed" if ready else "suspended"
        else:
            state = "ready" if ready else "progress"
        missions.append({
            "id": definition.id,
            "chapter": definition.chapter,
            "title": definition.title,
            "description": definition.description,
            "role": definition.role,
            "selectable": selectable,
            "progress": count,
            "target": definition.target,
            "claimed_at": claimed_at,
            "state": state,
        })
    return missions


def frame_snapshot(missions):
    claimed = Counter(mission["chapter"] for mission in missions if mission["state"] == "claimed")
    return [
        {"id": chapter, "chapter": chapter, "title": title, "required": FRAME_REQUIRED,
         "progress": min(claimed[chapter], FRAME_REQUIRED), "unlocked": claimed[chapter] >= FRAME_REQUIRED}
        for chapter, title in FRAMES.items()
    ]
