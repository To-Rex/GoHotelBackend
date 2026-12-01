"""E-mehmon (emehmon.uz) CRM API — sof qoidalar: sozlama, imzo, so'rov tanasi.

E-mehmon — mehmonlarni davlat ro'yxatiga olish tizimi. Mehmonxona unga
"listok" (ro'yxat varaqasi) yuboradi: mehmon kirganda — yaratadi, chiqqanda —
yopadi (checkout). Integratsiya IXTIYORIY va har FILIAL uchun alohida:
sozlama `branches.settings["emehmon"]` da, uni faqat sozlovchi / tizim ma'muri
kiritadi. Sozlama yoqilmagan filialda hech narsa o'zgarmaydi.

Bu faylda tarmoq ham, baza ham yo'q — faqat hisob-kitob:

* sozlamani to'ldirish va tekshirish (`resolve`, `validate`, `public`);
* so'rov imzosi: `HMAC_SHA256(X-User-Name + X-User-Ts + X-User-Request-Id)`;
* shakl → `POST /listok` tanasi (`build_listok`) va uning tekshiruvi;
* E-mehmon javobini o'qish (`parse_envelope`) va xato kodlarining o'zbekcha
  izohi (`error_text`).

Muhim qoidalar (hujjat: sandbox-api.emehmon.uz/docs):

* `datevisiton` — HAQIQIY kirish vaqti, Toshkent vaqti bilan (`+05:00`),
  faqat oxirgi 12 soat ichida va kelajakda emas.
* Ism-familiya — lotin harflarida, pasportdagidek.
* O'zbekiston fuqarosi (173) va fuqaroligi yo'q shaxs (231) — "mahalliy":
  PINFL kerak (yubormasak E-mehmon o'zi pasport + tug'ilgan sana bo'yicha
  IIV bazasidan topadi). Qolganlar — chet ellik: `id_person` majburiy, u
  `person-lookup` (Chegara xizmati bazasi) orqali olinadi.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone

SETTINGS_KEY = "emehmon"

ENV_SANDBOX = "sandbox"
ENV_PRODUCTION = "production"
#: Manzil faqat shu ikkitadan biri — erkin manzil kiritilmaydi (server o'zi
#: so'rov yuboradi, shuning uchun begona manzilga yo'l yo'q)
BASE_URLS = {
    ENV_SANDBOX: "https://sandbox-api.emehmon.uz",
    ENV_PRODUCTION: "https://api.emehmon.uz",
}
API_PREFIX = "/sync/v1/crm"

UZBEKISTAN = 173
STATELESS = 231
#: "Mahalliy" fuqaroliklar: PINFL bo'yicha yuradi
LOCAL_CITIZENS = (UZBEKISTAN, STATELESS)
PASSPORT_TYPE_PASSPORT = 1
#: Harbiy guvohnoma — mahalliy fuqarodan PINFL talab qilinmaydi
PASSPORT_TYPE_MILITARY = 2

TASHKENT = timezone(timedelta(hours=5))
#: E-mehmon kirish vaqtini faqat shu oraliqda qabul qiladi
ARRIVAL_WINDOW = timedelta(hours=12)

SEXES = ("M", "W")
#: 1 boshqa · 2 naqd · 3 Humo · 4 Uzcard · 5 o'tkazma · 6 shartnoma
PAYMENT_TYPES = (1, 2, 3, 4, 5, 6)
PAYMENT_OTHER, PAYMENT_CASH, PAYMENT_HUMO, PAYMENT_UZCARD, PAYMENT_TRANSFER, PAYMENT_CONTRACT = PAYMENT_TYPES
CARD_PAYMENT_TYPES = (PAYMENT_HUMO, PAYMENT_UZCARD)

DICTIONARIES = (
    "countries", "regions", "districts", "room-types", "visit-types",
    "guest-types", "passport-types", "visa-types", "payment-types",
)
LANGUAGES = ("uz", "ru", "en")

#: Bazada saqlanadigan, lekin javobda HECH QACHON qaytmaydigan maydonlar
SECRET_FIELDS = ("secret_enc",)

_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"\D+")
_NAME_JUNK = re.compile(r"[^A-Z '\-]+")

#: Mehmon kartasidagi fuqarolik (o'zbekcha nom) → ISO kodi. E-mehmon
#: `countries` ma'lumotnomasida shu kod bor — id shu orqali topiladi.
NATIONALITY_CODES = {
    "o'zbekiston": "UZB", "qozog'iston": "KAZ", "qirg'iziston": "KGZ", "tojikiston": "TJK",
    "turkmaniston": "TKM", "rossiya": "RUS", "afg'oniston": "AFG", "ozarbayjon": "AZE",
    "armaniston": "ARM", "belarus": "BLR", "gruziya": "GEO", "turkiya": "TUR", "xitoy": "CHN",
    "hindiston": "IND", "pokiston": "PAK", "eron": "IRN", "janubiy koreya": "KOR",
    "yaponiya": "JPN", "malayziya": "MYS", "indoneziya": "IDN", "baa": "ARE",
    "saudiya arabistoni": "SAU", "misr": "EGY", "isroil": "ISR", "aqsh": "USA", "kanada": "CAN",
    "buyuk britaniya": "GBR", "germaniya": "DEU", "fransiya": "FRA", "italiya": "ITA",
    "ispaniya": "ESP", "niderlandiya": "NLD", "belgiya": "BEL", "shveytsariya": "CHE",
    "avstriya": "AUT", "polsha": "POL", "chexiya": "CZE", "ukraina": "UKR", "moldova": "MDA",
    "litva": "LTU", "latviya": "LVA", "estoniya": "EST", "shvetsiya": "SWE", "norvegiya": "NOR",
    "finlyandiya": "FIN", "daniya": "DNK", "avstraliya": "AUS", "braziliya": "BRA",
}

_CYRILLIC = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "YO", "Ж": "J", "З": "Z",
    "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M", "Н": "N", "О": "O", "П": "P", "Р": "R",
    "С": "S", "Т": "T", "У": "U", "Ф": "F", "Х": "X", "Ц": "TS", "Ч": "CH", "Ш": "SH",
    "Щ": "SH", "Ъ": "", "Ы": "I", "Ь": "", "Э": "E", "Ю": "YU", "Я": "YA",
    "Ў": "O'", "Қ": "Q", "Ғ": "G'", "Ҳ": "H",
}
_APOSTROPHES = str.maketrans({"ʻ": "'", "ʼ": "'", "’": "'", "‘": "'", "`": "'"})


# ------------------------------------------------------------ sozlama --


def _text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _int(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def resolve(raw: dict | None) -> dict:
    """Saqlangan sozlama → to'liq sozlama (yetishmaganlari standart bilan)."""
    raw = raw if isinstance(raw, dict) else {}
    environment = raw.get("environment")
    if environment not in BASE_URLS:
        environment = ENV_SANDBOX
    card = _int(raw.get("card_payment_type_id"))
    secret_enc = raw.get("secret_enc") or None
    return {
        "enabled": bool(raw.get("enabled")),
        "environment": environment,
        "username": _text(raw.get("username"), 120),
        "secret_enc": secret_enc,
        "secret_set": bool(secret_enc),
        "secret_hint": _text(raw.get("secret_hint"), 8) if secret_enc else "",
        "default_visit_type_id": _int(raw.get("default_visit_type_id")),
        "default_guest_type_id": _int(raw.get("default_guest_type_id")),
        "card_payment_type_id": card if card in CARD_PAYMENT_TYPES else PAYMENT_UZCARD,
        # Mehmon bizda chiqarilganda E-mehmon'dan ham avtomatik chiqariladi
        "auto_checkout": raw.get("auto_checkout", True) is not False,
        # Kirish rasmiylashtirilgach ro'yxatga olish oynasi o'zi ochiladi
        "prompt_on_checkin": raw.get("prompt_on_checkin", True) is not False,
        # Bron oynasida tayyorlangan shakl mehmon kirganda O'ZI yuboriladi
        "auto_register": raw.get("auto_register", True) is not False,
        "enabled_at": raw.get("enabled_at") or None,
    }


