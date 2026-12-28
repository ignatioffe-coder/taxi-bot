"""Financial-only OCR of anonymized test screenshots in a private Telegram chat.

This is NOT a substitute for an OCR legal consent: no screenshots containing
third-party data are authorized here. No photos, identifiers, full OCR text or
destination addresses are written to disk or database. Only confirmed numeric
manual-order fields are eligible for recording.
"""
from __future__ import annotations

import io
import os
import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageOps

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 12_000_000
TTL = 600
LIMIT = 128

@dataclass(frozen=True)
class Upload:
    owner: int
    files: tuple[str, ...]
    expires: float

@dataclass(frozen=True)
class Preview:
    owner: int
    work_type: str
    gross: int
    distance: float | None
    work_date: str
    expires: float

class Sessions:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.uploads: dict[str, Upload] = {}
        self.previews: dict[str, Preview] = {}

    def _prune(self):
        for entries in (self.uploads, self.previews):
            for token, value in list(entries.items()):
                if value.expires <= self.clock():
                    entries.pop(token, None)

    def offer(self, owner, files):
        self._prune()
        if not 1 <= len(files) <= 2 or len(self.uploads) >= LIMIT:
            return None
        for token, item in list(self.uploads.items()):
            if item.owner == owner:
                self.uploads.pop(token, None)
        token = secrets.token_urlsafe(16)
        self.uploads[token] = Upload(owner, tuple(files), self.clock()+TTL)
        return token

    def take_upload(self, token, owner):
        self._prune()
        item = self.uploads.get(token)
        return self.uploads.pop(token) if item and item.owner == owner else None

    def offer_preview(self, owner, work_type, gross, distance, work_date):
        self._prune()
        if len(self.previews) >= LIMIT:
            return None
        token = secrets.token_urlsafe(16)
        self.previews[token] = Preview(owner, work_type, gross, distance, work_date, self.clock()+TTL)
        return token

    def take_preview(self, token, owner):
        self._prune()
        item = self.previews.get(token)
        return self.previews.pop(token) if item and item.owner == owner else None

# Only financial labels, not paid delivery, base fare, or surcharge.
GROSS = re.compile(r"^(?:оплата(?: за заказ)?|итого (?:исполнителю|к оплате)|order pay)\s*[:—–-]?\s*(.*)$", re.I)
DISTANCE = re.compile(r"^(?:расстояние|дистанция|distance)\s*[:—–-]?\s*(.*)$", re.I)
MONEY = re.compile(r"^(\d{1,6}(?: \d{3})*(?:[,.]\d{1,2})?)\s*(?:₽|[рp]\.?|руб(?:\.|лей)?|RUB)$", re.I)
KM = re.compile(r"^(\d{1,3}(?:[,.]\d{1,3})?)\s*(?:км|km)$", re.I)
PRIVATE_LABEL = re.compile(r"^(?:откуда|куда|адрес(?: отправления| назначения| доставки)?|точка [абab]|получатель|отправитель|имя|фио|телефон|номер заказа|заказ №)\s*[:—–-]?\s*(.*)$", re.I)
REDACTED = re.compile(r"^(?:\*{2,}|[xх█]{2,}|\[?(?:скрыто|скрыт|удалено|обезличено|redacted)\]?|—|-)$", re.I)
PHONE = re.compile(r"(?<!\d)(?:\+7|8)[ -]?\(?\d{3}\)?[ -]?\d{3}[ -]?\d{2}[ -]?\d{2}(?!\d)")
ADDRESS = re.compile(r"\b(?:ул(?:ица|\.)|проспект|переулок|бульвар|шоссе|квартира|подъезд)\s+\S+",re.I)
ORDER_ID = re.compile(r"\b\d{6}-\d{4,}\b")

def normalize(text):
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]

def obvious_private_fields(lines):
    for i, line in enumerate(lines):
        if PHONE.search(line) or ADDRESS.search(line) or ORDER_ID.search(line):
            return True
        match = PRIVATE_LABEL.match(line)
        if match:
            tail = match.group(1).strip()
            # A bare field label may remain after the screenshot is redacted.
            # Be conservative if a value follows: only explicit masking accepted.
            if tail and not REDACTED.fullmatch(tail): return True
            if not tail and i+1<len(lines):
                following=lines[i+1]
                if not REDACTED.fullmatch(following) and not (PRIVATE_LABEL.match(following) or GROSS.match(following) or DISTANCE.match(following)):
                    return True
    return False

def extract_financial(pages):
    gross=set(); km=set()
    for page in pages:
        lines=normalize(page)
        if obvious_private_fields(lines):return {"status":"private_fields"}
        for i,line in enumerate(lines):
            for label,unit,values,maximum,minimum in (
                (GROSS,MONEY,gross,Decimal(100000),Decimal("0.01")),
                (DISTANCE,KM,km,Decimal(500),Decimal(0)),
            ):
                part=label.match(line)
                if not part:continue
                value=part.group(1).strip() or (lines[i+1] if i+1<len(lines) else "")
                match=unit.fullmatch(value)
                if not match:continue
                number=Decimal(match.group(1).replace(" ","").replace(",","."))
                if minimum <= number <= maximum:values.add(number)
    if len(gross)!=1 or len(km)>1:return {"status":"uncertain"}
    return {"status":"ok","gross":int(next(iter(gross))*100),"distance":float(next(iter(km))) if km else None}

def recognize_image(data, *, lang="rus+eng", tessdata_dir=None):
    """Tesseract stdin/stdout only. Never uses pytesseract temporary image files."""
    if not isinstance(data,bytes) or not 0<len(data)<=MAX_BYTES:raise ValueError("invalid image size")
    with Image.open(io.BytesIO(data)) as original:
        if original.width*original.height>MAX_PIXELS:raise ValueError("image too large")
        image=ImageOps.grayscale(original)
        if max(image.size)<1800:
            factor=min(2,1800/max(image.size))
            image=image.resize((int(image.width*factor),int(image.height*factor)))
        image.thumbnail((2700,2700))
        buffer=io.BytesIO()
        image.save(buffer,format="PNG")
    command=["tesseract","stdin","stdout","-l",lang,"--oem","1","--psm","6"]
    path=Path(tessdata_dir) if tessdata_dir else Path(__file__).parent/"tessdata"
    if path.is_dir() and all((path/f"{language}.traineddata").is_file() for language in lang.split("+")):
        command.extend(["--tessdata-dir",str(path)])
    result=subprocess.run(command,input=buffer.getvalue(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=25,check=True)
    return result.stdout.decode("utf-8",errors="replace")
