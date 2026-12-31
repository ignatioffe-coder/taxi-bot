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
from dataclasses import dataclass, replace
from decimal import Decimal
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps

from pickup_districts import resolve_address

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 12_000_000
TTL = 600
LIMIT = 128
CHAT_OCR_VERSION = "chat-ocr-10"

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
    pickup_district: str | None = None
    manual_pickup: bool = False

class Sessions:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.uploads: dict[str, Upload] = {}
        self.previews: dict[str, Preview] = {}
        self.corrections = {}

    def discard_owner(self, owner):
        for entries in (self.uploads, self.previews):
            for token, item in list(entries.items()):
                if item.owner == owner:
                    entries.pop(token, None)
        self.corrections.pop(owner, None)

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

    def offer_preview(self, owner, work_type, gross, distance, work_date, *, started_at=None, completed_at=None, observation=None, pickup_district=None):
        self._prune()
        if len(self.previews) >= LIMIT:
            return None
        token = secrets.token_urlsafe(16)
        self.previews[token] = Preview(owner, work_type, gross, distance, work_date, self.clock()+TTL, started_at, completed_at, observation, pickup_district)
        return token

    def pickup_preview(self, token, owner):
        self._prune()
        item = self.previews.get(token)
        if (item and item.owner == owner and item.work_type == "courier"
                and (not item.pickup_district or item.manual_pickup)):
            return item
        return None

    def select_pickup(self, token, owner, district):
        import courier_bonus
        from districts import MOSCOW_DISTRICTS

        item = self.pickup_preview(token, owner)
        if not item or district not in MOSCOW_DISTRICTS:
            return None
        observation = item.observation
        if observation:
            observation = dict(observation, district=district, district_source=courier_bonus.PICKUP_SOURCE)
        # Invalidate stale confirmation buttons without extending the original TTL.
        updated = replace(item, pickup_district=district, observation=observation, manual_pickup=True)
        new_token = secrets.token_urlsafe(16)
        del self.previews[token]
        self.previews[new_token] = updated
        return new_token, updated

    def take_preview(self, token, owner):
        self._prune()
        item = self.previews.get(token)
        return self.previews.pop(token) if item and item.owner == owner else None

    def correction(self, owner, message_id):
        item = self.corrections.get(owner)
        if item and item[0] == message_id and item[1] > self.clock():
            return item[2:]
        return None

    def offer_correction(self, owner, message_id, result, work_type, profile):
        self.corrections = {key: value for key, value in self.corrections.items()
                            if value[1] > self.clock()}
        if len(self.corrections) < LIMIT or owner in self.corrections:
            self.corrections[owner] = (message_id, self.clock() + TTL, result, work_type, profile.get("base_bonus_level"))
            return True
        return False


def parse_correction(field, text):
    if not re.fullmatch(r"\d{1,6}(?:[,.]\d{1,2})?", text.strip()):
        return None
    value = Decimal(text.strip().replace(",", "."))
    if field == "gross" and 0 < value <= 100000:
        return int(value * 100)
    if field == "distance" and 0 <= value <= 1000:
        return float(value)
    return None