def validate(cfg: dict) -> list[str]:
    """Yoqish uchun yetishmayotgan narsalar (bo'sh ro'yxat — hammasi joyida)."""
    problems: list[str] = []
    if not cfg.get("username"):
        problems.append("E-mehmon login (X-User-Name) kiritilmagan")
    if not cfg.get("secret_set"):
        problems.append("E-mehmon maxfiy kaliti (secret) kiritilmagan")
    return problems


def public(cfg: dict) -> dict:
    """Javobga chiqadigan qism — maxfiy kalitsiz."""
    data = {k: v for k, v in cfg.items() if k not in SECRET_FIELDS}
    data["base_url"] = BASE_URLS[cfg["environment"]]
    return data


def base_url(cfg: dict) -> str:
    return BASE_URLS[cfg["environment"]]


def enabled_since(cfg: dict) -> datetime | None:
    """Integratsiya yoqilgan payt — bundan oldin kirgan mehmonlar navbatga
    tushmaydi (yoqilganda eski turishlar to'satdan "ro'yxatga olinmagan"
    bo'lib chiqmasin)."""
    raw = cfg.get("enabled_at")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# -------------------------------------------------------------- imzo --


def sign(username: str, ts: str, request_id: str, secret: str) -> str:
    """`X-User-Hash`: HMAC-SHA256(login + vaqt + so'rov id), kichik hex."""
    message = f"{username}{ts}{request_id}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def auth_headers(
    username: str, secret: str, *, now: float | None = None, request_id: str | None = None
) -> dict[str, str]:
    """Har so'rovga YANGI `X-User-Request-Id` (takrori — 403 REPLAY_ATTACK)."""
    ts = str(int(now if now is not None else time.time()))
    rid = request_id or str(uuid.uuid4())
    return {
        "X-User-Name": username,
        "X-User-Ts": ts,
        "X-User-Request-Id": rid,
        "X-User-Hash": sign(username, ts, rid, secret),
    }


# ---------------------------------------------------- qiymatlarni tozalash --


def normalize_passport(value) -> str:
    """Pasport seriya va raqami: bo'shliqsiz, katta harflarda."""
    return _SPACES.sub("", str(value or "")).replace("-", "").upper()[:50]


def latin_name(value) -> str:
    """Ism / familiya — lotin katta harflarida (kirill bo'lsa o'giriladi).

    O'girish — faqat DASTLABKI to'ldirish: aniq yozilish pasportdagidek
    bo'lishi kerak, xodim uni tekshiradi yoki «Bazadan tekshirish» rasmiy
    yozilishni olib keladi.
    """
    text = str(value or "").translate(_APOSTROPHES).upper()
    text = "".join(_CYRILLIC.get(ch, ch) for ch in text)
    text = _NAME_JUNK.sub(" ", text)
    return _SPACES.sub(" ", text).strip()[:50]


