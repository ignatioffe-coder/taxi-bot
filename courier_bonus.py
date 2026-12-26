"""Personal courier demand observations. Payouts are recorded separately."""

from datetime import date
import re

import config

from screenshot_orders import BASE_LEVELS

# Yandex Pro Moscow courier rating programme, excluding Ultima, on planned and free slots.
PROGRAM_START = date(2026, 11, 13)
PROGRAM_END = date(2027, 1, 14)
PROGRAMS = ("moscow_rating", "moscow_other", "outside_moscow")
FORMATS = ("combined", "demand")
_PERCENT = re.compile(r"(?<![\d.,])(-?\d{1,3}(?:[.,]\d{1,2})?)\s*(?:%|процент)")
_DEMAND = re.compile(r"(?:доплат\w*|надбав\w*|бонус\w*)\s+за\s+(?:(?:повышенн\w*|высок\w*)\s+)?спрос|повышенн\w*\s+спрос|^\s*спрос\s*[:+]")
_COMBINED = re.compile(r"(?:доплат\w*|надбав\w*)\s+за\s+уровень\s+и\s+(?:повышенн\w*\s+)?спрос")
_BASE = re.compile(r"базов\w*\s+(?:доплат\w*|надбав\w*)|(?:доплат\w*|надбав\w*)\s+за\s+уровень")
_OTHER = re.compile(r"базов|уровн|бронз|серебр|золот|платин|проч|друг|персональн")
_AMBIGUOUS = re.compile(r"доплат|надбав|бонус")
OCR_KINDS = ("total", "demand", "ambiguous", "base")
PICKUP_SOURCE = "manual_pickup"
OCR_PICKUP_SOURCE = "ocr_pickup_confirmed"
_PICKUP_LINE = re.compile(r"^(?:откуда|забрать|точка [аa])(?:\s*[:—–-]\s*(.*)|\s*)$", re.I)
_DISTRICT_LINE = re.compile(r"^(?:(?:район|р-н)\s*:?\s*)?(.+)$", re.I)


def suggest_pickup_district(results):
    """Only use exact catalog labels adjacent to an explicit pickup label."""
    known = {name.casefold().replace("ё", "е"): name for name in config.MOSCOW_DISTRICTS}
    matches = set()
    for result in results:
        lines = result.get("text", "").splitlines()
        for index, line in enumerate(lines):
            pickup = _PICKUP_LINE.fullmatch(line.strip())
            if not pickup:
                continue
            if result.get("confidence", 0) < 0.80:
                return None
            value = pickup.group(1) or (lines[index + 1].strip() if index + 1 < len(lines) else "")
            district = _DISTRICT_LINE.fullmatch(value.strip())
            name = known.get(district.group(1).casefold().replace("ё", "е")) if district else None
            if name is None:
                return None
            matches.add(name)
    return next(iter(matches)) if len(matches) == 1 else None
STATUSES = ("valid", "unknown_source", "conflicting_ocr", "unknown_format", "unknown_bonus",
            "unknown_date", "unknown_base", "unknown_program", "below_base")


def _number(value):
    return value if type(value) in (int, float) and -1000 <= value <= 1000 else None


def safe_observation(value):
    """Normalize data at storage, history, export and forecast boundaries."""
    if not isinstance(value, dict) or value.get("rules_version") != 2:
        return None
    safe = {"rules_version": 2}
    for field, allowed in (
        ("source", ("yandex_pro",)), ("ocr_source", ("yandex_pro",)),
        ("program", PROGRAMS), ("format", FORMATS), ("order_level", tuple(BASE_LEVELS)),
        ("status", STATUSES), ("base_source", ("manual", "ocr", "program")),
        ("district_source", (PICKUP_SOURCE, OCR_PICKUP_SOURCE)),
    ):
        item = value.get(field)
        safe[field] = item if item in allowed else None
    district = value.get("district")
    if (safe["district_source"] is None or not isinstance(district, str)
            or district not in config.MOSCOW_DISTRICTS):
        district = None
        safe["district_source"] = None
    safe["district"] = district
    for field in ("ocr_ultima", "ocr_conflict"):
        safe[field] = value.get(field) is True
    for field in ("base_override", "base_percent", "demand_pp"):
        safe[field] = _number(value.get(field))
    for kind in OCR_KINDS:
        safe[f"ocr_{kind}_percent"] = _number(value.get(f"ocr_{kind}_percent"))
        candidates = value.get(f"ocr_{kind}_candidates")
        safe[f"ocr_{kind}_candidates"] = ([n for item in candidates if (n := _number(item)) is not None]
                                          if isinstance(candidates, list) else [])
    try:
        safe["order_date"] = date.fromisoformat(value.get("order_date")).isoformat()
    except (TypeError, ValueError):
        safe["order_date"] = None
    return safe



