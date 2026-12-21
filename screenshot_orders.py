"""OCR and structured parsing for screenshot-based MOVENTA orders."""

from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:
    import pytesseract
except ImportError:
    pytesseract = None


MONEY_PATTERN = re.compile(
    r"(?<![\d])(-?\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:₽|руб(?:\.|лей?)?)",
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
    r"(\d{1,2}[.\/-]\d{1,2}[.\/-]\d{2,4})"
    r"(?:[\s,]*(?:в)?\s*)?"
    r"(\d{1,2}:\d{2}(?::\d{2})?)"
)


def sha256_image(image_bytes: bytes) -> str:
    return hashlib.sha256(image_bytes).hexdigest()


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
        prepared = prepare_image(image_bytes)
        image = Image.open(io.BytesIO(prepared))
        text = pytesseract.image_to_string(
            image,
            lang="rus+eng",
            config="--oem 1 --psm 6",
        )
        data = pytesseract.image_to_data(
            image,
            lang="rus+eng",
            config="--oem 1 --psm 6",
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
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _labeled_money(text: str, patterns: tuple[str, ...]) -> tuple[int | None, float]:
    lowered = text.lower()
    for label_pattern in patterns:
        for line in lowered.splitlines():
            if re.search(label_pattern, line, re.IGNORECASE):
                match = MONEY_PATTERN.search(line)
                if match:
                    amount = _to_kopeks(match.group(1))
                    if amount is not None:
                        confidence = 0.95 if len(patterns) == 1 else 0.88
                        return amount, confidence
    return None, 0.0


def _extract_address(text: str, labels: tuple[str, ...]) -> tuple[str | None, float]:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        lowered = line.lower()
        if any(re.search(label, lowered) for label in labels):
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


def _parse_datetime(text: str) -> tuple[str | None, float]:
    match = DATE_TIME_PATTERN.search(text)
    if not match:
        return None, 0.0
    date_value, time_value = match.groups()
    date_value = date_value.replace("/", ".").replace("-", ".")
    parts = date_value.split(".")
    if len(parts) == 3:
        day, month, year = parts
        if len(year) == 2:
            year = f"20{year}"
        try:
            parsed = datetime(
                int(year),
                int(month),
                int(day),
                *([int(part) for part in time_value.split(":")]),
            )
            return parsed.strftime("%Y-%m-%d %H:%M:%S"), 0.92
        except (ValueError, TypeError):
            return None, 0.0
    return None, 0.0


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
    unidentified_bonus_amount: int | None = None
    other_bonus_amount: int | None = None

    bonus_lines = [
        line for line in text.splitlines()
        if re.search(r"доплат|надбав|бонус|повышен", line, re.IGNORECASE)
    ]
    for line in bonus_lines:
        percent_match = PERCENT_PATTERN.search(line)
        percent = _decimal_value(percent_match.group(1)) if percent_match else None
        money_match = MONEY_PATTERN.search(line)
        amount = _to_kopeks(money_match.group(1)) if money_match else None
        lower_line = line.lower()
        if re.search(r"повышенн(?:ый|ая|ое)\s*спрос|спрос", lower_line):
            high_demand_bonus_percent = percent
            high_demand_bonus_amount = amount
        elif re.search(r"базов|уровень|уровня", lower_line):
            base_level_bonus_percent = percent
            base_level_bonus_amount = amount
        elif percent is not None or amount is not None:
            unidentified_bonus_amount = (
                (unidentified_bonus_amount or 0) + amount
                if amount is not None
                else unidentified_bonus_amount
            )

    distance_match = DISTANCE_PATTERN.search(text)
    distance_km = _decimal_value(distance_match.group(2)) if distance_match else None
    weight_match = WEIGHT_PATTERN.search(text)
    weight_kg = _decimal_value(weight_match.group(2)) if weight_match else None

    origin_address, origin_confidence = _extract_address(
        text,
        (r"адрес\s*отправления", r"откуда", r"отправление"),
    )
    destination_address, destination_confidence = _extract_address(
        text,
        (r"адрес\s*назначения", r"куда", r"назначение"),
    )

    order_number_match = ORDER_NUMBER_PATTERN.search(text)
    order_number = order_number_match.group(1) if order_number_match else None

    status = None
    status_confidence = 0.0
    if re.search(r"\b(?:завершён|выполнен|доставлен)\b", lowered):
        status = "completed"
        status_confidence = 0.95
    elif re.search(r"\b(?:отменён|отменен)\b", lowered):
        status = "cancelled"
        status_confidence = 0.95

    labeled_times = re.findall(
        r"(?i)(начал[о|а]?|время\s*начала|завершен[о|а]|время\s*завершения)"
        r".{0,20}?(\d{1,2}[.\/-]\d{1,2}[.\/-]\d{2,4})"
        r"(?:[\s,]*(?:в)?\s*)(\d{1,2}:\d{2}(?::\d{2})?)",
        text,
    )
    started_at = None
    completed_at = None
    for label, date_value, time_value in labeled_times:
        date_value = date_value.replace("/", ".").replace("-", ".")
        parts = date_value.split(".")
        if len(parts) != 3:
            continue
        day, month, year = parts
        if len(year) == 2:
            year = f"20{year}"
        try:
            parsed = datetime(
                int(year),
                int(month),
                int(day),
                *[int(part) for part in time_value.split(":")],
            ).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        if re.search(r"начал", label, re.IGNORECASE):
            started_at = parsed
        else:
            completed_at = parsed

    if started_at is None or completed_at is None:
        generic_match = DATE_TIME_PATTERN.findall(text)
        parsed_values = []
        for date_value, time_value in generic_match:
            date_value = date_value.replace("/", ".").replace("-", ".")
            parts = date_value.split(".")
            if len(parts) != 3:
                continue
            day, month, year = parts
            if len(year) == 2:
                year = f"20{year}"
            try:
                parsed_values.append(
                    datetime(
                        int(year),
                        int(month),
                        int(day),
                        *[int(part) for part in time_value.split(":")],
                    )
                )
            except (ValueError, TypeError):
                pass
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
        "other_bonus_amount_kopeks": other_bonus_amount,
        "unidentified_bonus_amount_kopeks": unidentified_bonus_amount,
        "total_bonus_amount_kopeks": total_bonus_amount,
        "confidence": round(key_confidence, 3),
        "field_confidence": confidences,
        "ocr_text": text,
    }