_NAME_START = re.compile(r"(^|[\s-])(\w)")


def display_name(value) -> str:
    """`NASIROV` → `Nasirov`, `O'TKIR` → `O'tkir`, `ANNE-MARIE` → `Anne-Marie`.
    Rasmiy (katta harfli) yozilish mehmon kartasiga shu ko'rinishda yoziladi."""
    text = _SPACES.sub(" ", str(value or "")).strip().lower()
    return _NAME_START.sub(lambda m: m.group(1) + m.group(2).upper(), text)[:100]


def digits(value, limit: int = 20) -> str:
    return _DIGITS.sub("", str(value or ""))[:limit]


def iso_date(value) -> str | None:
    """`YYYY-MM-DD` yoki `None` (noto'g'ri sana qabul qilinmaydi)."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


_LOOSE_DATE = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})")
_COMPACT_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def loose_date(value) -> str | None:
    """Tashqi tizim javobidagi sana → `YYYY-MM-DD`.

    Hujjatda ISO ko'rinishi berilgan, lekin amalda `16.08.1987`, `16/08/1987`,
    `19870816` yoki vaqt bilan (`1987-08-16T00:00:00`) kelishi ham mumkin —
    hammasi qabul qilinadi; tushunarsiz qiymat `None`.
    """
    exact = iso_date(value)
    if exact:
        return exact
    text = str(value or "").strip()
    match = _LOOSE_DATE.match(text)
    if match:
        day, month, year = (int(part) for part in match.groups())
    else:
        match = _COMPACT_DATE.match(text)
        if not match:
            return None
        year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


_SEX_WORDS = {
    "M": ("M", "MALE", "MAN", "ERKAK", "E", "1", "М", "МУЖ", "МУЖСКОЙ", "МУЖЧИНА", "ЭРКАК", "Э"),
    "W": ("W", "F", "FEMALE", "WOMAN", "AYOL", "A", "2", "Ж", "ЖЕН", "ЖЕНСКИЙ", "ЖЕНЩИНА", "АЁЛ", "АЕЛ"),
}


def normalize_sex(value) -> str | None:
    """Jins → E-mehmon belgisi: `M` (erkak) yoki `W` (ayol).

    Tashqi bazalar uni turlicha beradi: `M`/`F`, `1`/`2`, `male`/`female`,
    «М»/«Ж», «erkak»/«ayol». Tushunarsiz qiymat `None` — taxmin qilinmaydi.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, dict):
        # {"id": 1, "name": "Erkak"} ko'rinishi
        for key in ("code", "id", "value", "name"):
            found = normalize_sex(value.get(key))
            if found:
                return found
        return None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    text = str(value).translate(_APOSTROPHES).strip().upper().rstrip(".")
    for sex, words in _SEX_WORDS.items():
        if text in words:
            return sex
    return None


def sex_from_pinfl(pinfl, birth_date=None) -> str | None:
    """PINFL (JSHSHIR) dan jins.

    Birinchi raqam asr va jinsni bildiradi: 1/3/5 — erkak, 2/4/6 — ayol
    (1-2: 1800-yillar, 3-4: 1900-yillar, 5-6: 2000-yillar); keyingi olti
    raqam — tug'ilgan sana (KKOOYY). Tug'ilgan sana ma'lum bo'lsa va PINFL
    unga mos kelmasa — bu boshqa odamning (yoki xato terilgan) raqami,
    jins undan OLINMAYDI.
    """
    number = digits(pinfl, 20)
    if len(number) != 14 or number[0] not in "123456":
        return None
    born = iso_date(birth_date)
    if born:
        century = {"1": "18", "2": "18", "3": "19", "4": "19", "5": "20", "6": "20"}[number[0]]
        if f"{century}{number[5:7]}-{number[3:5]}-{number[1:3]}" != born:
            return None
    return "M" if number[0] in "135" else "W"


#: Ma'lumotnomadan standart qiymat nom bo'yicha topiladi (sozlamada
#: tanlanmagan bo'lsa): tashrif maqsadi — «Mehmon», mehmon turi — «Boshqa».
#: Ro'yxat tili turlicha bo'lishi mumkin (uz / ru / en).
_DEFAULT_NAMES = {
    "visit-types": (
        ("mehmon", "mehmon sifatida", "mehmonga", "меҳмон", "гость", "гости", "в гости",
         "гостевой", "гостевая", "guest", "visit", "visiting"),
        ("mehmon", "меҳмон", "гост", "guest"),
    ),
    "guest-types": (
        ("boshqa", "boshqalar", "бошқа", "бошқалар", "другое", "другой", "другие", "прочее",
         "прочие", "иное", "other", "others"),
        ("boshqa", "бошқа", "друг", "проч", "other"),
    ),
}


def default_item_id(name: str, items) -> int | None:
    """Ma'lumotnomadagi standart yozuvning id'si (nom bo'yicha) yoki `None`.

    Avval aniq mos nom, keyin shu so'z bilan boshlanadigan nom qidiriladi —
    «Mehmon» bor joyda «Mehmonxona xodimi» tanlanib qolmasin.
    """
    rule = _DEFAULT_NAMES.get(name)
    if not rule or not isinstance(items, list):
        return None
    exact, stems = rule
    named = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = _int(item.get("id"))
        label = _SPACES.sub(" ", str(item.get("name") or "").translate(_APOSTROPHES)).strip().lower()
        if item_id and label:
            named.append((item_id, label))
    for item_id, label in named:
        if label in exact:
            return item_id
    for item_id, label in named:
        if any(label.startswith(stem) for stem in stems):
            return item_id
    return None


