"""Private chat OCR for the closed testing phase.

Images and complete text are processed transiently in memory by local Tesseract.
Persist only explicitly confirmed financial/order fields and a validated pickup
district/bonus observation. Recipient addresses and identifiers never form output.
This mode is not evidence of legal readiness for public processing.
"""
from __future__ import annotations

import io
import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime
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
    started_at: str | None = None
    completed_at: str | None = None
    observation: dict | None = None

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

    def offer_preview(self, owner, work_type, gross, distance, work_date, *, started_at=None, completed_at=None, observation=None):
        self._prune()
        if len(self.previews) >= LIMIT:
            return None
        token = secrets.token_urlsafe(16)
        self.previews[token] = Preview(owner, work_type, gross, distance, work_date, self.clock()+TTL, started_at, completed_at, observation)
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
PICKUP = re.compile(r"^(?:откуда|адрес отправления|забрать|точка [аa])\s*(?:[:—–-]\s*)?(.*)$",re.I)
PHONE = re.compile(r"(?<!\d)(?:\+7|8)[ -]?\(?\d{3}\)?[ -]?\d{3}[ -]?\d{2}[ -]?\d{2}(?!\d)")
ADDRESS = re.compile(r"\b(?:ул(?:ица|\.)|проспект|переулок|бульвар|шоссе|квартира|подъезд)\s+\S+",re.I)
ORDER_ID = re.compile(r"\b\d{6}-\d{4,}\b")
TIMES = re.compile(r"^(начало|завершение|время начала|время завершения|завершён|завершен)\s*[:—–-]?\s*(.*)$",re.I)
STAMP = re.compile(r"^(\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}|\d{1,2}[.\-/]\d{1,2}[.\-/]\d{4})\s*(?:в\s*)?(\d{1,2}:\d{2}(?::\d{2})?)$",re.I)
PERCENT = re.compile(r"(?<![\d.,-])(\d{1,3}(?:[.,]\d{1,2})?)\s*%")
COMBINED = re.compile(r"^(?:доплата|надбавка|бонус)\s+за\s+уровень\s+и\s+(?:повышенный\s+)?спрос\b",re.I)
DEMAND = re.compile(r"^(?:(?:доплата|надбавка|бонус)\s+за\s+)?(?:повышенный\s+)?спрос\b",re.I)
BASE = re.compile(r"^(?:базовая\s+(?:доплата|надбавка)|(?:доплата|надбавка)\s+за\s+уровень)\b",re.I)
GENERAL = re.compile(r"^(?:доплата|надбавка|бонус)\s*[:+]?\s*\d|^\+\s*\d",re.I)
CANCELLED = re.compile(r"^(?:статус\s*[:—–-]?\s*)?отмен[её]н(?:а|о)?$",re.I)

def normalize(text):
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]

def _timestamp(value):
    match=STAMP.fullmatch(value)
    if not match:return None
    d,t=match.groups()
    d=d.replace(".","-").replace("/","-")
    for pattern in ("%Y-%m-%d","%d-%m-%Y"):
        try:
            day=datetime.strptime(d,pattern).date()
            clock=datetime.strptime(t,"%H:%M:%S" if t.count(":")==2 else "%H:%M").time()
            return datetime.combine(day,clock).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:continue
    return None