# Only financial labels, not paid delivery, base fare, or surcharge.
GROSS = re.compile(r"^(?:оплата(?: за заказ)?|итого (?:исполнителю|к оплате)|order pay)\s*[:—–-]?\s*(.*)$", re.I)
FARE = re.compile(r"^стоимость заказа\s*[:—–-]?\s*(.*)$",re.I)
SURCHARGE_MONEY = re.compile(r"^(?:доплата|надбавка)\s+\d{1,3}(?:[.,]\d{1,2})?\s*%\s*[:—–-]?\s*(.*)$",re.I)
# Numeric total with damaged currency glyph (only used when independently
# corroborated by the labelled fare and surcharge money).
GROSS_HINT = re.compile(r"^(\d{1,6}(?: \d{3})*[,.]\d{2})(?:[269#]|\s*(?:[₽РрPp#]\.?))?(?:\s+[\^∧⌃˄АAаa®©])?$",re.I)
DISTANCE = re.compile(r"^(?:расстояние|дистанция|distance)\s*[:—–-]?\s*(.*)$", re.I)
MONEY = re.compile(r"^(\d{1,6}(?: \d{3})*(?:[,.]\d{1,2})?)\s*(?:₽|[рp]\.?|руб(?:\.|лей)?|RUB)(?:\s+[\^∧⌃˄АAаa®©])?$", re.I)
KM = re.compile(r"^((?:\d{1,3}|[оo](?=[,.]))(?:[,.]\d{1,3})?)\s*(?:км|km)$", re.I)
PRIVATE_LABEL = re.compile(r"^(?:откуда|куда|адрес(?: отправления| назначения| доставки)?|точка [абab]|получатель|отправитель|имя|фио|телефон|номер заказа|заказ №)\s*[:—–-]?\s*(.*)$", re.I)
PICKUP = re.compile(r"^(?:откуда|адрес отправления|забрать|точка [аa])(?:\s*[:—–-]\s*|\s+|$)(.*)$",re.I)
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
# The expanded Yandex Pro surcharge card lists two separate components.
RATING_COMPONENT = re.compile(r"^за\s+рейтинг\s*[^\w\d]*\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*%$", re.I)
ORDER_COMPONENT = re.compile(r"^[з3][аa]\s*[з3][аa][кk][аa][з3]\s*[^\w\d]*\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*%$", re.I)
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

_PICKUP_UI = re.compile(r"^(?:[•·©®⌃∧^]+|точка забора|адрес забора|показать на карте)$", re.I)
_STREET_PREFIX = re.compile(r"^(?:ул(?:ица|\.)|проспект|пр-т|шоссе|переулок|бульвар|набережная|проезд)\s+", re.I)
_HOUSE_LINE = re.compile(r"^(?:(?:д(?:ом)?|вл(?:адение)?)\.?\s*)?\d{1,4}[а-яa-z]?(?:/\d{1,4}[а-яa-z]?)?(?:\s*(?:[кk](?:орп(?:ус)?)?\.?|[сc](?:тр(?:оение)?)?\.?)\s*\d{1,3}[а-яa-z]?)?$", re.I)


def _pickup_district(value, following, known):
    candidates = [value] if value else []
    for line in following:
        if PRIVATE_LABEL.match(line) or PICKUP.match(line) or PHONE.search(line) or ORDER_ID.search(line):
            break
        if _PICKUP_UI.fullmatch(line):
            continue
        candidates.append(line)
        if len(candidates) == 2:
            break
    if not candidates:
        return None, "no_house"
    value = re.sub(r"^(?:г\.\s*)?москва\s*,\s*", "", candidates[0], flags=re.I)
    marker = re.match(r"^(?:район|р-н)(?:\s*:\s*|\s+)", value, re.I)
    district_key = (value[marker.end():] if marker else value).casefold().replace("ё", "е")
    if (marker or not _STREET_PREFIX.match(value)) and district_key in known:
        return known[district_key], "resolved"
    if len(candidates) == 2:
        following = candidates[1]
        if "," not in value.rstrip(",") and _HOUSE_LINE.fullmatch(following):
            value = f"{value.rstrip(',')}, {following}"
        elif re.match(r"^(?:корпус|корп\.|строение|стр\.)\s*", following, re.I):
            value = f"{value} {following}"
    return resolve_address(value)