def country_code(nationality: str | None) -> str | None:
    """Mehmon kartasidagi fuqarolik matni → ISO kodi (topilmasa `None`)."""
    key = str(nationality or "").translate(_APOSTROPHES).strip().lower()
    if not key:
        return None
    if key in NATIONALITY_CODES:
        return NATIONALITY_CODES[key]
    upper = key.upper()
    return upper if len(upper) == 3 and upper.isalpha() else None


def citizen_id_for(nationality: str | None, countries: list[dict] | None) -> int | None:
    """Fuqarolik matni → E-mehmon `countries` ma'lumotnomasidagi id."""
    code = country_code(nationality)
    if code == "UZB":
        return UZBEKISTAN
    if not code:
        return None
    for item in countries or []:
        if str(item.get("code") or "").upper() == code:
            return _int(item.get("id"))
    return None


def is_local(citizen_id) -> bool:
    return _int(citizen_id) in LOCAL_CITIZENS


# ------------------------------------------------------- kirish vaqti --


def tashkent_iso(moment: datetime) -> str:
    """`2026-05-22T14:30:00+05:00` — E-mehmon soat va daqiqani QANDAY kelsa
    SHUNDAY yozadi, shuning uchun vaqt Toshkent vaqtida yuboriladi."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(TASHKENT).replace(microsecond=0).isoformat()


def parse_moment(value) -> datetime | None:
    """ISO vaqt → aniq (tz bilan) vaqt. Zonasiz qiymat Toshkent vaqti deb olinadi."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TASHKENT)
    return moment


def arrival_window(now: datetime) -> tuple[datetime, datetime]:
    return now - ARRIVAL_WINDOW, now


def arrival_problem(arrival: datetime | None, now: datetime) -> str | None:
    """Kirish vaqti E-mehmon qabul qiladigan oraliqdami."""
    if arrival is None:
        return "Kirish vaqti ko'rsatilmagan"
    earliest, latest = arrival_window(now)
    # Soatlar orasidagi kichik farq (brauzer ↔ server) uchun bir daqiqa
    if arrival > latest + timedelta(minutes=1):
        return "Kirish vaqti kelajakda bo'lishi mumkin emas"
    if arrival < earliest:
        return "Kirish vaqti 12 soatdan eski — E-mehmon faqat oxirgi 12 soatni qabul qiladi"
    return None


def stay_days(check_in: date | None, check_out: date | None) -> int:
    """Rejalashtirilgan sutkalar soni (1..365)."""
    if not check_in or not check_out:
        return 1
    return max(1, min(365, (check_out - check_in).days))


# ------------------------------------------------------ listok tanasi --


def clean_form(form: dict | None) -> dict:
    """Shakl qiymatlari — tozalangan, bir xil ko'rinishda (saqlash va
    qayta to'ldirish uchun ham shu ishlatiladi)."""
    form = form if isinstance(form, dict) else {}
    children = []
    for child in form.get("children") or []:
        if not isinstance(child, dict):
            continue
        name = _text(child.get("full_name"), 255)
        if not name:
            continue
        children.append({
            "full_name": name,
            "gen": child.get("gen") if child.get("gen") in SEXES else None,
            "birth_day": iso_date(child.get("birth_day")),
        })
    arrival = parse_moment(form.get("arrival"))
    amount = form.get("amount")
    try:
        amount = max(0, round(float(amount))) if amount not in (None, "") else None
    except (TypeError, ValueError):
        amount = None
    days = _int(form.get("days"))
    return {
        "surname": latin_name(form.get("surname")),
        "firstname": latin_name(form.get("firstname")),
        "lastname": latin_name(form.get("lastname")),
        "citizen_id": _int(form.get("citizen_id")),
        "passport_number": normalize_passport(form.get("passport_number")),
        "passport_type_id": _int(form.get("passport_type_id")) or PASSPORT_TYPE_PASSPORT,
        "passport_date": iso_date(form.get("passport_date")),
        "passport_issued_by": _text(form.get("passport_issued_by"), 255),
        "birth_date": iso_date(form.get("birth_date")),
        "sex": form.get("sex") if form.get("sex") in SEXES else None,
        "pinfl": digits(form.get("pinfl"), 14),
        "person_id": _text(form.get("person_id"), 255),
        "visit_type_id": _int(form.get("visit_type_id")),
        "guest_type_id": _int(form.get("guest_type_id")),
        "arrival": tashkent_iso(arrival) if arrival else None,
        "days": min(days, 365) if days else None,
        "room": _text(form.get("room"), 50),
        "amount": amount,
        "paid": bool(form.get("paid")),
        "birth_country_id": _int(form.get("birth_country_id")),
        "from_country_id": _int(form.get("from_country_id")),
        "visa_type_id": _int(form.get("visa_type_id")),
        "visa_number": _text(form.get("visa_number"), 50),
        "visa_from": iso_date(form.get("visa_from")),
        "visa_to": iso_date(form.get("visa_to")),
        "visa_issued_by": _text(form.get("visa_issued_by"), 255),
        "kpp_number": _text(form.get("kpp_number"), 50),
        "kpp_date": iso_date(form.get("kpp_date")),
        "children": children,
    }