def financial_evidence(page, district_names=()):
    """Return only typed allowlisted evidence. Never return any original line."""
    evidence={"gross":set(),"distance":set(),"started_at":set(),"completed_at":set(),
              "district":set(),"pickup_unknown":False,"bonus":set(),"source":False,
              "ultima":False,"cancelled":False}
    known={n.casefold().replace("ё","е"):n for n in district_names}
    lines=normalize(page)
    for i,line in enumerate(lines):
        following=lines[i+1] if i+1<len(lines) else ""
        pickup=PICKUP.match(line)
        if pickup:
            value=pickup.group(1).strip() or following
            key=re.sub(r"^(?:район|р-н)\s*[:]?\s*","",value,flags=re.I).casefold().replace("ё","е")
            if key in known:evidence["district"].add(known[key])
            else:evidence["pickup_unknown"]=True
            continue
        # Ignore all recipient/contact/order-number lines, including embedded phone/address text.
        if PRIVATE_LABEL.match(line) or PHONE.search(line) or ADDRESS.search(line) or ORDER_ID.search(line):
            continue
        if CANCELLED.fullmatch(line):evidence["cancelled"]=True
        if re.fullmatch(r"яндекс\s*про(?:\s+.*)?",line,re.I):evidence["source"]=True
        if re.search(r"\b(?:ultima|ультима)\b",line,re.I):evidence["ultima"]=True
        for label,unit,key,maximum,minimum in (
            (GROSS,MONEY,"gross",Decimal(100000),Decimal("0.01")),
            (DISTANCE,KM,"distance",Decimal(500),Decimal(0)),
        ):
            part=label.match(line)
            if not part:continue
            val=part.group(1).strip() or following
            match=unit.fullmatch(val)
            if not match:continue
            number=Decimal(match.group(1).replace(" ","").replace(",","."))
            if minimum <= number <= maximum:evidence[key].add(number)
        stamp=TIMES.match(line)
        if stamp:
            value=_timestamp(stamp.group(2).strip() or following)
            if value:
                key="started_at" if "начал" in stamp.group(1).casefold() else "completed_at"
                evidence[key].add(value)
        amounts=PERCENT.findall(line)
        if len(amounts)!=1:continue
        number=Decimal(amounts[0].replace(",","."))
        if not 0<=number<=300:continue
        if COMBINED.match(line):kind="total"
        elif DEMAND.match(line):kind="demand"
        elif BASE.match(line):kind="base"
        elif GENERAL.match(line):kind="ambiguous"
        else:continue
        evidence["bonus"].add((kind,float(number)))
    return evidence

def merge_evidence(pages):
    merged={key:set() for key in ("gross","distance","started_at","completed_at","district","bonus")}
    for page in pages:
        for key in merged:merged[key].update(page[key])
    if any(page["cancelled"] for page in pages):return {"status":"cancelled"}
    if len(merged["gross"])!=1 or len(merged["distance"])>1:return {"status":"uncertain"}
    one=lambda key:next(iter(merged[key])) if len(merged[key])==1 else None
    start,complete=one("started_at"),one("completed_at")
    if len(merged["started_at"])>1 or len(merged["completed_at"])>1 or (start and complete and start>complete):
        start=complete=None
    return {"status":"ok","gross":int(one("gross")*100),"distance":float(one("distance")) if one("distance") is not None else None,
            "started_at":start,"completed_at":complete,
            "district":None if any(page["pickup_unknown"] for page in pages) else one("district"),
            "bonus":sorted(merged["bonus"]),"source":any(page["source"] for page in pages),
            "ultima":any(page["ultima"] for page in pages)}

def extract_financial(pages):
    result=merge_evidence([financial_evidence(page) for page in pages])
    return {key:result[key] for key in ("status","gross","distance") if key in result}

def demand_observation(result, profile, details):
    """Build the existing safe observation schema; no exact addresses or identifiers.
    In chat the user confirms the displayed Moscow/Yandex combined-bonus assumption.
    """
    import courier_bonus
    values={kind:set() for kind in courier_bonus.OCR_KINDS}
    for kind,amount in result["bonus"]:
        values[kind].add(amount)
    if not any(values.values()):return None
    sample={"rules_version":2,"source":"yandex_pro","ocr_source":"yandex_pro" if result["source"] else None,
            "ocr_ultima":result["ultima"],"ocr_conflict":any(len(v)>1 for v in values.values()),
            "format":"combined" if values["ambiguous"] and not values["total"] and not values["demand"] else None,
            "order_level":profile.get("base_bonus_level") or None,
            "program":"moscow_rating" if not result["ultima"] else "moscow_other",
            "district":result["district"],
            "district_source":courier_bonus.OCR_PICKUP_SOURCE if result["district"] else None}
    for kind,numbers in values.items():
        sample[f"ocr_{kind}_percent"]=next(iter(numbers)) if len(numbers)==1 else None
        sample[f"ocr_{kind}_candidates"]=sorted(numbers) if len(numbers)>1 else []
    # A conflicted set is never published even if another line claims demand-only.
    if sample["ocr_conflict"]:return None
    # A labelled base that contradicts the selected level is not a reliable
    # combined observation. Explicit demand-only values remain independent.
    level = sample["order_level"]
    if not values["demand"]:
        if result["ultima"]:return None
        if values["base"] and level in courier_bonus.BASE_LEVELS and next(iter(values["base"])) != courier_bonus.BASE_LEVELS[level][0]:
            return None
    return courier_bonus.recalculate(sample,details)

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


def recognize_evidence(data, districts=()):
    """The async caller receives only allowlisted data, never OCR text."""
    return financial_evidence(recognize_image(data), districts)
