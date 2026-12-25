"""Personal courier demand observations. Payouts are recorded separately."""

from datetime import date
import re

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


def snapshot(ocr_texts, parsed):
    """Capture numeric OCR evidence while keeping unlabelled percentages unclassified."""
    percents = {kind: set() for kind in ("total", "demand", "ambiguous", "base")}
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
    value = {**value, **details.get("demand_context", {})}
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
    return value