#: Turishga tegishli maydonlar — bron oynasida oldindan tayyorlangan shaklda
#: (qoralamada) bo'lmaydi: ular mehmon KIRGAN paytda bron bo'yicha qo'yiladi
STAY_FIELDS = ("arrival", "days", "room", "amount", "paid")


def strip_stay(form: dict) -> dict:
    """`clean_form` natijasidan turish maydonlarini olib tashlaydi (qoralama)."""
    blank = clean_form({})
    return {**form, **{key: blank[key] for key in STAY_FIELDS}}


def person_problems(form: dict) -> list[str]:
    """Shaxsga tegishli yetishmovchiliklar (`form` — `clean_form` natijasi).

    Kirish vaqti va muddat bu yerda tekshirilmaydi — ular bronga tegishli va
    mehmon kirganda qo'yiladi. Bron oynasida "shakl tayyormi" shu bilan
    aniqlanadi.
    """
    problems: list[str] = []
    if not form["surname"]:
        problems.append("Familiya (lotin harflarida) kiritilmagan")
    if not form["firstname"]:
        problems.append("Ism (lotin harflarida) kiritilmagan")
    if not form["citizen_id"]:
        problems.append("Fuqarolik tanlanmagan")
    if not form["passport_number"]:
        problems.append("Pasport seriya va raqami kiritilmagan")
    if not form["birth_date"]:
        problems.append("Tug'ilgan sana kiritilmagan")
    if not form["passport_date"]:
        problems.append("Pasport berilgan sana kiritilmagan")
    elif form["birth_date"] and form["passport_date"] <= form["birth_date"]:
        problems.append("Pasport berilgan sana tug'ilgan sanadan keyin bo'lishi kerak")
    if not form["sex"]:
        problems.append("Jinsi tanlanmagan")
    if not form["visit_type_id"]:
        problems.append("Tashrif maqsadi tanlanmagan")
    if not form["guest_type_id"]:
        problems.append("Mehmon turi tanlanmagan")
    if form["citizen_id"] and not is_local(form["citizen_id"]) and not form["person_id"]:
        problems.append(
            "Chet el fuqarosi uchun «Bazadan tekshirish» kerak (Chegara xizmati identifikatori)"
        )
    if form["pinfl"] and len(form["pinfl"]) != 14:
        problems.append("PINFL 14 ta raqamdan iborat bo'lishi kerak")
    return problems


def form_problems(form: dict, now: datetime) -> list[str]:
    """Yuborishdan OLDINGI tekshiruv (`form` — `clean_form` natijasi).

    E-mehmon baribir o'zi tekshiradi; bu yerda ochiq-oydin xatolar tarmoqqa
    chiqmasdan, tushunarli matn bilan qaytariladi.
    """
    problems = person_problems(form)
    if not form["days"]:
        problems.append("Turish muddati (sutka) kiritilmagan")
    arrival_issue = arrival_problem(parse_moment(form["arrival"]), now)
    if arrival_issue:
        problems.append(arrival_issue)
    return problems


def build_listok(form: dict, *, actor_id: str | None = None, actor_name: str | None = None) -> dict:
    """`clean_form` natijasi → `POST /listok` tanasi (bo'sh maydonlarsiz)."""
    body: dict = {
        "surname": form["surname"],
        "firstname": form["firstname"],
        "id_citizen": form["citizen_id"],
        "passportNumber": form["passport_number"],
        "datePassport": form["passport_date"],
        "datebirth": form["birth_date"],
        "datevisiton": form["arrival"],
        "wdays": form["days"],
        "sex": form["sex"],
        "id_visittype": form["visit_type_id"],
        "id_guest": form["guest_type_id"],
    }
    optional = {
        "lastname": form["lastname"],
        "id_passporttype": form["passport_type_id"]
        if form["passport_type_id"] != PASSPORT_TYPE_PASSPORT else None,
        "passportIssuedBy": form["passport_issued_by"],
        "propiska": form["room"],
        "amount": form["amount"],
        "payed": 1 if form["paid"] else None,
        "id_country": form["birth_country_id"],
        "id_countryFrom": form["from_country_id"],
        "id_visatype": form["visa_type_id"],
        "visaNumber": form["visa_number"],
        "dateVisaOn": form["visa_from"],
        "dateVisaOff": form["visa_to"],
        "visaIssuedBy": form["visa_issued_by"],
        "kppNumber": form["kpp_number"],
        "dateKPP": form["kpp_date"],
        "crm_actor_id": _text(actor_id, 64),
        "crm_actor_name": _text(actor_name, 120),
    }
    if is_local(form["citizen_id"]):
        # PINFL bo'lmasa yuborilmaydi — E-mehmon pasport + tug'ilgan sana
        # bo'yicha IIV bazasidan o'zi topadi
        optional["pinfl"] = form["pinfl"]
    else:
        optional["id_person"] = form["person_id"]
    for key, value in optional.items():
        if value not in (None, "", []):
            body[key] = value
    if form["children"]:
        body["children"] = form["children"]
    return body


def encode_body(body: dict) -> bytes:
    """Tana — DOIM bir xil baytlar: `Idempotency-Key` bilan qayta yuborishda
    tana aynan bir xil bo'lishi shart."""
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def body_hash(body: dict) -> str:
    return hashlib.sha256(encode_body(body)).hexdigest()


# ------------------------------------------------------------ chiqish --

_LEGACY_METHODS = {
    "CREDIT_CARD": "CARD",
    "DEBIT_CARD": "CARD",
    "MOBILE_PAYMENT": "ONLINE",
    "TRANSFER": "BANK_TRANSFER",
}