def financial_evidence(page, district_names=()):
    """Return only typed allowlisted evidence. Never return any original line."""
    evidence={"gross":set(),"distance":set(),"started_at":set(),"completed_at":set(),
              "district":set(),"pickup_statuses":set(),"bonus":set(),"source":False,
              "ultima":False,"cancelled":False,"rating_component":set(),"order_component":set(),
              "gross_hint":set(),"fare":set(),"surcharge_money":set()}
    known={n.casefold().replace("ё","е"):n for n in district_names}
    lines=normalize(page)
    for i,line in enumerate(lines):
        following=lines[i+1] if i+1<len(lines) else ""
        pickup=PICKUP.match(line)
        if pickup:
            district, pickup_status = _pickup_district(pickup.group(1).strip(), lines[i + 1:i + 5], known)
            if district in district_names:
                evidence["district"].add(district)
            evidence["pickup_statuses"].add(pickup_status)
            continue
        # Ignore all recipient/contact/order-number lines, including embedded phone/address text.
        if PRIVATE_LABEL.match(line) or PHONE.search(line) or ADDRESS.search(line) or ORDER_ID.search(line):
            continue
        if CANCELLED.fullmatch(line):evidence["cancelled"]=True
        if re.fullmatch(r"яндекс\s*про(?:\s+.*)?",line,re.I):evidence["source"]=True
        if re.search(r"\b(?:ultima|ультима)\b",line,re.I):evidence["ultima"]=True
        gross_label=GROSS.match(line)
        if gross_label:
            hint=GROSS_HINT.fullmatch(gross_label.group(1).strip() or following)
            if hint:
                evidence["gross_hint"].add(Decimal(hint.group(1).replace(" ","").replace(",",".")))
        for label,unit,key,maximum,minimum in (
            (GROSS,MONEY,"gross",Decimal(100000),Decimal("0.01")),
            (FARE,MONEY,"fare",Decimal(100000),Decimal(0)),
            (SURCHARGE_MONEY,MONEY,"surcharge_money",Decimal(100000),Decimal(0)),
            (DISTANCE,KM,"distance",Decimal(500),Decimal(0)),
        ):
            part=label.match(line)
            if not part:continue
            val=part.group(1).strip() or following
            match=unit.fullmatch(val)
            if not match:continue
            number=Decimal(match.group(1).replace(" ","").replace(",",".").replace("О","0").replace("о","0").replace("O","0").replace("o","0"))
            if minimum <= number <= maximum:evidence[key].add(number)
        stamp=TIMES.match(line)
        if stamp:
            value=_timestamp(stamp.group(2).strip() or following)
            if value:
                key="started_at" if "начал" in stamp.group(1).casefold() else "completed_at"
                evidence[key].add(value)
        for regex,key in ((RATING_COMPONENT,"rating_component"),(ORDER_COMPONENT,"order_component")):
            component=regex.fullmatch(line)
            if component:
                evidence[key].add(float(component.group(1).replace(",", ".")))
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
    merged={key:set() for key in ("gross","distance","started_at","completed_at","district","bonus","rating_component","order_component","gross_hint","fare","surcharge_money")}
    for page in pages:
        for key in merged:merged[key].update(page[key])
    if any(page["cancelled"] for page in pages):return {"status":"cancelled"}
    if not merged["gross"] and len(merged["gross_hint"])==len(merged["fare"])==len(merged["surcharge_money"])==1:
        hint=next(iter(merged["gross_hint"]))
        fare=next(iter(merged["fare"]))
        extra=next(iter(merged["surcharge_money"]))
        totals={Decimal(str(amount)) for kind,amount in merged["bonus"] if kind in ("total","ambiguous")}
        # Never infer the payment from unrelated figures (e.g. paid delivery).
        # Only accept a labelled, damaged payment amount where both labelled
        # monetary components AND the displayed percentage corroborate it.
        if (len(totals)==1 and Decimal("0.01")<=hint<=100000 and hint==fare+extra
                and abs(extra-fare*next(iter(totals))/100)<=Decimal("0.01")):
            merged["gross"].add(hint)
    missing = [field for field, invalid in (("gross", len(merged["gross"]) != 1),
                                            ("distance", len(merged["distance"]) > 1)) if invalid]
    one=lambda key:next(iter(merged[key])) if len(merged[key])==1 else None
    start,complete=one("started_at"),one("completed_at")
    if len(merged["started_at"])>1 or len(merged["completed_at"])>1 or (start and complete and start>complete):
        start=complete=None
    pickup_statuses = set().union(*(page["pickup_statuses"] for page in pages))
    district = one("district")
    if len(merged["district"]) > 1 or "conflict" in pickup_statuses or (district and "not_indexed" in pickup_statuses):
        district, pickup_status = None, "conflict"
    elif district:
        pickup_status = "resolved"
    else:
        pickup_status = next((status for status in ("index_unavailable", "not_indexed", "no_house")
                              if status in pickup_statuses), "no_label")
    return {"status":"uncertain" if missing else "ok","missing":missing,
            "gross":int(one("gross")*100) if one("gross") is not None else None,"distance":float(one("distance")) if one("distance") is not None else None,
            "started_at":start,"completed_at":complete,
            "district": district, "pickup_status": pickup_status,
            "bonus":sorted(merged["bonus"]),"rating_component":sorted(merged["rating_component"]),
            "order_component":sorted(merged["order_component"]),"source":any(page["source"] for page in pages),
            "ultima":any(page["ultima"] for page in pages)}