def snapshot(ocr_texts, parsed):
    """Capture numeric OCR evidence while keeping unlabelled percentages unclassified."""
    percents = {kind: set() for kind in OCR_KINDS}
    for text in ocr_texts:
        for line in text.lower().splitlines():
            matches = _PERCENT.findall(line)
            if _COMBINED.search(line):
                kind = "total"
            elif _DEMAND.search(line):
                kind = "demand"
            elif _BASE.search(line):
                kind = "base"
            elif not _OTHER.search(line) and ("+" in line or _AMBIGUOUS.search(line)):
                kind = "ambiguous"
            else:
                continue
            percents[kind].update(float(number.replace(",", ".")) for number in matches)
    value = {
        "rules_version": 2,
        "source": parsed.get("aggregator"),
        "ocr_source": parsed.get("aggregator"),
        "ocr_ultima": any(re.search(r"\b(?:ultima|ультима)\b", text, re.I) for text in ocr_texts),
        "ocr_conflict": any(len(percents[kind]) > 1 for kind in ("total", "demand", "base")),
        "base_override": None, "district": None, "program": None, "order_level": None, "format": None,
    }
    for kind, numbers in percents.items():
        value[f"ocr_{kind}_percent"] = next(iter(numbers)) if len(numbers) == 1 else None
        value[f"ocr_{kind}_candidates"] = sorted(numbers) if len(numbers) > 1 else []
    return recalculate(value, parsed)


def recalculate(value, details):
    # Previously confirmed observations remain as recorded.
    if value.get("rules_version") != 2:
        return value
    context = details.get("demand_context", {})
    safe = safe_observation(value)
    safe_district = safe["district"]
    value = {**safe, **context}
    if "district" in context and context["district"] != safe_district:
        value["district_source"] = PICKUP_SOURCE if context["district"] else None
    stamp = details.get("completed_at") or details.get("started_at") or details.get("entered_work_date")
    day = date.fromisoformat(stamp[:10]) if stamp else None
    total, demand = value["ocr_total_percent"], value["ocr_demand_percent"]
    ambiguous = value["ocr_ambiguous_percent"]
    if total is None and demand is None and ambiguous is not None:
        if value["format"] == "combined":
            total = ambiguous
        elif value["format"] == "demand":
            demand = ambiguous

    base = value["base_override"]
    base_source = "manual" if base is not None else None
    in_program = (value["program"] == "moscow_rating" and not value["ocr_ultima"]
                  and day is not None and PROGRAM_START <= day <= PROGRAM_END)
    if base is None and total is not None:
        if value["ocr_base_percent"] is not None and 0 <= value["ocr_base_percent"] <= 100:
            base, base_source = value["ocr_base_percent"], "ocr"
        elif in_program and value["order_level"] in BASE_LEVELS:
            base, base_source = BASE_LEVELS[value["order_level"]][0], "program"
    value.update(order_date=day.isoformat() if day else None, base_percent=base,
                 base_source=base_source, demand_pp=None)
    if value["source"] != "yandex_pro":
        status = "unknown_source"
    elif any(n is not None and not 0 <= n <= 300 for n in (total, demand)):
        status = "conflicting_ocr"
    elif value["ocr_demand_candidates"]:
        status = "conflicting_ocr"
    elif demand is not None:
        status = "valid"
        value["demand_pp"] = demand
    elif value["ocr_conflict"] or (total is None and value["ocr_ambiguous_candidates"]):
        status = "conflicting_ocr"
    elif total is None:
        status = "unknown_format" if ambiguous is not None else "unknown_bonus"
    elif day is None:
        status = "unknown_date"
    elif base is None:
        status = "unknown_base" if in_program else "unknown_program"
    elif total < base:
        status = "below_base"
    else:
        status = "valid"
        value["demand_pp"] = round(total - base, 2)
    value["status"] = status
    return safe_observation(value)