def payment_type_for(method: str | None, cfg: dict) -> int:
    """Bizdagi to'lov usuli → E-mehmon `payment_type_id`."""
    key = str(method or "").strip().upper()
    key = _LEGACY_METHODS.get(key, key)
    if key == "CASH":
        return PAYMENT_CASH
    if key == "CARD":
        return cfg.get("card_payment_type_id") or PAYMENT_UZCARD
    if key == "BANK_TRANSFER":
        return PAYMENT_TRANSFER
    return PAYMENT_OTHER


def dominant_method(amounts: dict[str, float]) -> str | None:
    """Eng ko'p pul tushgan to'lov usuli (to'lov bo'lmasa `None`)."""
    best = None
    for method, amount in amounts.items():
        if amount > 0 and (best is None or amount > amounts[best]):
            best = method
    return best


def checkout_share(total: float, reported: float, remaining: int) -> int:
    """Bron summasidan shu mehmonga to'g'ri keladigan ulush (butun so'm).

    Bron bitta, mehmon (listok) bir nechta bo'lishi mumkin: summa hali
    chiqarilmagan mehmonlar o'rtasida teng bo'linadi — hammasi chiqarilganda
    yig'indi bron summasiga teng chiqadi.
    """
    rest = max(float(total or 0) - float(reported or 0), 0.0)
    return int(round(rest / max(int(remaining or 1), 1)))


# ------------------------------------------------------------- javob --

NETWORK_ERROR = "NETWORK_ERROR"
BAD_RESPONSE = "BAD_RESPONSE"

#: Natijasi NOMA'LUM xatolar: so'rov E-mehmon'ga yetgan bo'lishi mumkin —
#: qayta yuborishda o'sha `Idempotency-Key` ishlatiladi (ikki marta yozilmasin)
UNCERTAIN_CODES = frozenset({
    NETWORK_ERROR, BAD_RESPONSE, "INTERNAL_ERROR", "INTERNAL_GATEWAY_ERROR",
    "SERVICE_UNAVAILABLE", "TOO_MANY_REQUESTS",
})

ERROR_TEXTS = {
    NETWORK_ERROR: "E-mehmon serveriga ulanib bo'lmadi. Birozdan keyin qayta urinib ko'ring",
    BAD_RESPONSE: "E-mehmon tushunarsiz javob qaytardi. Birozdan keyin qayta urinib ko'ring",
    "MISSING_AUTH_HEADERS": "So'rovda imzo sarlavhalari yetishmaydi",
    "INVALID_TIMESTAMP": "So'rov vaqti noto'g'ri",
    "REQUEST_TIME_EXPIRED": "Server soati E-mehmon soatidan 5 daqiqadan ko'p farq qilmoqda",
    "INVALID_REQUEST_ID": "So'rov identifikatori noto'g'ri",
    "USER_NOT_FOUND": "E-mehmon login topilmadi — Sozlamalardagi loginni tekshiring",
    "IP_DENY": "Server IP manzili E-mehmon'da ruxsat etilmagan — E-mehmon ma'muriga murojaat qiling",
    "REPLAY_ATTACK": "So'rov takrorlandi — qayta urinib ko'ring",
    "INVALID_SIGNATURE": "Imzo noto'g'ri — Sozlamalardagi maxfiy kalitni tekshiring",
    "ACCESS_DENIED": "E-mehmon bu amalga ruxsat bermadi",
    "HOTEL_MISMATCH": "Bu yozuv boshqa mehmonxonaga tegishli",
    "INVALID_IDEMPOTENCY_KEY": "Takrorlash kaliti noto'g'ri",
    "IDEMPOTENCY_KEY_REUSED_DIFFERENT_BODY": "Ma'lumot o'zgargan — qayta yuboring",
    "HOTEL_BANNED": "Mehmonxona E-mehmon'da bloklangan",
    "HOTEL_LICENSE_EXPIRED": "Mehmonxona litsenziyasi muddati tugagan",
    "HOTEL_DEPOSIT_NEGATIVE": "E-mehmon depoziti yetarli emas — balansni to'ldiring",
    "CRM_REGISTRATION_DISABLED": "E-mehmon'da CRM orqali ro'yxatga olish vaqtincha yopilgan",
    "PERSON_ID_REQUIRED_FOR_FOREIGNER":
        "Chet el fuqarosi uchun avval «Bazadan tekshirish» kerak (Chegara xizmati identifikatori)",
    "PINFL_REQUIRED_FOR_LOCAL":
        "PINFL kerak: pasport va tug'ilgan sana bo'yicha IIV bazasidan topilmadi",
    "PERSON_NOT_FOUND_IN_SGB":
        "Chegara xizmati bazasida topilmadi — pasport raqami, tug'ilgan sana va fuqarolikni tekshiring",
    "PERSON_NOT_FOUND_IN_MVD":
        "IIV bazasida topilmadi — pasport raqami va tug'ilgan sanani tekshiring",
    "LOOKUP_TEMPORARILY_BLOCKED":
        "Ketma-ket topilmagan qidiruvlar sabab «Bazadan tekshirish» vaqtincha yopilgan",
    "LISTOK_DUPLICATE_ACTIVE": "Bu pasport bilan mehmonxonada faol ro'yxat allaqachon bor",
    "PASSPORT_DATE_BEFORE_BIRTHDAY": "Pasport berilgan sana tug'ilgan sanadan keyin bo'lishi kerak",
    "CHECKIN_DATE_OUT_OF_WINDOW":
        "Kirish vaqti ruxsat etilgan oraliqda emas (faqat oxirgi 12 soat, kelajak emas)",
    "ROOM_CAPACITY_EXCEEDED": "Xonada (yoki mehmonxonada) bo'sh o'rin qolmagan",
    "LISTOK_GRACE_PERIOD_EXPIRED": "Ro'yxatni faqat yaratilgandan keyingi 5 daqiqa ichida tuzatish mumkin",
    "LISTOK_ALREADY_CHECKED_OUT": "Mehmon E-mehmon'dan allaqachon chiqarilgan",
    "LISTOK_NOT_FOUND": "E-mehmon'da bunday ro'yxat topilmadi",
    "VALIDATION_ERROR": "E-mehmon ma'lumotni qabul qilmadi",
    "TOO_MANY_REQUESTS": "So'rovlar soni chegaradan oshdi — birozdan keyin qayta urinib ko'ring",
    "INTERNAL_ERROR": "E-mehmon serverida xatolik — birozdan keyin qayta urinib ko'ring",
    "INTERNAL_GATEWAY_ERROR": "E-mehmon tashqi bazaga ulana olmadi — birozdan keyin qayta urinib ko'ring",
    "SERVICE_UNAVAILABLE": "E-mehmon vaqtincha ishlamayapti — birozdan keyin qayta urinib ko'ring",
}