def extract_financial(pages):
    result=merge_evidence([financial_evidence(page) for page in pages])
    if result["status"] != "ok":
        return {"status": result["status"]}
    return {key: result[key] for key in ("status", "gross", "distance")}

def demand_observation(result, profile, details):
    """Build the existing safe observation schema; no exact addresses or identifiers.
    In chat the user confirms the displayed Moscow/Yandex combined-bonus assumption.
    """
    import courier_bonus
    values={kind:set() for kind in courier_bonus.OCR_KINDS}
    for kind,amount in result["bonus"]:
        values[kind].add(amount)
    if not any(values.values()):return None
    ratings=result.get("rating_component", [])
    orders=result.get("order_component", [])
    known_level=profile.get("base_bonus_level")
    totals=values["total"] | values["ambiguous"]
    if len(ratings)>1 or len(orders)>1:
        return None
    if ratings or orders:
        # A labelled breakdown belongs to the order date, not the current
        # profile. The profile may be unset or have changed since that order.
        # With one missing component, use the displayed total only when the
        # implied rating matches a real programme tier. Never guess a total.
        if len(totals)!=1 or result["ultima"]:
            return None
        total=next(iter(totals))
        base=ratings[0] if ratings else round(total-orders[0],2)
        demand=orders[0] if orders else round(total-base,2)
        if not (0<=demand<=300 and abs(base+demand-total)<=0.01):
            return None
        if ((values["base"] and values["base"]!={base})
                or (values["demand"] and values["demand"]!={demand})):
            return None
        matching_level=next((key for key,entry in courier_bonus.BASE_LEVELS.items() if entry[0]==base),None)
        stamp=details.get("completed_at") or details.get("started_at") or details.get("entered_work_date")
        try:
            day=datetime.fromisoformat(stamp).date()
        except (ValueError,TypeError):
            return None
        if matching_level is None or not courier_bonus.PROGRAM_START <= day <= courier_bonus.PROGRAM_END:
            return None
        known_level=matching_level
        values["total"].add(total)
        if ratings:
            values["base"].add(base)
    sample={"rules_version":2,"source":"yandex_pro","ocr_source":"yandex_pro" if result["source"] else None,
            "ocr_ultima":result["ultima"],"ocr_conflict":any(len(v)>1 for v in values.values()),
            "format":"combined" if values["ambiguous"] and not values["total"] and not values["demand"] else None,
            "order_level":known_level or None,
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

def _prepare_image(data):
    if not isinstance(data,bytes) or not 0<len(data)<=MAX_BYTES:raise ValueError("invalid image size")
    with Image.open(io.BytesIO(data)) as original:
        if original.width*original.height>MAX_PIXELS:raise ValueError("image too large")
        image=ImageOps.grayscale(original)
        if max(image.size)<1800:
            factor=min(2,1800/max(image.size))
            image=image.resize((int(image.width*factor),int(image.height*factor)))
        image.thumbnail((2700,2700))
    return image

def _run_image(image, *, lang="rus+eng", tessdata_dir=None, psm=6, tsv=False):
    buffer=io.BytesIO()
    image.save(buffer,format="PNG")
    command=["tesseract","stdin","stdout","-l",lang,"--oem","1","--psm",str(psm)]
    path=Path(tessdata_dir) if tessdata_dir else Path(__file__).parent/"tessdata"
    if path.is_dir() and all((path/f"{language}.traineddata").is_file() for language in lang.split("+")):
        command.extend(["--tessdata-dir",str(path)])
    if tsv:
        command.extend(["-c","tessedit_create_tsv=1"])
    result=subprocess.run(command,input=buffer.getvalue(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=25,check=True)
    return result.stdout.decode("utf-8",errors="replace")


def recognize_image(data, *, lang="rus+eng", tessdata_dir=None):
    """Tesseract stdin/stdout only. Never uses temporary image files."""
    return _run_image(_prepare_image(data),lang=lang,tessdata_dir=tessdata_dir)

def _recover_gross(data, *, tessdata_dir=None):
    """Re-read the amount on a labelled payment row, excluding expansion icons.

    A row needs an exact label and a spatially separated numeric token. Require
    two decimal digits in the re-read (do not guess a lost decimal separator).
    """
    image=_prepare_image(data)
    tsv=_run_image(image,tessdata_dir=tessdata_dir,tsv=True)
    rows={}
    for line in tsv.splitlines():
        p=line.split("\t",11)
        if len(p)!=12 or p[0]!="5" or not p[11].strip():
            continue
        try:
            box=tuple(int(x) for x in p[6:10])
        except ValueError:
            continue
        rows.setdefault(tuple(p[1:5]),[]).append((p[11],box))
    found=set()
    for words in rows.values():
        for i in range(1,len(words)):
            label=" ".join(word for word,_ in words[:i])
            if not GROSS.fullmatch(label) or GROSS.fullmatch(label).group(1).strip():
                continue
            word,(x,y,w,h)=words[i]
            last=words[i-1][1]
            if not re.match(r"^\d",word) or x-last[0]-last[2] < image.width*.06:
                continue
            # Include a separate currency symbol, not the following chevron.
            end=x+w
            if i+1<len(words) and re.fullmatch(r"[₽РрPp]",words[i+1][0]):
                bx,by,bw,bh=words[i+1][1]
                end=bx+bw
                y=min(y,by);h=max(h,bh)
            pad=max(4,h//5)
            crop=image.crop((max(0,x-pad),max(0,y-pad),min(image.width,end+pad),min(image.height,y+h+pad)))
            crop=crop.resize((crop.width*3,crop.height*3),Image.Resampling.LANCZOS)
            crop=ImageOps.expand(crop,border=20,fill=255)
            # The ruble glyph can look like "#" in one segmentation pass.
            # Accept a decimal only if two independent line modes agree.
            readings=[]
            for mode in (7,13,8):
                if mode==8 and len(readings)==2:
                    break
                result=" ".join(_run_image(crop,tessdata_dir=tessdata_dir,psm=mode).split())
                match=re.fullmatch(r"(\d{1,6}(?: \d{3})*[,.]\d{2})\s*(?:[₽РрPp#]\.?|руб\.?)?",result)
                if match:
                    readings.append(Decimal(match.group(1).replace(" ","").replace(",",".")))
            if len(readings)>=2 and len(set(readings))==1 and Decimal("0.01")<=readings[0]<=100000:
                found.add(readings[0])
            break
    return found

def _bounded_pickup(tsv):
    """Read one aligned source line between two strong, standalone labels."""
    rows = {}
    for line in tsv.splitlines():
        parts = line.split("\t", 11)
        if len(parts) != 12 or parts[0] != "5" or not parts[11].strip():
            continue
        x, y, w, h = map(int, parts[6:10])
        rows.setdefault(tuple(parts[1:5]), []).append((parts[11], x, y, w, h, float(parts[10])))
    lines = list(rows.values())
    labels = [(i, row[0][0].casefold().rstrip(":")) for i, row in enumerate(lines)
              if len(row) == 1 and row[0][0].casefold().rstrip(":") in {"откуда", "куда"}]
    if len(labels) != 2:
        return None
    (start, source), (end, target) = labels
    if (source, target) != ("откуда", "куда") or end != start + 2:
        return None
    _, left, top, _, height, confidence = lines[start][0]
    _, right, bottom, _, _, other = lines[end][0]
    if min(confidence, other) < 80 or abs(left - right) > height or height <= 0:
        return None
    words = lines[start + 1]
    # The restaurant icon is sometimes a separate circle glyph to the left.
    glyph, x, _, width, _, _ = words[0]
    if re.fullmatch("[оoОO©®@Ψ•·]{1,2}", glyph) and x + width < left:
        words = words[1:]
    if not words or abs(words[0][1] - left) > height or words[0][2] - top > 4 * height:
        return None
    if any(y < top + height or y + h >= bottom or score < 75
           for _, _, y, _, h, score in words):
        return None
    return resolve_address(" ".join(word[0] for word in words))


def _dark_finance(image, lines, evidence, tessdata_dir):
    """Require the original labelled digits even when the currency glyph is damaged."""
    amounts = set()
    clocks = {}
    for line in lines:
        payment = GROSS.match(line)
        if payment:
            value = re.fullmatch(r"(\d{1,6}[.,]\d{2})(?:\s+\d|\s*[?₽РрPp#])?(?:\s+[\^∧⌃˄АAаa®©])?", payment.group(1))
            if value:
                amounts.add(Decimal(value[1].replace(",", ".")))
        when = TIMES.match(line)
        if when:
            key = "started_at" if "начал" in when[1].lower() else "completed_at"
            clocks.setdefault(key, set()).add(re.sub(r"\D", "", when[2]))
    missing = {key for key in clocks if not evidence[key]}
    if not missing and (evidence["gross"] or len(amounts) != 1):
        return
    for threshold in (165, 155):
        bw = image.point(lambda p: 255 if p > threshold else 0)
        extra = financial_evidence(_run_image(bw, tessdata_dir=tessdata_dir))
        if extra["cancelled"]:
            evidence["cancelled"] = True
            return
        if not evidence["gross"] and len(amounts) == 1 and extra["gross"] == amounts:
            evidence["gross"].update(amounts)
        for key in list(missing):
            if len(extra[key]) == 1:
                stamp = next(iter(extra[key]))
                if clocks[key] == {re.sub(r"\D", "", stamp[:16])}:
                    evidence[key].add(stamp)
                    missing.remove(key)
        if not missing:
            break


def recognize_evidence(data, districts=(), *, tessdata_dir=None):
    """The async caller receives only allowlisted data, never OCR text."""
    page=recognize_image(data, tessdata_dir=tessdata_dir) if tessdata_dir else recognize_image(data)
    evidence=financial_evidence(page,districts)
    # A freestanding heading can otherwise "jump" to the recipient when
    # both the pickup line and faint destination heading disappeared in OCR.
    lines = normalize(page)
    sources = [i for i, line in enumerate(lines) if PICKUP.match(line)]
    if len(sources) == 1 and not PICKUP.match(lines[sources[0]]).group(1):
        following = lines[sources[0] + 1:sources[0] + 6]
        if not any(re.match(r"^(?:куда|адрес доставки|получатель|точка [бb])\b", line, re.I)
                   for line in following):
            evidence["district"].clear()
            evidence["pickup_statuses"].add("no_house")
    route = (districts and len(sources) <= 1 and not evidence["district"]
             and "conflict" not in evidence["pickup_statuses"]
             and (ADDRESS.search(page) or re.search(r"[а-яё],\s*\d{1,4}\b", page, re.I)))
    payment = any(GROSS.match(line) for line in lines)
    missing_payment = payment and not evidence["gross"]
    if route or missing_payment:
        try:
            image = _prepare_image(data)
            dark = sum(image.histogram()[:96]) > image.width * image.height / 2
            if dark:
                image = ImageOps.invert(image)
            if route:
                # Exclude the left icon rail, never infer a pickup from position.
                # Both boundaries and a single high-confidence row are mandatory.
                block = image.crop((round(image.width * .09), 0, image.width, round(image.height * .6)))
                cutoff = 200 if dark else 220
                mask = block.point(lambda p: 255 if p > cutoff else 0)
                recovered = _bounded_pickup(_run_image(mask, tessdata_dir=tessdata_dir, tsv=True))
                if recovered is None and not dark:
                    # Preserve the original full-width pass for very pale labels.
                    mask = image.point(lambda p: 255 if p > 236 else 0)
                    recovered = _bounded_pickup(_run_image(mask, tessdata_dir=tessdata_dir, tsv=True))
                if recovered:
                    district, status = recovered
                    evidence["pickup_statuses"] = {status}
                    if district in districts:
                        evidence["district"].add(district)
            if dark and missing_payment:
                _dark_finance(image, lines, evidence, tessdata_dir)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # Optional passes must not discard primary evidence.
    # A payment label is present, but the normal OCR reading was damaged by the
    # right-hand UI glyph. Avoid additional passes on detail-only screenshots.
    if not evidence["gross"] and payment:
        try:
            evidence["gross"].update(_recover_gross(data,tessdata_dir=tessdata_dir))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # Optional recovery failure must not discard recognized fields.
    return evidence
