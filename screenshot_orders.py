"""OCR and structured parsing for screenshot-based MOVENTA orders."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:
    import pytesseract
except ImportError:
    pytesseract = None


MONEY_PATTERN = re.compile(
    r"(?<![\d])(-?\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:₽|[PpРр](?:уб(?:\.|лей?)?)?\.?|руб(?:\.|лей?)?)",
    re.IGNORECASE,
)
PERCENT_PATTERN = re.compile(r"(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:%|процент)")
DISTANCE_PATTERN = re.compile(
    r"(?i)(расстояние|дистанция)\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*(?:км|km)"
)
WEIGHT_PATTERN = re.compile(
    r"(?i)(вес|масса)\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*(?:кг|kg)"
)
ORDER_NUMBER_PATTERN = re.compile(
    r"(?i)(?:номер\s*заказа|заказ\s*(?:№|#)|№\s*заказа)\s*[:\-]?\s*([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9\-_/]{2,})"
)
DATE_TIME_PATTERN = re.compile(
    r"((?:\d{4}[.\/-]\d{1,2}[.\/-]\d{1,2})|"
    r"(?:\d{1,2}[.\/-]\d{1,2}[.\/-]\d{2,4}))"
    r"(?:[\s,]*(?:в)?\s*)?"
    r"(\d{1,2}:\d{2}(?::\d{2})?)"
)
BASE_LEVELS = {
    "bronze": (10.0, "Бронза"),
    "silver": (15.0, "Серебро"),
    "gold": (20.0, "Золото"),
    "platinum": (25.0, "Платинум"),
}
BASE_LEVELS_BY_NAME = {
    "бронза": (10.0, "Бронза"),
    "серебро": (15.0, "Серебро"),
    "золото": (20.0, "Золото"),
    "платинум": (25.0, "Платинум"),
}


def sha256_image(image_bytes: bytes) -> str:
    return hashlib.sha256(image_bytes).hexdigest()


def sha256_images(images: list[bytes]) -> str:
    hashes = sorted(sha256_image(image) for image in images)
    if len(hashes) == 1:
        return hashes[0]
    return hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest()


def prepare_image(image_bytes: bytes) -> bytes:
    """Prepare a Telegram screenshot for OCR without weakening small text."""
    with Image.open(io.BytesIO(image_bytes)) as image:
        image.load()
        if image.width * image.height > 12_000_000:
            scale = (12_000_000 / (image.width * image.height)) ** 0.5
            image = image.resize(
                (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                Image.Resampling.LANCZOS,
            )
        elif max(image.width, image.height) < 1800:
            scale = 3
            image = image.resize(
                (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                Image.Resampling.LANCZOS,
            )
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image = ImageOps.grayscale(image)
        image = ImageEnhance.Contrast(image).enhance(1.35)
        image = ImageEnhance.Sharpness(image).enhance(1.15)
        image = image.filter(ImageFilter.MedianFilter(size=3))
        result = io.BytesIO()
        image.save(result, format="PNG", optimize=True)
        return result.getvalue()


def run_ocr(image_bytes: bytes) -> dict[str, Any]:
    if pytesseract is None:
        return {"available": False, "text": "", "error": "OCR dependency is unavailable"}

    try:
        if sys.platform.startswith("win"):
            windows_tesseract = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
            if os.path.exists(windows_tesseract):
                pytesseract.pytesseract.tesseract_cmd = windows_tesseract
        project_tessdata = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "tessdata",
        )
        tessdata_option = (
            f"--tessdata-dir {project_tessdata}"
            if os.path.isdir(project_tessdata)
            else ""
        )
        prepared = prepare_image(image_bytes)
        image = Image.open(io.BytesIO(prepared))
        text = pytesseract.image_to_string(
            image,
            lang="rus+eng",
            config=f"{tessdata_option} --oem 1 --psm 11",
        )
        data = pytesseract.image_to_data(
            image,
            lang="rus+eng",
            config=f"{tessdata_option} --oem 1 --psm 11",
            output_type=pytesseract.Output.DICT,
        )
        confidences = [
            float(value)
            for value in data.get("conf", [])
            if str(value).strip() not in ("", "-1")
            and float(value) >= 0
        ]
        average_confidence = (
            sum(confidences) / len(confidences) if confidences else 0.0
        ) / 100
        return {
            "available": True,
            "text": text,
            "confidence": round(max(0.0, min(1.0, average_confidence)), 3),
            "error": "",
        }
    except Exception as exc:
        return {"available": False, "text": "", "error": str(exc)}


def _to_kopeks(value: str) -> int | None:
    normalized = re.sub(r"\s", "", value).replace(",", ".")
    try:
        amount = Decimal(normalized)
    except InvalidOperation:
        return None
    if amount < 0:
        return None
    return int((amount * 100).to_integral_value())


def _decimal_value(value: str) -> float | None:
    try:
        result = float(Decimal(value.replace(",", ".").replace(" ", "")))
    except (InvalidOperation, ValueError):
        return None
    return result if result >= 0 else None


def _normalize_space(text: str) -> str:
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _labeled_money(text: str, patterns: tuple[str, ...]) -> tuple[int | None, float]:
    lowered = text.lower()
    lines = lowered.splitlines()
    for label_pattern in patterns:
        for index, line in enumerate(lines):
            if re.search(label_pattern, line, re.IGNORECASE):
                match = MONEY_PATTERN.search(line)
                if match:
                    amount = _to_kopeks(match.group(1))
                    if amount is not None:
                        confidence = 0.95 if len(patterns) == 1 else 0.88
                        return amount, confidence
                if index + 1 < len(lines):
                    match = MONEY_PATTERN.search(lines[index + 1])
                    if match:
                        amount = _to_kopeks(match.group(1))
                        if amount is not None:
                            return amount, 0.88
                    decimal_match = re.search(
                        r"(?<![\d])(-?\d[\d\s]*(?:[.,]\d{1,2})?)",
                        lines[index + 1],
                    )
                    if decimal_match:
                        raw_amount = decimal_match.group(1).replace(" ", "")
                        if (
                            re.fullmatch(r"\d{5}", raw_amount)
                            and "." not in raw_amount
                            and "," not in raw_amount
                        ):
                            amount = round(int(raw_amount) / 10)
                        else:
                            amount = _to_kopeks(raw_amount)
                        if amount is not None:
                            return amount, 0.76
    return None, 0.0


def _extract_address(text: str, labels: tuple[str, ...]) -> tuple[str | None, float]:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        lowered = line.lower()
        if any(re.search(label, lowered, re.IGNORECASE) for label in labels):
            candidate = re.sub(
                r"(?i)^(?:адрес\s+(?:отправления|назначения)|откуда|куда|отправление|назначение)\s*[:\-]?\s*",
                "",
                line,
                count=1,
            ).strip()
            if len(candidate) >= 4:
                return candidate, 0.86
            if index + 1 < len(lines):
                candidate = lines[index + 1].strip()
                if len(candidate) >= 4:
                    return candidate, 0.78
    return None, 0.0


def _labeled_decimal(text: str, label_pattern: str) -> float | None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if re.search(label_pattern, line, re.IGNORECASE):
            match = re.search(
                r"(\d+(?:[.,]\d+)?|[.,]\d+)",
                line,
            )
            if not match and index + 1 < len(lines):
                match = re.search(
                    r"(\d+(?:[.,]\d+)?|[.,]\d+)",
                    lines[index + 1],
                )
            if match:
                raw = match.group(1)
                if raw.startswith(",") or raw.startswith("."):
                    raw = "0" + raw
                return _decimal_value(raw)
    return None


def _parse_date_and_time(date_value: str, time_value: str) -> datetime | None:
    date_value = date_value.replace("/", ".").replace("-", ".")
    parts = date_value.split(".")
    if len(parts) != 3:
        return None
    try:
        first, second, third = (int(part) for part in parts)
        time_parts = [int(part) for part in time_value.split(":")]
        if first >= 1000:
            year, month, day = first, second, third
        else:
            day, month, year = first, second, third
            if year < 100:
                year += 2000
        while len(time_parts) < 3:
            time_parts.append(0)
        return datetime(year, month, day, *time_parts[:3])
    except (ValueError, TypeError):
        return None


def _parse_datetime(text: str) -> tuple[str | None, float]:
    match = DATE_TIME_PATTERN.search(text)
    if not match:
        return None, 0.0
    date_value, time_value = match.groups()
    parsed = _parse_date_and_time(date_value, time_value)
    if parsed is None:
        return None, 0.0
    return parsed.strftime("%Y-%m-%d %H:%M:%S"), 0.92


def parse_order_text(text: str) -> dict[str, Any]:
    """Parse OCR text into a conservative, auditable order structure."""
    text = _normalize_space(text)
    lowered = text.lower()

    gross_payment, gross_confidence = _labeled_money(
        text,
        (
            r"оплата\s*(?:за\s*)?(?:заказ)?",
            r"итого\s*(?:исполнителю|к\s*оплате)",
        ),
    )
    base_cost, base_cost_confidence = _labeled_money(
        text,
        (r"(?:стоимость|базовая\s*(?:стоимость)?|цена)\s*(?:заказа)?",),
    )
    paid_delivery, paid_delivery_confidence = _labeled_money(
        text,
        (r"платная\s*доставка",),
    )

    base_level_bonus_percent: float | None = None
    base_level_bonus_amount: int | None = None
    high_demand_bonus_percent: float | None = None
    high_demand_bonus_amount: int | None = None
    unidentified_bonus_percent: float | None = None
    unidentified_bonus_amount: int | None = None
    other_bonus_amount: int | None = None
    user_level_at_order: str | None = None

    bonus_lines = [
        line for line in text.splitlines()
        if re.search(r"доплат|надбав|бонус|повышен", line, re.IGNORECASE)
    ]
    for line in bonus_lines:
        percent_match = PERCENT_PATTERN.search(line)
        percent = _decimal_value(percent_match.group(1)) if percent_match else None
        level_match = next(
            (
                level for key, level in BASE_LEVELS_BY_NAME.items()
                if re.search(rf"\b{key}\b", line, re.IGNORECASE)
            ),
            None,
        )
        if percent is None and level_match:
            percent = level_match[0]
        money_match = MONEY_PATTERN.search(line)
        amount = _to_kopeks(money_match.group(1)) if money_match else None
        if amount is None:
            line_index = text.splitlines().index(line)
            if line_index + 1 < len(text.splitlines()):
                next_match = MONEY_PATTERN.search(text.splitlines()[line_index + 1])
                amount = _to_kopeks(next_match.group(1)) if next_match else None
        lower_line = line.lower()
        if re.search(r"повышенн(?:ый|ая|ое)\s*спрос|спрос", lower_line):
            high_demand_bonus_percent = percent
            high_demand_bonus_amount = amount
        elif (
            re.search(r"базов|уровень|уровня", lower_line)
            or level_match is not None
        ):
            base_level_bonus_percent = percent
            base_level_bonus_amount = amount
            user_level_at_order = level_match[1] if level_match else None
        elif percent is not None or amount is not None:
            if percent is not None:
                unidentified_bonus_percent = (
                    (unidentified_bonus_percent or 0) + percent
                )
            unidentified_bonus_amount = (
                (unidentified_bonus_amount or 0) + amount
                if amount is not None
                else unidentified_bonus_amount
            )

    distance_match = DISTANCE_PATTERN.search(text)
    distance_km = _decimal_value(distance_match.group(2)) if distance_match else None
    if distance_km is None:
        distance_km = _labeled_decimal(text, r"(?:расстояние|дистанция)")

    weight_match = WEIGHT_PATTERN.search(text)
    weight_kg = _decimal_value(weight_match.group(2)) if weight_match else None
    if weight_kg is None:
        weight_kg = _labeled_decimal(text, r"(?:вес|масса)")

    origin_address, origin_confidence = _extract_address(
        text,
        (r"^адрес\s*отправления", r"^откуда(?:\s*[:\-]?)?$", r"^отправление"),
    )
    destination_address, destination_confidence = _extract_address(
        text,
        (r"^адрес\s*назначения", r"^куда(?:\s*[:\-]?)?$", r"^назначение"),
    )

    order_number_match = ORDER_NUMBER_PATTERN.search(text)
    order_number = order_number_match.group(1) if order_number_match else None

    status = None
    status_confidence = 0.0
    if re.search(
        r"\b(?:завершён|завершен|выполнен|доставлен)\b",
        lowered,
    ):
        status = "completed"
        status_confidence = 0.95
    elif re.search(r"\b(?:отменён|отменен)\b", lowered):
        status = "cancelled"
        status_confidence = 0.95

    labeled_times = re.findall(
        r"(?i)((?:время\s*)?начало|начал[оа]|"
        r"(?:время\s*)?завершение|завершён|завершен)"
        r".{0,24}?((?:\d{4}[.\/-]\d{1,2}[.\/-]\d{1,2})|"
        r"(?:\d{1,2}[.\/-]\d{1,2}[.\/-]\d{2,4}))"
        r"(?:[\s,]*(?:в)?\s*)(\d{1,2}:\d{2}(?::\d{2})?)",
        text,
    )
    started_at = None
    completed_at = None
    for label, date_value, time_value in labeled_times:
        parsed_datetime = _parse_date_and_time(date_value, time_value)
        if parsed_datetime is None:
            continue
        parsed = parsed_datetime.strftime("%Y-%m-%d %H:%M:%S")
        if re.search(r"начал", label, re.IGNORECASE):
            started_at = parsed
        else:
            completed_at = parsed

    if started_at is None or completed_at is None:
        generic_match = DATE_TIME_PATTERN.findall(text)
        parsed_values = []
        for date_value, time_value in generic_match:
            parsed_datetime = _parse_date_and_time(date_value, time_value)
            if parsed_datetime is not None:
                parsed_values.append(parsed_datetime)
        if started_at is None and parsed_values:
            started_at = min(parsed_values).strftime("%Y-%m-%d %H:%M:%S")
        if completed_at is None and len(parsed_values) > 1:
            completed_at = max(parsed_values).strftime("%Y-%m-%d %H:%M:%S")

    total_bonus_amount = sum(
        amount
        for amount in (
            base_level_bonus_amount,
            high_demand_bonus_amount,
            other_bonus_amount,
            unidentified_bonus_amount,
        )
        if amount is not None
    )

    confidences = {
        "gross_payment": round(gross_confidence, 3),
        "base_cost": round(base_cost_confidence, 3),
        "paid_delivery": round(paid_delivery_confidence, 3),
        "base_level_bonus_percent": 0.88 if base_level_bonus_percent is not None else 0.0,
        "base_level_bonus_amount_kopeks": 0.88 if base_level_bonus_amount is not None else 0.0,
        "high_demand_bonus_percent": 0.88 if high_demand_bonus_percent is not None else 0.0,
        "high_demand_bonus_amount_kopeks": 0.88 if high_demand_bonus_amount is not None else 0.0,
        "unidentified_bonus_percent": 0.76 if unidentified_bonus_percent is not None else 0.0,
        "unidentified_bonus_amount_kopeks": 0.76 if unidentified_bonus_amount is not None else 0.0,
        "distance": 0.95 if distance_km is not None else 0.0,
        "weight": 0.95 if weight_kg is not None else 0.0,
        "origin_address": round(origin_confidence, 3),
        "destination_address": round(destination_confidence, 3),
        "order_number": 0.92 if order_number else 0.0,
        "status": round(status_confidence, 3),
        "started_at": 0.92 if started_at else 0.0,
        "completed_at": 0.92 if completed_at else 0.0,
    }
    key_confidence = gross_confidence
    if gross_payment is not None:
        key_confidence = max(gross_confidence, 0.75)

    return {
        "external_order_number": order_number,
        "aggregator": "yandex_pro" if re.search(r"\bяндекс\s*про\b", lowered) else None,
        "status": status,
        "origin_address": origin_address,
        "destination_address": destination_address,
        "distance_km": distance_km,
        "weight_kg": weight_kg,
        "started_at": started_at,
        "completed_at": completed_at,
        "gross_payment_amount_kopeks": gross_payment,
        "base_cost_kopeks": base_cost,
        "paid_delivery_kopeks": paid_delivery,
        "base_level_bonus_percent": base_level_bonus_percent,
        "base_level_bonus_amount_kopeks": base_level_bonus_amount,
        "high_demand_bonus_percent": high_demand_bonus_percent,
        "high_demand_bonus_amount_kopeks": high_demand_bonus_amount,
        "unidentified_bonus_percent": unidentified_bonus_percent,
        "other_bonus_amount_kopeks": other_bonus_amount,
        "unidentified_bonus_amount_kopeks": unidentified_bonus_amount,
        "total_bonus_amount_kopeks": total_bonus_amount,
        "user_level_at_order": user_level_at_order,
        "confidence": round(key_confidence, 3),
        "field_confidence": confidences,
        "ocr_text": text,
    }


def classify_bonus_for_profile(
    parsed: dict[str, Any],
    base_bonus_level: str | None,
) -> dict[str, Any]:
    """Split a generic bonus into its profile baseline and demand increment."""
    result = dict(parsed)
    level = BASE_LEVELS.get(base_bonus_level or "")
    if level is None:
        return result

    base_percent, level_title = level
    result["user_level_at_order"] = level_title
    displayed_percent = result.get("unidentified_bonus_percent")
    if (
        displayed_percent is None
        or result.get("base_level_bonus_percent") is not None
        or result.get("high_demand_bonus_percent") is not None
    ):
        return result

    if displayed_percent < base_percent:
        return result

    total_amount = result.get("unidentified_bonus_amount_kopeks")
    base_amount = None
    demand_amount = None
    if total_amount is not None:
        base_amount = int(
            (
                Decimal(total_amount)
                * Decimal(str(base_percent))
                / Decimal(str(displayed_percent))
            ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        base_amount = min(max(base_amount, 0), total_amount)
        demand_amount = total_amount - base_amount

    demand_percent = round(displayed_percent - base_percent, 2)
    result.update({
        "base_level_bonus_percent": base_percent,
        "base_level_bonus_amount_kopeks": base_amount,
        "high_demand_bonus_percent": demand_percent,
        "high_demand_bonus_amount_kopeks": demand_amount,
        "unidentified_bonus_percent": None,
        "unidentified_bonus_amount_kopeks": None,
    })
    confidences = dict(result.get("field_confidence", {}))
    confidences.update({
        "base_level_bonus_percent": 0.5,
        "base_level_bonus_amount_kopeks": 0.5 if base_amount is not None else 0.0,
        "high_demand_bonus_percent": 0.5,
        "high_demand_bonus_amount_kopeks": 0.5 if demand_amount is not None else 0.0,
        "unidentified_bonus_percent": 0.0,
        "unidentified_bonus_amount_kopeks": 0.0,
    })
    result["field_confidence"] = confidences
    result["total_bonus_amount_kopeks"] = sum(
        amount
        for amount in (
            base_amount,
            demand_amount,
            result.get("other_bonus_amount_kopeks"),
        )
        if amount is not None
    )
    return result


def merge_order_parses(parsed_orders: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine non-overlapping order details from screenshots without summing overlaps."""
    if not parsed_orders:
        return parse_order_text("")

    fields = (
        "external_order_number",
        "status",
        "origin_address",
        "destination_address",
        "aggregator",
        "distance_km",
        "weight_kg",
        "started_at",
        "completed_at",
        "gross_payment_amount_kopeks",
        "base_cost_kopeks",
        "paid_delivery_kopeks",
        "base_level_bonus_percent",
        "base_level_bonus_amount_kopeks",
        "high_demand_bonus_percent",
        "high_demand_bonus_amount_kopeks",
        "unidentified_bonus_percent",
        "other_bonus_amount_kopeks",
        "unidentified_bonus_amount_kopeks",
        "user_level_at_order",
    )
    confidence_fields = {
        "gross_payment_amount_kopeks": "gross_payment",
        "base_cost_kopeks": "base_cost",
        "paid_delivery_kopeks": "paid_delivery",
        "distance_km": "distance",
        "weight_kg": "weight",
    }
    merged = dict(parsed_orders[0])
    merged_confidence = dict(merged.get("field_confidence", {}))
    conflicts = []

    for field in fields:
        candidates = [
            (
                float(item.get("field_confidence", {}).get(
                    confidence_fields.get(field, field), 0
                )),
                item[field],
            )
            for item in parsed_orders
            if item.get(field) is not None
        ]
        if not candidates:
            merged[field] = None
            continue
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        merged_confidence[field] = candidates[0][0]
        confidence_key = confidence_fields.get(field, field)
        merged_confidence[confidence_key] = candidates[0][0]
        merged[field] = candidates[0][1]
        if len({str(value) for _, value in candidates}) > 1:
            conflicts.append(field)

    merged["field_confidence"] = merged_confidence
    for field in fields:
        confidence_key = confidence_fields.get(field, field)
        if confidence_key in merged_confidence:
            merged_confidence[field] = merged_confidence[confidence_key]
    merged["field_conflicts"] = conflicts
    merged["total_bonus_amount_kopeks"] = sum(
        amount
        for amount in (
            merged.get("base_level_bonus_amount_kopeks"),
            merged.get("high_demand_bonus_amount_kopeks"),
            merged.get("other_bonus_amount_kopeks"),
            merged.get("unidentified_bonus_amount_kopeks"),
        )
        if amount is not None
    )
    merged["ocr_text"] = "\n\n".join(
        item.get("ocr_text", "") for item in parsed_orders if item.get("ocr_text")
    )
    merged["confidence"] = float(merged_confidence.get("gross_payment", 0))
    if conflicts:
        merged["confidence"] = min(merged["confidence"], 0.7)
    return merged