_ROOM_REASONS = {
    "room_full": "Xonadagi barcha o'rinlar band (E-mehmon bo'yicha)",
    "hotel_full": "Mehmonxonaning sertifikatlangan o'rinlari to'lgan",
}


def error_text(error_code: str | None, message: str | None = None, meta: dict | None = None) -> str:
    """E-mehmon xato kodi → xodim tushunadigan matn."""
    code = str(error_code or "")
    meta = meta if isinstance(meta, dict) else {}
    if code == "ROOM_CAPACITY_EXCEEDED" and meta.get("reason") in _ROOM_REASONS:
        return _ROOM_REASONS[meta["reason"]]
    text = ERROR_TEXTS.get(code)
    if text is None:
        return _text(message, 300) or "E-mehmon xatosi"
    if code == "VALIDATION_ERROR":
        field = _text(meta.get("field"), 60)
        detail = _text(message, 200)
        extra = " · ".join(part for part in (field, detail) if part)
        return f"{text}: {extra}" if extra else text
    if code == "CHECKIN_DATE_OUT_OF_WINDOW" and meta.get("min_allowed"):
        return f"{text}. Eng erta: {meta.get('min_allowed')}"
    return text


class EmehmonError(Exception):
    """E-mehmon so'rovi bajarilmadi (rad etildi yoki yetib bormadi)."""

    def __init__(
        self,
        error_code: str,
        message: str | None = None,
        *,
        status: int = 0,
        meta: dict | None = None,
        request_id: str | None = None,
    ) -> None:
        self.error_code = error_code or BAD_RESPONSE
        self.status = status
        self.meta = meta if isinstance(meta, dict) else {}
        self.request_id = request_id
        self.raw_message = message
        self.text = error_text(self.error_code, message, self.meta)
        super().__init__(self.text)

    @property
    def uncertain(self) -> bool:
        """Natija noma'lum: so'rov bajarilgan bo'lishi ham mumkin."""
        return self.error_code in UNCERTAIN_CODES

    def as_dict(self) -> dict:
        return {
            "error_code": self.error_code,
            "error": self.text,
            "meta": self.meta,
            "status": self.status,
        }


def parse_envelope(status: int, payload) -> dict:
    """E-mehmon javobi → `data`. Xato bo'lsa — `EmehmonError`.

    Muvaffaqiyat: `{"code": 200, "message": "OK", "data": {...}}`.
    Xato: `{"code": 422, "error_code": "...", "message": "...", "meta": {...}}` —
    matnga emas, `error_code` ga tayaniladi.
    """
    if not isinstance(payload, dict):
        raise EmehmonError(BAD_RESPONSE, status=status)
    if 200 <= status < 300 and not payload.get("error_code"):
        data = payload.get("data")
        return data if isinstance(data, dict) else {"value": data}
    raise EmehmonError(
        str(payload.get("error_code") or f"HTTP_{status}"),
        payload.get("message"),
        status=status,
        meta=payload.get("meta"),
        request_id=payload.get("request_id"),
    )


#: `person-lookup` javobidagi maydon nomlari. Birinchisi — hujjatdagi nom;
#: qolganlari — amalda uchrashi mumkin bo'lgan boshqa yozilishlar (nomlar
#: katta-kichik harf va `_` / `-` farqisiz solishtiriladi).
_LOOKUP_KEYS = {
    "surname": ("surname", "surnamelatin", "surnamelat", "surnameen", "surnameeng", "familyname",
                "familiya", "family"),
    "firstname": ("firstname", "firstnamelatin", "firstnamelat", "firstnameen", "firstnameeng",
                  "givenname", "givennames", "ism"),
    "lastname": ("lastname", "patronym", "patronymic", "middlename", "fathername", "otchestvo"),
    "full_name": ("fullname", "fio", "fish"),
    "birth_date": ("datebirth", "birthdate", "dateofbirth", "birthday", "dob"),
    "sex": ("sex", "gender", "jinsi", "pol", "sexid", "genderid"),
    "passport_date": ("datepassport", "passportdate", "dateissue", "issuedate", "dateofissue",
                      "passportissuedate", "docgivedate", "givedate", "datebegin", "docdatebegin"),
    "passport_issued_by": ("passportissuedby", "issuedby", "docgiveplace", "giveplace",
                           "passportgivenby"),
    "pinfl": ("pinfl", "pin", "pnfl", "jshshir", "personalnumber"),
    "person_id": ("personid", "idperson"),
    "visa_type_id": ("idvisatype", "visatypeid"),
    "visa_number": ("visanumber",),
    "visa_from": ("datevisaon", "visafrom", "visadateon"),
    "visa_to": ("datevisaoff", "visato", "visadateoff"),
    "visa_issued_by": ("visaissuedby",),
    "kpp_number": ("kppnumber",),
    "kpp_date": ("datekpp", "kppdate"),
    "birth_country_id": ("idcountry", "birthcountryid"),
    "from_country_id": ("idcountryfrom", "fromcountryid"),
    "birth_place": ("birthplace",),
    "source": ("source",),
}
#: Javob shu nomli ichki obyektga o'ralgan bo'lishi mumkin
_LOOKUP_WRAPPERS = ("person", "data", "result", "item", "passport", "document", "visa")


def _lookup_fields(data) -> dict:
    """Javobni tekis lug'atga keltiradi: kalitlar kichik harfda, ajratgichsiz."""
    if isinstance(data, list):
        data = next((item for item in data if isinstance(item, dict)), None)
    if not isinstance(data, dict):
        return {}
    flat: dict = {}

    def absorb(source: dict) -> None:
        for key, value in source.items():
            name = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if name and name not in flat and not isinstance(value, (dict, list)):
                flat[name] = value

    absorb(data)
    for key, value in data.items():
        name = re.sub(r"[^a-z0-9]", "", str(key).lower())
        if name in _LOOKUP_WRAPPERS:
            inner = value[0] if isinstance(value, list) and value else value
            if isinstance(inner, dict):
                absorb(inner)
        elif name in _LOOKUP_KEYS["sex"] and isinstance(value, dict):
            flat.setdefault(name, value)
    return flat


def lookup_extras(data) -> dict:
    """Shaklga kirmaydigan, lekin xodimga ko'rsatiladigan ma'lumot."""
    flat = _lookup_fields(data)
    return {
        "source": _text(flat.get("source"), 30) or None,
        "birth_place": _text(flat.get("birthplace"), 255) or None,
    }


def person_from_lookup(data: dict | None) -> dict:
    """`person-lookup` javobi → shakl maydonlari (faqat kelganlari).

    Mahalliy fuqaro (IIV): pinfl, F.I.O., jins, pasport berilgan sana.
    Chet ellik (Chegara xizmati): `person_id` va viza maydonlari — javobning
    aniq tarkibi hujjatda to'liq berilmagan, shuning uchun bor maydonlargina
    olinadi.

    Javob BARDOSHLI o'qiladi: maydon nomi boshqacha yozilgan (`first_name`,
    `birthDate`), ichki obyektga o'ralgan, sana `16.08.1987`, jins `1` /
    `male` / «Ж» ko'rinishida kelgan bo'lsa ham shakl to'ladi. Jins umuman
    kelmasa — PINFL'dan aniqlanadi.
    """
    flat = _lookup_fields(data)
    out: dict = {}

    def pick(field: str):
        for name in _LOOKUP_KEYS[field]:
            value = flat.get(name)
            if value not in (None, "", []):
                return value
        return None

    def put(key: str, value) -> None:
        if value not in (None, "", []):
            out[key] = value

    surname, firstname, patronymic = (
        latin_name(pick("surname")), latin_name(pick("firstname")), latin_name(pick("lastname")),
    )
    if not surname or not firstname:
        # F.I.O. bitta satrda: FAMILIYA ISM OTASINING ISMI
        parts = latin_name(pick("full_name")).split()
        if len(parts) >= 2:
            surname = surname or parts[0]
            firstname = firstname or parts[1]
            patronymic = patronymic or " ".join(parts[2:])[:50]
    put("surname", surname)
    put("firstname", firstname)
    put("lastname", patronymic)
    birth = loose_date(pick("birth_date"))
    put("birth_date", birth)
    pinfl = digits(pick("pinfl"), 20)
    if len(pinfl) != 14:
        pinfl = ""  # PINFL emas (boshqa raqam) — shaklga xato qiymat tushmasin
    put("sex", normalize_sex(pick("sex")) or sex_from_pinfl(pinfl, birth))
    put("passport_date", loose_date(pick("passport_date")))
    put("passport_issued_by", _text(pick("passport_issued_by"), 255))
    put("pinfl", pinfl)
    put("person_id", _text(pick("person_id"), 255))
    put("visa_type_id", _int(pick("visa_type_id")))
    put("visa_number", _text(pick("visa_number"), 50))
    put("visa_from", loose_date(pick("visa_from")))
    put("visa_to", loose_date(pick("visa_to")))
    put("visa_issued_by", _text(pick("visa_issued_by"), 255))
    put("kpp_number", _text(pick("kpp_number"), 50))
    put("kpp_date", loose_date(pick("kpp_date")))
    put("birth_country_id", _int(pick("birth_country_id")))
    put("from_country_id", _int(pick("from_country_id")))
    return out


def lookup_shape(data) -> list[str]:
    """Javobdagi maydon NOMLARI (qiymatsiz) — kutilmagan tarkibni jurnalga
    yozish uchun; shaxsiy ma'lumot jurnalga tushmaydi."""
    return sorted(_lookup_fields(data))
