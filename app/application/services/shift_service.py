"""Smena va kassa sessiyalari xizmati.

Qoidalar (jahon amaliyoti: Opera PMS / r_keeper uslubida):
  1. Har kassir — o'z sessiyasi: pul kassaning emas, sessiyaning hisobida.
  2. "Ko'r sanash": yopishda xodim avval haqiqiy pulni kiritadi, kutilgan
     summa hisoblanib keyin ko'rsatiladi.
  3. Farq (kamomad ham, ortiqcha ham) har doim sessiya egasiga yoziladi.
  4. Qattiq blok: filialda yopilmagan/topshirilmagan sessiya bor ekan boshqa
     xodim yangi sessiya ocholmaydi — qabul qilib oladi (parol bilan) yoki
     admin/menejer majburiy yopadi.
  5. Rejim va kunlik kesim vaqti mehmonxona sozlamalarida (branches.settings).
"""
import logging
from bisect import bisect_left
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.hotel_admins import admin_serves_branch
from app.core.config import settings as app_settings
from app.core.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from app.infrastructure.auth.password import verify_password
from app.infrastructure.database.models.expense import Expense
from app.infrastructure.database.models.income import KIND_INCOME, Income
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.shift import ShiftSession
from app.infrastructure.database.models.shop import ShopSalePayment
from app.infrastructure.database.models.user import User

logger = logging.getLogger(__name__)

# branches.settings JSONB ichidagi kalit va standart qiymatlar
SHIFT_SETTINGS_KEY = "shift"
# day_close_required — kunlik kassa kesimi MAJBURIYmi:
#   True  — kesim vaqti kelgach kassa topshirilmaguncha ishlab bo'lmaydi
#   False — faqat eslatiladi, xodim ishlashda davom etaveradi
# Standart True: mavjud mehmonxonalarda xatti-harakat o'zgarmasin.
# handover_approval — "Kassani topshirishda admin/menejer tasdiqlasin":
#   False — oddiy oqim (keyingi xodim parol bilan qabul qiladi) o'zgarmaydi
#   True  — topshirilgan kassa TASDIQ kutadi; faqat admin/menejer
#           tasdiqlagach sessiya yopiladi va yangi kassa 0 dan ochiladi
# handover_scope — KASSANI TOPSHIRISH TARTIBI (xodim nimani topshira oladi):
#   "free"        — erkin (avvalgidek): xodim qaysi kesimgacha topshirishni
#                   o'zi tanlaydi va bugungi (kesimdan keyingi) pulni ham
#                   topshira oladi
#   "closed_days" — faqat kunlik kesim yopgan kunlar, hammasi BIRGA; bugungi
#                   tushum keyingi kesimdan keyingina topshiriladi. Smena
#                   tugallanganda ham sessiya kesim momentida yopiladi
#   "prev_shifts" — faqat OLDINGI SMENALARdan qolgan pul (sessiyaning
#                   boshlang'ich kassasi); xodimning o'z smenasidagi tushum
#                   topshirilmaydi — smena tugagach keyingi xodimga o'tadi
#                   va uni o'sha topshiradi. Kunlik kesim majburiyati bu
#                   rejimda qo'llanmaydi
# handover_closed_days — eski (ikki holatli) ko'rinish: `handover_scope ==
#   "closed_days"`. Eski klientlar uchun javobda qoladi va ulardan qabul
#   qilinadi.
HANDOVER_SCOPES = ("free", "closed_days", "prev_shifts")
SHIFT_DEFAULTS = {
    "mode": "simple",
    "day_close": "00:00",
    "day_close_required": True,
    "handover_approval": False,
    "handover_scope": "free",
    "handover_closed_days": False,
}


def handover_scope_of(settings: dict | None) -> str:
    """Sozlamadagi topshirish tartibi. `handover_scope` yo'q bo'lsa (eski
    yozuv) — eski bayroqdan: `handover_closed_days` → "closed_days"."""
    raw = settings or {}
    scope = raw.get("handover_scope")
    if scope in HANDOVER_SCOPES:
        return scope
    return "closed_days" if raw.get("handover_closed_days") is True else "free"


def resolve_shift_settings(hotel_settings: dict | None) -> dict:
    """Mehmonxona sozlamalaridan smena rejimini o'qiydi (standartlar bilan)."""
    raw = (hotel_settings or {}).get(SHIFT_SETTINGS_KEY) or {}
    mode = raw.get("mode")
    day_close = raw.get("day_close")
    required = raw.get("day_close_required")
    approval = raw.get("handover_approval")
    scope = handover_scope_of(raw)
    return {
        "mode": mode if mode in ("simple", "cash") else SHIFT_DEFAULTS["mode"],
        "day_close": day_close if isinstance(day_close, str) and len(day_close) == 5 else SHIFT_DEFAULTS["day_close"],
        "day_close_required": (
            required if isinstance(required, bool) else SHIFT_DEFAULTS["day_close_required"]
        ),
        "handover_approval": (
            approval if isinstance(approval, bool) else SHIFT_DEFAULTS["handover_approval"]
        ),
        "handover_scope": scope,
        "handover_closed_days": scope == "closed_days",
    }


def pick_open_session(sessions, *, active_only: bool = False):
    """Xodimning "joriy" sessiyasini tanlaydi: faol ustun, teng holatda eng yangi.

    Bu qoida ATAYLAB bitta joyda turadi. Ilgari u ikki marta — kassa holatini
    ko'rsatishda va topshirish summasini hisoblashda — alohida yozilgan edi va
    ikkalasi boshqa-boshqa sessiyani tanlashi mumkin edi: ekranda boshlang'ich
    kassa bir sessiyadan, topshiriladigan summa esa boshqasidan olinib,
    xodimning tushumi yo'qolgandek ko'rinardi.

    `active_only` — faqat ishlayotgan sessiya kerak bo'lgan joylar uchun
    (topshirilgan smenani qayta yopib bo'lmaydi).
    """
    active = [s for s in sessions if s.status == "ACTIVE"]
    pool = active if (active or active_only) else [
        s for s in sessions if s.status == "PENDING_HANDOVER"
    ]
    return max(pool, key=lambda s: s.started_at) if pool else None


def _dec(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v or 0))


def _method_key(method: str | None) -> str:
    """To'lov usuli kodi — bir xil shaklda.

    Bazada eski/kichik harfli yozuvlar bo'lishi mumkin (CARD, CREDIT_CARD,
    MOBILE_PAYMENT...). Hisobotlar bilan bir xil qoida: katta harfga
    keltiriladi, bo'sh qiymat UNKNOWN bo'ladi.
    """
    return (method or "").upper() or "UNKNOWN"


def _method_rows(values: dict[str, dict[str, Decimal]]) -> list[dict]:
    """Usul bo'yicha yig'ilgan summalarni javob qatorlariga aylantiradi.

    Tartib BARQAROR: CASH doim birinchi, keyin tushum bo'yicha kamayish —
    aks holda sessiyalar orasida qatorlar joyi sakrab, ekranda "qayta
    yozilayotgandek" ko'rinardi.
    """
    rows = [
        {
            "method": method,
            "payments": float(v["payments"]),
            "shop": float(v["shop"]),
            "expenses": float(v["expenses"]),
            # Boshqa kirimlar (Moliya → Kirim-chiqim) — tushumdan alohida
            "incomes": float(v.get("incomes", 0)),
            # Tushum = bron to'lovlari + do'kon savdosi (xarajat alohida)
            "income": float(v["payments"] + v["shop"]),
        }
        for method, v in values.items()
    ]
    rows.sort(key=lambda r: (r["method"] != "CASH", -r["income"], r["method"]))
    return rows


#: Smena yakunida kassadagi pul qayerga ketgani:
#:   HANDOVER    — keyingi xodim qabul qildi (summa uning boshlang'ich kassasi)
#:   PENDING     — topshirildi, qabul qilinishi kutilmoqda
#:   CASH_OUT    — kassa topshirildi (kunlik kesim): pul zanjirdan chiqdi,
#:                 xodimning keyingi sessiyasi 0 dan boshlandi
#:   FORCE_TAKEN — majburiy yopildi va pulni rahbar oldi (qabul qilinmaydi)
HANDOVER_KINDS = ("HANDOVER", "PENDING", "CASH_OUT", "FORCE_TAKEN")


def handover_kind(s) -> str:
    """Yopilgan/topshirilgan sessiyadagi pul qayerga ketgani."""
    if s.status == "PENDING_HANDOVER":
        return "PENDING"
    if s.accepted_by:
        return "HANDOVER"
    if s.force_closed:
        return "FORCE_TAKEN"
    return "CASH_OUT"


def kept_in_drawer(s) -> bool:
    """Smena tugallanishida KUNLIK KESIMDA yopilgan qism ("faqat yopilgan
    kunlar" rejimi): pul sanalmagan va kassadan chiqmagan — kesim momentidagi
    kassa (`carried_cash`) butunligicha keyingi sessiyaga o'tgan.

    Belgisi: kesim bo'yicha yopilgan (`handed_at`), lekin sanalgan summa yo'q.
    Kesim bo'yicha kassa TOPSHIRILGANDA sanalgan summa doim yoziladi."""
    return s.status == "CLOSED" and s.handed_at is not None and s.counted_cash is None


def prev_shift_cash(s) -> bool:
    """"Faqat oldingi smenalar" rejimida topshirilgan kassa: xodim oldingi
    smenalardan qolgan pulni (boshlang'ich kassani) topshirgan, o'z
    smenasidagi tushum esa davom etayotgan sessiyada qolgan.

    Bunday sessiya aynan o'zi BOSHLANGAN momentda yopiladi (`ended_at` =
    `started_at`): unda faqat qabul qilingan pul bor. Kunlik kesim momenti
    esa doim sessiya boshlanishidan keyin keladi — ikkalasi adashmaydi."""
    return (
        s.handed_at is not None
        and s.counted_cash is not None
        and s.started_at is not None
        and s.ended_at == s.started_at
    )


def local_day_bounds(day_from: date | None, day_to: date | None) -> tuple[datetime | None, datetime | None]:
    """Mahalliy kunlar chegarasi UTC da (APP_TZ_OFFSET_MINUTES)."""
    offset = timedelta(minutes=app_settings.APP_TZ_OFFSET_MINUTES)
    start = (
        datetime.combine(day_from, time.min, tzinfo=timezone.utc) - offset
        if day_from
        else None
    )
    end = (
        datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=timezone.utc) - offset
        if day_to
        else None
    )
    return start, end


# ---------------------------------------------------------------- kunlik kesim
#
# Kassani KUNLIK KESIM bo'yicha topshirish. Sessiya bir necha kun ochiq
# tursa, uning oynasiga bir necha kesim momenti tushadi (masalan har kuni
# 00:05). Ular sessiyani "kesim kunlari"ga bo'ladi:
#
#     boshlanish ──▶ 1-kesim ──▶ 2-kesim ──▶ hozir
#        1-kun         2-kun      kesimdan keyin (hali tugamagan kun)
#
# Xodim qaysi kesimgacha topshirishini tanlaydi — KETMA-KET: tanlangan
# kesimgacha bo'lgan barcha kunlar bitta topshirish bo'ladi (eng eskisidan
# boshlab). Sessiya o'sha kesim momentida yopiladi, kesimdan keyingi tushum
# esa shu momentdan boshlanadigan yangi sessiyada qoladi. Kesim tanlanmasa —
# avvalgidek, hozirgacha bo'lgan hamma pul topshiriladi.

#: Bir sessiyada ko'rsatiladigan kesimlar soni chegarasi (eng oxirgilari).
#: Undan eski kunlar birinchi variant ichiga qo'shilib ketadi — topshirish
#: ketma-ket bo'lgani uchun hech narsa yo'qolmaydi.
MAX_CUT_OPTIONS = 62

#: Yopilgan qism va davom etayotgan sessiya chegarasi ustma-ust tushmasligi
#: uchun: yangi sessiya kesimdan bir mikrosekund keyin boshlanadi. Aks holda
#: aynan kesim momentidagi to'lov ikkala sessiyada ham sanalardi.
_CUT_GAP = timedelta(microseconds=1)


def _tz_offset() -> timedelta:
    return timedelta(minutes=app_settings.APP_TZ_OFFSET_MINUTES)


def _as_utc(moment: datetime) -> datetime:
    """Vaqt zonasi yo'q qiymat UTC deb olinadi (baza UTC da saqlaydi)."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_day_close(value: str | None) -> time:
    """`HH:MM` → vaqt. Buzuq qiymat — standart (00:00)."""
    try:
        hours, minutes = (value or "").split(":")
        return time(int(hours), int(minutes))
    except (ValueError, TypeError):
        return time(0, 0)


def cut_boundaries(
    started_at: datetime | None, now: datetime, day_close: str | None
) -> list[datetime]:
    """Sessiya oynasiga tushgan kunlik kesim momentlari (UTC), eskidan yangiga.

    Kesim — mehmonxonaning MAHALLIY vaqti bo'yicha har kuni `day_close` da
    (APP_TZ_OFFSET_MINUTES). Faqat sessiya boshlanganidan KEYIN kelgan va
    allaqachon o'tgan kesimlar qaytadi: `started_at < kesim <= now`.
    """
    if not started_at:
        return []
    offset = _tz_offset()
    at = parse_day_close(day_close)
    # Mahalliy "devor soati" — hisob qulay bo'lishi uchun UTC belgisi bilan
    local_start = _as_utc(started_at) + offset
    local_now = _as_utc(now) + offset
    candidate = datetime.combine(local_start.date(), at, tzinfo=timezone.utc)
    if candidate <= local_start:
        candidate += timedelta(days=1)
    result: list[datetime] = []
    while candidate <= local_now:
        result.append(candidate - offset)
        candidate += timedelta(days=1)
    return result


def next_cut_boundary(now: datetime, day_close: str | None) -> datetime:
    """Hozirdan KEYINGI birinchi kunlik kesim momenti (UTC).

    "Faqat yopilgan kunlar" rejimida bugungi tushum shu momentdan keyin
    topshiriladi — xodimga aynan qachonligi ko'rsatiladi."""
    offset = _tz_offset()
    local_now = _as_utc(now) + offset
    candidate = datetime.combine(
        local_now.date(), parse_day_close(day_close), tzinfo=timezone.utc
    )
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate - offset


def cut_business_day(boundary: datetime) -> date:
    """Kesim momenti YOPGAN ish kuni (mahalliy sana).

    Tungi kesim (00:05) KECHAGI kunni yopadi, kechki kesim (23:00) esa shu
    kunning o'zini. Chegara — tush: kesim 12:00 gacha bo'lsa avvalgi kun.
    """
    local = _as_utc(boundary) + _tz_offset()
    if local.time() <= time(12, 0):
        return (local - timedelta(days=1)).date()
    return local.date()


def _new_method_bucket() -> dict[str, Decimal]:
    return {
        "payments": Decimal("0"),
        "shop": Decimal("0"),
        "expenses": Decimal("0"),
        # Boshqa kirimlar (incomes) — naqd qismi kassaga qo'shiladi
        "incomes": Decimal("0"),
    }


def _cash_net(methods: dict[str, dict[str, Decimal]]) -> Decimal:
    """Naqd pulning sof harakati: tushum (to'lov + do'kon) + boshqa kirim − xarajat."""
    cash = methods.get("CASH")
    if not cash:
        return Decimal("0")
    return cash["payments"] + cash["shop"] + cash["incomes"] - cash["expenses"]


def plan_cuts(
    opening: Decimal,
    boundaries: list[datetime],
    rows: list[tuple[str, str | None, Decimal, datetime]],
    started_at: datetime,
) -> list[dict]:
    """Har bir kesim uchun: shu kesimgacha topshirilsa nima bo'ladi.

    `rows` — sessiya oynasidagi pul harakatlari: (tur, usul, summa, vaqt),
    tur — "payments" | "shop" | "expenses" | "incomes". Hisob bazasiz, sof
    funksiya.

    Har kesim uchun:
      expected — kesim momentida kassada bo'lishi kerak bo'lgan pul
                 (boshlang'ich + kesimgacha naqd tushum va kirim − naqd xarajat);
      carried  — kassada QOLADIGAN qism. Kesimdan keyin naqd xarajat
                 tushumdan ko'p bo'lsa, u o'sha kunlarning pulidan
                 to'langan — bu pul jismonan kassada yo'q, uni topshirib
                 bo'lmaydi. U yangi sessiyaning boshlang'ich kassasi bo'ladi
                 (o'sha xarajatlar ham yangi sessiyada), kamomad yozilmaydi;
      due      — topshiriladigan summa: expected − carried.

    Aynan kesim momentidagi harakat AVVALGI kunga tegishli (yopilgan qism
    `<= kesim` bilan hisoblanadi, yangi sessiya esa bir mikrosekund keyin
    boshlanadi).
    """
    if not boundaries:
        return []
    segments: list[dict[str, dict[str, Decimal]]] = [
        {} for _ in range(len(boundaries) + 1)
    ]
    for kind, method, amount, at in rows:
        index = bisect_left(boundaries, _as_utc(at))
        key = _method_key(method)
        bucket = segments[index].get(key)
        if bucket is None:
            bucket = _new_method_bucket()
            segments[index][key] = bucket
        bucket[kind] += _dec(amount)

    nets = [_cash_net(segment) for segment in segments]
    total_net = sum(nets, Decimal("0"))

    plans: list[dict] = []
    cumulative: dict[str, dict[str, Decimal]] = {}
    net_so_far = Decimal("0")
    for index, boundary in enumerate(boundaries):
        for key, values in segments[index].items():
            bucket = cumulative.get(key)
            if bucket is None:
                bucket = _new_method_bucket()
                cumulative[key] = bucket
            for field, value in values.items():
                bucket[field] += value
        net_so_far += nets[index]
        expected = opening + net_so_far
        after_net = total_net - net_so_far
        carried = min(max(-after_net, Decimal("0")), max(expected, Decimal("0")))
        cash = cumulative.get("CASH") or _new_method_bucket()
        plans.append(
            {
                "cut_at": boundary,
                "from_at": started_at if index == 0 else boundaries[index - 1],
                "day": cut_business_day(boundary),
                "day_cash": nets[index],
                "opening_cash": opening,
                "payments_cash": cash["payments"],
                "shop_cash": cash["shop"],
                "expenses_cash": cash["expenses"],
                "incomes_cash": cash["incomes"],
                "expected_cash": expected,
                "after_cash": after_net,
                "carried_cash": carried,
                "due_cash": expected - carried,
                # Nusxa: keyingi kesimlar shu lug'atni to'ldirishda davom etadi
                "methods": {key: dict(values) for key, values in cumulative.items()},
            }
        )
    return plans


class ShiftService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ------------------------------------------------------------------ util

    async def _get_hotel(self, hotel_id: UUID) -> Hotel:
        """Smena sozlamalari egasi — joriy filial (branch_settings)."""
        from app.application.services.branch_settings import settings_owner

        hotel = await settings_owner(self.session, hotel_id)
        if not hotel:
            raise NotFoundException("Hotel not found", "HOTEL_NOT_FOUND")
        return hotel

    async def get_settings(self, hotel_id: UUID) -> dict:
        hotel = await self._get_hotel(hotel_id)
        return resolve_shift_settings(hotel.settings)

    async def save_settings(
        self,
        hotel_id: UUID,
        mode: str,
        day_close: str,
        day_close_required: bool = True,
        handover_approval: bool | None = None,
        handover_closed_days: bool | None = None,
        handover_scope: str | None = None,
    ) -> dict:
        hotel = await self._get_hotel(hotel_id)
        # JSONB YANGI dict bilan almashtiriladi — SQLAlchemy o'zgarishni sezishi uchun
        current = resolve_shift_settings(hotel.settings)
        # Topshirish tartibi. Yangi klient `handover_scope` yuboradi. Eski
        # klient faqat ikki holatli bayroqni biladi: yoqsa — "yopilgan
        # kunlar"; o'chirsa — faqat shu rejimni o'chiradi (u bilmaydigan
        # "oldingi smenalar" rejimi boshqa sozlamani saqlaganda yo'qolmasin).
        # Hech biri yuborilmasa — saqlangan qiymat o'zgarmaydi.
        scope = current["handover_scope"]
        if handover_scope in HANDOVER_SCOPES:
            scope = handover_scope
        elif handover_closed_days is True:
            scope = "closed_days"
        elif handover_closed_days is False and scope == "closed_days":
            scope = "free"
        new_settings = dict(hotel.settings or {})
        new_settings[SHIFT_SETTINGS_KEY] = {
            "mode": mode,
            "day_close": day_close,
            "day_close_required": day_close_required,
            # Eski klient yubormasa — saqlangan qiymat o'zgarmaydi
            "handover_approval": (
                handover_approval
                if handover_approval is not None
                else current["handover_approval"]
            ),
            "handover_scope": scope,
            "handover_closed_days": scope == "closed_days",
        }
        hotel.settings = new_settings
        await self.session.flush()
        return resolve_shift_settings(new_settings)

    def _serialize(self, s: ShiftSession, user: User | None = None, include_cash: bool = False) -> dict:
        """Sessiyani frontend uchun tayyorlaydi.

        include_cash=False bo'lsa kutilgan summa YASHIRILADI — "ko'r sanash"
        qoidasi: xodim avval haqiqiy pulni kiritishi kerak.
        """
        data = {
            "id": str(s.id),
            "user_id": str(s.user_id),
            "user_name": f"{user.first_name} {user.last_name}" if user else None,
            "status": s.status,
            "started_at": s.started_at.isoformat() if s.started_at else None,
            "ended_at": s.ended_at.isoformat() if s.ended_at else None,
            "opening_cash": float(s.opening_cash or 0),
            "continue_after_end": s.continue_after_end,
            "force_closed": s.force_closed,
            # Tasdiq rejimida kassa topshirilgan sessiya: "close_cash"
            # (smena tugallash tasdiqsiz — None)
            "pending_approval": s.pending_approval,
            # Kunlik kesim bo'yicha topshirilgan: pul haqiqatda topshirilgan
            # vaqt (sessiya `ended_at` da — kesim momentida yopilgan)
            "handed_at": s.handed_at.isoformat() if s.handed_at else None,
            # Smena tugallanishida kunlik kesimda yopilgan qism: pul
            # sanalmagan, kassada qolib keyingi sessiyaga o'tgan
            "kept_in_drawer": kept_in_drawer(s),
            # "Faqat oldingi smenalar" rejimida topshirilgan: oldingi
            # smenalardan qolgan pul; xodimning o'z tushumi keyingi sessiyada
            "prev_shift_cash": prev_shift_cash(s),
            "notes": s.notes,
        }
        if include_cash:
            # Kesim bo'yicha topshirishda kassada qoldirilgan summa
            data["carried_cash"] = (
                float(s.carried_cash) if s.carried_cash is not None else None
            )
            data["expected_cash"] = float(s.expected_cash) if s.expected_cash is not None else None
            data["counted_cash"] = float(s.counted_cash) if s.counted_cash is not None else None
            data["cash_diff"] = float(s.cash_diff) if s.cash_diff is not None else None
            # Tuzatishlar tarixi — tahrirlangani va avvalgi qiymatlar ko'rinadi
            data["corrections"] = s.corrections or []
        return data

    async def _open_sessions(self, hotel_id: UUID, branch_id: UUID | None) -> list[tuple[ShiftSession, User]]:
        """Filialdagi (yo'q bo'lsa mehmonxonadagi) yopilmagan sessiyalar."""
        stmt = (
            select(ShiftSession, User)
            .join(User, User.id == ShiftSession.user_id)
            .where(
                ShiftSession.hotel_id == hotel_id,
                ShiftSession.status.in_(["ACTIVE", "PENDING_HANDOVER"]),
            )
        )
        if branch_id:
            stmt = stmt.where(
                (ShiftSession.branch_id == branch_id) | (ShiftSession.branch_id.is_(None))
            )
        result = await self.session.execute(stmt.order_by(ShiftSession.started_at))
        return [(row[0], row[1]) for row in result.all()]

    # ------------------------------------------------------------------ state

    async def get_state(self, hotel_id: UUID, current: dict) -> dict:
        """Joriy foydalanuvchi uchun to'liq smena holati (frontend guard uchun)."""
        settings = await self.get_settings(hotel_id)
        state: dict = {
            **settings,
            "my_session": None,
            "blocking_session": None,
            "accepted_session": None,
        }
        if handover_scope_of(settings) == "prev_shifts":
            # "Faqat oldingi smenalar": xodim o'z smenasidagi pulni topshira
            # olmaydi, shuning uchun kunlik kesimda "kassani topshirmaguncha
            # ishlab bo'lmaydi" talabi bajarib bo'lmaydigan bo'lardi. Holatda
            # majburiyat O'CHIQ ko'rinadi (sozlamaning o'zi saqlanib qoladi) —
            # eski klient ham xodimni kesimda bloklab qo'ymaydi.
            state["day_close_required"] = False
        if settings["mode"] != "cash":
            return state

        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        branch_id = current.get("branch_id")
        branch_uuid = UUID(branch_id) if isinstance(branch_id, str) else branch_id

        sessions = await self._open_sessions(hotel_id, branch_uuid)
        users = {s.id: u for s, u in sessions}
        # Kassa holatini ko'rsatishda va topshirish summasini hisoblashda
        # AYNAN bir sessiya tanlanishi shart — shuning uchun qoida umumiy.
        my_obj = pick_open_session([s for s, _ in sessions if s.user_id == user_id])
        for s, u in sessions:
            if s.user_id == user_id:
                continue
            if state["blocking_session"] is None:
                # Boshqa xodimning yopilmagan sessiyasi — qattiq blok manbai
                blocked = self._serialize(s, u)
                # Topshirilayotgan smenada sanab topshirilgan summa qabul
                # qiluvchiga ko'rsatiladi — u qancha pul olayotganini bilishi
                # va sanab tekshirishi kerak (bu uning boshlang'ich kassasi)
                if s.status == "PENDING_HANDOVER" and s.counted_cash is not None:
                    blocked["counted_cash"] = float(s.counted_cash)
                state["blocking_session"] = blocked

        if my_obj is not None:
            state["my_session"] = self._serialize(my_obj, users.get(my_obj.id))

        # Men QABUL QILIB OLGAN avvalgi smena — joriy sessiyam davomida
        # hisobot sifatida ko'rsatiladi (summalar avvalgi xodim hisobida).
        if my_obj is not None:
            stmt = (
                select(ShiftSession, User)
                .join(User, User.id == ShiftSession.user_id)
                .where(
                    ShiftSession.hotel_id == hotel_id,
                    ShiftSession.accepted_by == user_id,
                    ShiftSession.status == "CLOSED",
                    # Faqat joriy sessiyam ochilishi bilan qabul qilingani
                    ShiftSession.accepted_at >= my_obj.started_at - timedelta(minutes=2),
                )
                .order_by(ShiftSession.accepted_at.desc())
                .limit(1)
            )
            row = (await self.session.execute(stmt)).first()
            if row:
                prev = self._serialize(row[0], row[1], include_cash=True)
                prev["accepted_at"] = (
                    row[0].accepted_at.isoformat() if row[0].accepted_at else None
                )
                state["accepted_session"] = prev
        return state

    # ------------------------------------------------------------------ actions

    async def open_session(
        self, hotel_id: UUID, current: dict, opening_cash: float = 0
    ) -> dict:
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        branch_id = current.get("branch_id")
        branch_uuid = UUID(branch_id) if isinstance(branch_id, str) else branch_id

        sessions = await self._open_sessions(hotel_id, branch_uuid)
        for s, u in sessions:
            if s.user_id == user_id:
                raise ConflictException("Sizda ochiq smena bor", "SHIFT_ALREADY_OPEN")
            raise ConflictException(
                f"{u.first_name} {u.last_name} smenasi hali yopilmagan — "
                "qabul qilib oling yoki menejerga murojaat qiling",
                "SHIFT_BLOCKED",
            )

        s = ShiftSession(
            hotel_id=hotel_id,
            branch_id=branch_uuid,
            user_id=user_id,
            status="ACTIVE",
            started_at=datetime.now(timezone.utc),
            opening_cash=_dec(opening_cash),
        )
        self.session.add(s)
        await self.session.flush()
        return self._serialize(s)

    async def _my_active(self, hotel_id: UUID, user_id: UUID) -> ShiftSession:
        """Xodimning faol sessiyasi — HAR DOIM eng oxirgisi.

        Tartib berilmasa baza istalgan qatorni qaytarishi mumkin edi. Xodimda
        (nosozlik tufayli) ikkita faol sessiya paydo bo'lsa, kassa ekrani bir
        sessiyani, topshirish summasi esa boshqasini ko'rsatardi: boshlang'ich
        to'g'ri, topshiriladigan summa esa bir sessiya orqadagi qiymat bo'lib
        qolardi. Eng yangisini tanlash ikkala hisobni bitta sessiyaga bog'laydi.
        """
        stmt = (
            select(ShiftSession)
            .where(
                ShiftSession.hotel_id == hotel_id,
                ShiftSession.user_id == user_id,
                ShiftSession.status == "ACTIVE",
            )
            .order_by(ShiftSession.started_at.desc())
        )
        result = await self.session.execute(stmt)
        s = result.scalars().first()
        if not s:
            raise NotFoundException("Ochiq smena topilmadi", "SHIFT_NOT_FOUND")
        return s

    async def continue_shift(self, hotel_id: UUID, current: dict) -> dict:
        """Keyingi xodim kelmadi — ish vaqti tugasa ham davom etish."""
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        s = await self._my_active(hotel_id, user_id)
        s.continue_after_end = True
        await self.session.flush()
        return self._serialize(s)

    async def cash_breakdown(self, s: ShiftSession) -> dict:
        """Sessiya kassasi tarkibi + to'lov usullari bo'yicha tushum.

        Naqd qism — kassa balansi: boshlang'ich + naqd tushumlar + naqd
        boshqa kirimlar − naqd chiqimlar. Faqat SESSIYA EGASI bajargan amallar hisoblanadi
        (created_by) — har kim o'z pullariga javob beradi.

        `methods` — shu sessiya oynasida qabul qilingan to'lovlar USUL
        bo'yicha (naqd ham, naqdsiz ham). Naqdsiz pul kassaga kirmaydi va
        smenadan smenaga o'tmaydi: u shunchaki shu sessiyaning ko'rsatkichi,
        shuning uchun har yangi sessiyada tabiiy ravishda 0 dan boshlanadi —
        xuddi naqd kassadagi kabi.
        """
        start = s.started_at
        end = s.ended_at or datetime.now(timezone.utc)

        methods: dict[str, dict[str, Decimal]] = {}

        def bucket(method: str | None) -> dict[str, Decimal]:
            key = _method_key(method)
            row = methods.get(key)
            if row is None:
                row = _new_method_bucket()
                methods[key] = row
            return row

        # Bron to'lovlari — usul bo'yicha guruhlangan
        pay = await self.session.execute(
            select(
                Payment.payment_method,
                func.coalesce(func.sum(Payment.amount), 0),
            )
            .where(
                Payment.hotel_id == s.hotel_id,
                Payment.created_by == s.user_id,
                Payment.created_at >= start,
                Payment.created_at <= end,
            )
            .group_by(Payment.payment_method)
        )
        for method, total in pay.all():
            bucket(method)["payments"] += _dec(total)

        # Do'kon to'lovlari — sessiya egasi QABUL QILGAN, sessiya oynasidagi
        # har to'lov (qisman ham). Bo'lib to'lashda har bo'lak alohida qator;
        # kassaga faqat NAQD bo'laklar tushadi
        shop = await self.session.execute(
            select(
                ShopSalePayment.payment_method,
                func.coalesce(func.sum(ShopSalePayment.amount), 0),
            )
            .where(
                ShopSalePayment.hotel_id == s.hotel_id,
                ShopSalePayment.created_by == s.user_id,
                ShopSalePayment.paid_at >= start,
                ShopSalePayment.paid_at <= end,
            )
            .group_by(ShopSalePayment.payment_method)
        )
        for method, total in shop.all():
            bucket(method)["shop"] += _dec(total)

        # Xarajatlar — usul bo'yicha (kassadan faqat NAQD qismi chiqadi)
        exp = await self.session.execute(
            select(
                Expense.payment_method,
                func.coalesce(func.sum(Expense.amount), 0),
            )
            .where(
                Expense.hotel_id == s.hotel_id,
                Expense.created_by == s.user_id,
                Expense.created_at >= start,
                Expense.created_at <= end,
            )
            .group_by(Expense.payment_method)
        )
        for method, total in exp.all():
            bucket(method)["expenses"] += _dec(total)

        # Boshqa kirimlar (Moliya → Kirim-chiqim) — kassaga faqat NAQD qismi
        # qo'shiladi. "Qoldiqni belgilash" yozuvlari pul harakati emas.
        inc = await self.session.execute(
            select(
                Income.payment_method,
                func.coalesce(func.sum(Income.amount), 0),
            )
            .where(
                Income.hotel_id == s.hotel_id,
                Income.created_by == s.user_id,
                Income.kind == KIND_INCOME,
                Income.created_at >= start,
                Income.created_at <= end,
            )
            .group_by(Income.payment_method)
        )
        for method, total in inc.all():
            bucket(method)["incomes"] += _dec(total)

        cash = methods.get("CASH") or _new_method_bucket()
        opening = _dec(s.opening_cash)
        return {
            "opening_cash": opening,
            "payments_cash": cash["payments"],
            "shop_cash": cash["shop"],
            "expenses_cash": cash["expenses"],
            "incomes_cash": cash["incomes"],
            "expected_cash": opening + _cash_net(methods),
            "methods": _method_rows(methods),
            "non_cash_income": float(
                sum(
                    v["payments"] + v["shop"]
                    for method, v in methods.items()
                    if method != "CASH"
                )
            ),
        }

    async def methods_for_sessions(
        self, sessions: list[ShiftSession]
    ) -> dict[UUID, list[dict]]:
        """Bir necha sessiya uchun to'lov usullari tarkibi — 4 so'rovda.

        Tarix sahifasi yuzlab sessiyani ko'rsatadi; har biri uchun alohida
        guruhlash so'rovi yuborilsa yuzlab marta baza chaqirilardi. Qatorlar
        bir marta olinadi va sessiya oynasiga (xodim + vaqt) Python'da
        taqsimlanadi. Faqat shu sessiyalarga tegishli qatorlar qaytadi.
        """
        result: dict[UUID, list[dict]] = {}
        if not sessions:
            return result

        now = datetime.now(timezone.utc)
        by_user: dict[UUID, list[ShiftSession]] = {}
        for s in sessions:
            by_user.setdefault(s.user_id, []).append(s)
        starts = [s.started_at for s in sessions if s.started_at]
        if not starts:
            return result
        window_start = min(starts)
        window_end = max(s.ended_at or now for s in sessions)
        user_ids = list(by_user)

        collected: dict[UUID, dict[str, dict[str, Decimal]]] = {}

        def bucket(user_id: UUID, at: datetime, method: str | None) -> dict[str, Decimal] | None:
            for s in by_user.get(user_id, ()):
                if s.started_at and s.started_at <= at <= (s.ended_at or now):
                    session_methods = collected.setdefault(s.id, {})
                    key = _method_key(method)
                    row = session_methods.get(key)
                    if row is None:
                        row = _new_method_bucket()
                        session_methods[key] = row
                    return row
            return None

        hotel_id = sessions[0].hotel_id
        pay = await self.session.execute(
            select(
                Payment.created_by,
                Payment.payment_method,
                Payment.amount,
                Payment.created_at,
            ).where(
                Payment.hotel_id == hotel_id,
                Payment.created_by.in_(user_ids),
                Payment.created_at >= window_start,
                Payment.created_at <= window_end,
            )
        )
        for user_id, method, amount, at in pay.all():
            row = bucket(user_id, at, method)
            if row is not None:
                row["payments"] += _dec(amount)

        shop = await self.session.execute(
            select(
                ShopSalePayment.created_by,
                ShopSalePayment.payment_method,
                ShopSalePayment.amount,
                ShopSalePayment.paid_at,
            ).where(
                ShopSalePayment.hotel_id == hotel_id,
                ShopSalePayment.created_by.in_(user_ids),
                ShopSalePayment.paid_at >= window_start,
                ShopSalePayment.paid_at <= window_end,
            )
        )
        for user_id, method, amount, at in shop.all():
            row = bucket(user_id, at, method)
            if row is not None:
                row["shop"] += _dec(amount)

        exp = await self.session.execute(
            select(
                Expense.created_by,
                Expense.payment_method,
                Expense.amount,
                Expense.created_at,
            ).where(
                Expense.hotel_id == hotel_id,
                Expense.created_by.in_(user_ids),
                Expense.created_at >= window_start,
                Expense.created_at <= window_end,
            )
        )
        for user_id, method, amount, at in exp.all():
            row = bucket(user_id, at, method)
            if row is not None:
                row["expenses"] += _dec(amount)

        inc = await self.session.execute(
            select(
                Income.created_by,
                Income.payment_method,
                Income.amount,
                Income.created_at,
            ).where(
                Income.hotel_id == hotel_id,
                Income.created_by.in_(user_ids),
                Income.kind == KIND_INCOME,
                Income.created_at >= window_start,
                Income.created_at <= window_end,
            )
        )
        for user_id, method, amount, at in inc.all():
            row = bucket(user_id, at, method)
            if row is not None:
                row["incomes"] += _dec(amount)

        for session_id, values in collected.items():
            result[session_id] = _method_rows(values)
        return result

    async def compute_expected_cash(self, s: ShiftSession) -> Decimal:
        return (await self.cash_breakdown(s))["expected_cash"]

    # ------------------------------------------------------------ kunlik kesim

    async def _cash_rows(
        self, s: ShiftSession, end: datetime
    ) -> list[tuple[str, str | None, Decimal, datetime]]:
        """Sessiya egasining `started_at … end` oynasidagi pul harakatlari:
        (tur, usul, summa, vaqt). `cash_breakdown` bilan AYNAN bir manba va
        bir xil shartlar — faqat guruhlanmagan, kunlarga bo'lish uchun."""
        start = s.started_at
        rows: list[tuple[str, str | None, Decimal, datetime]] = []

        pay = await self.session.execute(
            select(Payment.payment_method, Payment.amount, Payment.created_at).where(
                Payment.hotel_id == s.hotel_id,
                Payment.created_by == s.user_id,
                Payment.created_at >= start,
                Payment.created_at <= end,
            )
        )
        rows.extend(("payments", method, amount, at) for method, amount, at in pay.all())

        shop = await self.session.execute(
            select(
                ShopSalePayment.payment_method,
                ShopSalePayment.amount,
                ShopSalePayment.paid_at,
            ).where(
                ShopSalePayment.hotel_id == s.hotel_id,
                ShopSalePayment.created_by == s.user_id,
                ShopSalePayment.paid_at >= start,
                ShopSalePayment.paid_at <= end,
            )
        )
        rows.extend(("shop", method, amount, at) for method, amount, at in shop.all())

        exp = await self.session.execute(
            select(Expense.payment_method, Expense.amount, Expense.created_at).where(
                Expense.hotel_id == s.hotel_id,
                Expense.created_by == s.user_id,
                Expense.created_at >= start,
                Expense.created_at <= end,
            )
        )
        rows.extend(("expenses", method, amount, at) for method, amount, at in exp.all())

        inc = await self.session.execute(
            select(Income.payment_method, Income.amount, Income.created_at).where(
                Income.hotel_id == s.hotel_id,
                Income.created_by == s.user_id,
                Income.kind == KIND_INCOME,
                Income.created_at >= start,
                Income.created_at <= end,
            )
        )
        rows.extend(("incomes", method, amount, at) for method, amount, at in inc.all())
        return rows

    async def cut_plans(self, s: ShiftSession, day_close: str | None, now: datetime) -> list[dict]:
        """Sessiyani qaysi kunlik kesimgacha topshirish mumkinligi va har
        biri uchun summalar (`plan_cuts`). Kesim tushmagan sessiyada — bo'sh
        (baza so'rovisiz)."""
        boundaries = cut_boundaries(s.started_at, now, day_close)[-MAX_CUT_OPTIONS:]
        if not boundaries:
            return []
        rows = await self._cash_rows(s, now)
        return plan_cuts(_dec(s.opening_cash), boundaries, rows, s.started_at)

    @staticmethod
    def _serialize_cut(plan: dict) -> dict:
        """Kesim variantini frontend uchun tayyorlaydi."""
        methods = plan["methods"]
        return {
            "cut_at": plan["cut_at"].isoformat(),
            "from_at": plan["from_at"].isoformat(),
            "day": plan["day"].isoformat(),
            "day_cash": float(plan["day_cash"]),
            "opening_cash": float(plan["opening_cash"]),
            "payments_cash": float(plan["payments_cash"]),
            "shop_cash": float(plan["shop_cash"]),
            "expenses_cash": float(plan["expenses_cash"]),
            "incomes_cash": float(plan["incomes_cash"]),
            "expected_cash": float(plan["expected_cash"]),
            "after_cash": float(plan["after_cash"]),
            "carried_cash": float(plan["carried_cash"]),
            "due_cash": float(plan["due_cash"]),
            "methods": _method_rows(methods),
            "non_cash_income": float(
                sum(
                    values["payments"] + values["shop"]
                    for method, values in methods.items()
                    if method != "CASH"
                )
            ),
        }

    async def cash_overview(self, hotel_id: UUID, current: dict) -> dict:
        """Admin/menejer uchun: HOZIR kassalarda qancha pul bo'lishi kerak.

        Har ochiq (ishlayotgan yoki topshirilayotgan) sessiya — tarkibi bilan:
        boshlang'ich kassa + naqd to'lovlar + do'kon naqd savdosi − naqd
        xarajatlar (`cash_breakdown`, topshirish bilan AYNAN bir hisob).

        "Ko'r sanash" buzilmaydi: kutilgan summa sessiya EGASIGA emas,
        uni nazorat qiluvchiga ko'rsatiladi (admin yoki `shift.force_close`
        egasi — ular kassa sessiyasi ochmaydi). Oddiy rejimda kassa
        sessiyasi yo'q — bo'sh ro'yxat.
        """
        is_admin = current.get("user_type") in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        if not (is_admin or has_perm):
            raise ForbiddenException(
                "Kassalar holatini faqat administrator yoki menejer ko'radi",
                "FORBIDDEN",
            )
        settings = await self.get_settings(hotel_id)
        result: dict = {
            "mode": settings["mode"],
            "sessions": [],
            "total_expected": 0.0,
            "active_count": 0,
            "pending_count": 0,
        }
        if settings["mode"] != "cash":
            return result

        rows = await self._open_sessions(hotel_id, None)
        branch_ids = {s.branch_id for s, _ in rows if s.branch_id}
        branch_names: dict = {}
        if branch_ids:
            from app.infrastructure.database.models.branch import Branch

            for branch in (
                await self.session.execute(select(Branch).where(Branch.id.in_(branch_ids)))
            ).scalars():
                branch_names[branch.id] = branch.name

        total = Decimal("0")
        for s, u in rows:
            breakdown = await self.cash_breakdown(s)
            if s.handed_at is not None and s.expected_cash is not None:
                # Kunlik kesim bo'yicha topshirilgan (tasdiq kutmoqda):
                # topshirilishi kerak summa — kassada qoldirilgan qismsiz.
                # Sanalgan summa ham shu bilan solishtiriladi.
                breakdown["expected_cash"] = _dec(s.expected_cash)
            item = self._serialize(s, u)
            item.update(
                {key: float(value) for key, value in breakdown.items() if key != "methods"}
            )
            item["methods"] = breakdown["methods"]
            item["branch_name"] = branch_names.get(s.branch_id)
            # Topshirilayotgan smenada xodim sanab kiritgan summa ham
            item["counted_cash"] = (
                float(s.counted_cash)
                if s.status == "PENDING_HANDOVER" and s.counted_cash is not None
                else None
            )
            result["sessions"].append(item)
            total += breakdown["expected_cash"]
            if s.status == "ACTIVE":
                result["active_count"] += 1
            else:
                result["pending_count"] += 1
        result["total_expected"] = float(total)
        return result

    async def my_expected_cash(self, hotel_id: UUID, current: dict) -> dict:
        """Joriy xodimning FAOL sessiyasi uchun kassada bo'lishi kerak bo'lgan
        summa (tarkibi bilan) — topshirish dialogida ko'rsatiladi."""
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        s = await self._my_active(hotel_id, user_id)
        breakdown = await self.cash_breakdown(s)
        # Kunlik kesim bo'yicha topshirish variantlari (eskidan yangiga).
        # Sessiya oxirgi kesimdan keyin ochilgan bo'lsa — bo'sh ro'yxat va
        # dialog avvalgidek faqat "hamma pul"ni taklif qiladi.
        settings = await self.get_settings(hotel_id)
        scope = handover_scope_of(settings)
        now = datetime.now(timezone.utc)
        plans = await self.cut_plans(s, settings["day_close"], now)
        result = {
            # `methods` — ro'yxat: float() qilinmaydi, o'z holicha qaytadi
            **{k: float(v) for k, v in breakdown.items() if k != "methods"},
            "methods": breakdown["methods"],
            "cuts": [self._serialize_cut(plan) for plan in plans],
            # Topshirish tartibi (sozlama): "free" | "closed_days" | "prev_shifts"
            "handover_scope": scope,
            # "Faqat yopilgan kunlar" rejimi: tanlov yo'q — oxirgi kesimgacha
            # bo'lgan hamma kunlar birga topshiriladi; `cuts` bo'sh bo'lsa
            # hali topshiradigan narsa yo'q (bugungi kun `next_cut_at` da yopiladi)
            "closed_days_only": scope == "closed_days",
            "next_cut_at": next_cut_boundary(now, settings["day_close"]).isoformat(),
        }
        if scope == "prev_shifts":
            # "Faqat oldingi smenalar": topshiriladigani — oldingi smenalardan
            # qolgan pul (`due_cash`); 0 bo'lsa topshiradigan narsa yo'q
            plan = await self._prev_shifts_plan(s, now)
            result["prev_shifts"] = {
                **self._serialize_cut(plan),
                "received_from": await self._received_from(s),
            }
        return result

    async def _close_with_count(
        self,
        s: ShiftSession,
        counted_cash: float,
        notes: str | None,
        closed_by: UUID,
        cut: dict | None = None,
    ) -> None:
        """Sessiya kassasini yopadi: kutilgan, sanalgan va farq yoziladi.

        `cut` (`plan_cuts` varianti) berilsa — KUNLIK KESIM bo'yicha: sessiya
        hozir emas, kesim momentida yopiladi; topshirilishi kutilgan summa —
        `due_cash` (kassada qoldirilgan qism ayirilgan).
        """
        now = datetime.now(timezone.utc)
        if cut is None:
            s.ended_at = now
            expected = await self.compute_expected_cash(s)
        else:
            s.ended_at = cut["cut_at"]
            s.handed_at = now
            s.carried_cash = cut["carried_cash"]
            expected = cut["due_cash"]
        s.expected_cash = expected
        s.counted_cash = _dec(counted_cash)
        s.cash_diff = _dec(counted_cash) - expected
        s.closed_by = closed_by
        if notes:
            s.notes = notes

    async def _resolve_cut(self, s: ShiftSession, day_close: str | None, cut_at: datetime) -> dict:
        """Klient tanlagan kesim momentini tekshiradi va uning hisobini
        qaytaradi. Kesim faqat serverning o'zi hisoblagan variantlardan biri
        bo'lishi mumkin — ixtiyoriy vaqt bo'yicha kassani bo'lib bo'lmaydi."""
        wanted = _as_utc(cut_at)
        plans = await self.cut_plans(s, day_close, datetime.now(timezone.utc))
        for plan in plans:
            if abs((plan["cut_at"] - wanted).total_seconds()) < 1:
                return plan
        raise ValidationException(
            "Tanlangan kunlik kesim topilmadi — oynani yopib, qayta oching",
            "INVALID_CUT",
        )

    async def _closed_days_cut(
        self, s: ShiftSession, day_close: str | None, cut_at: datetime | None
    ) -> dict:
        """"Faqat yopilgan kunlar" rejimi: topshiriladigan yagona variant —
        OXIRGI kunlik kesim (unga qadar bo'lgan hamma kunlar birga).

        Bugungi (kesimdan keyingi) pulni ham, eski kunlarning bir qisminigina
        ham topshirib bo'lmaydi. Klient aynan shu kesimni yuborishi shart:
        eski oynada xodim boshqa davr summasini ko'rib sanagan bo'lishi
        mumkin — davrni jimgina almashtirsak, yolg'on kamomad/ortiqcha
        yozilardi."""
        plans = await self.cut_plans(s, day_close, datetime.now(timezone.utc))
        if not plans:
            raise ValidationException(
                "Hali yopilgan kun yo'q — bugungi kassa kunlik kesimdan "
                f"({day_close}) keyin topshiriladi",
                "NO_CLOSED_DAY",
            )
        latest = plans[-1]
        if cut_at is None or abs((latest["cut_at"] - _as_utc(cut_at)).total_seconds()) >= 1:
            raise ValidationException(
                "Kassa faqat yopilgan kunlar bo'yicha, hammasi birga topshiriladi "
                "— oynani yopib, qayta oching",
                "CLOSED_DAYS_ONLY",
            )
        return latest

    async def _prev_shifts_plan(self, s: ShiftSession, now: datetime) -> dict:
        """"Faqat oldingi smenalar" rejimi: oldingi smenalardan qolgan pulni
        topshirish hisobi.

        Oldingi smenalar puli — sessiya BOSHLANGAN momentda kassada bo'lgan
        pul, ya'ni boshlang'ich kassa (qabul qilingan smenaning sanalgan
        summasi). Hisob kunlik kesimdagi bilan AYNAN bir xil, faqat kesim
        momenti — sessiya boshlanishi (`plan_cuts`):
          expected — boshlang'ich kassa;
          carried  — xodimning o'z smenasidagi naqd xarajat tushumidan ko'p
                     bo'lsa, shu qism oldingi smenalar pulidan to'langan —
                     u kassada yo'q, topshirilmaydi (kamomad ham emas);
          due      — topshiriladigan summa.
        """
        rows = await self._cash_rows(s, now)
        return plan_cuts(_dec(s.opening_cash), [s.started_at], rows, s.started_at)[0]

    async def _prev_shifts_cut(self, s: ShiftSession, cut_at: datetime | None) -> dict:
        """"Faqat oldingi smenalar" rejimida topshiriladigan yagona variant.

        Klient `expected-cash` javobidagi `prev_shifts.cut_at` ni (sessiya
        boshlanishi) yuborishi shart. Kesimsiz ("hamma pul") yoki kunlik
        kesim bilan so'rov rad etiladi: eski oynada xodim boshqa summani
        ko'rib sanagan — davrni jimgina almashtirsak, yolg'on farq yozilardi.
        """
        plan = await self._prev_shifts_plan(s, datetime.now(timezone.utc))
        if plan["due_cash"] <= 0:
            raise ValidationException(
                "Oldingi smenalardan qolgan pul yo'q — o'z smenangizdagi tushum "
                "smena tugagach keyingi xodimga o'tadi",
                "NO_PREV_SHIFT_CASH",
            )
        if cut_at is None or abs((plan["cut_at"] - _as_utc(cut_at)).total_seconds()) >= 1:
            raise ValidationException(
                "Faqat oldingi smenalardan qolgan pul topshiriladi "
                "— oynani yopib, qayta oching",
                "PREV_SHIFTS_ONLY",
            )
        return plan

    async def _received_from(self, s: ShiftSession) -> dict | None:
        """Joriy sessiya kassasi kimdan qabul qilingani (sessiya ochilishi
        bilan qabul qilingan smena) — topshirish oynasida ko'rsatiladi.
        Qabul qilinmagan (0 dan ochilgan) sessiyada — yo'q."""
        row = (
            await self.session.execute(
                select(ShiftSession, User)
                .join(User, User.id == ShiftSession.user_id)
                .where(
                    ShiftSession.hotel_id == s.hotel_id,
                    ShiftSession.accepted_by == s.user_id,
                    ShiftSession.status == "CLOSED",
                    ShiftSession.accepted_at >= s.started_at - timedelta(minutes=2),
                    ShiftSession.accepted_at <= s.started_at + timedelta(minutes=2),
                )
                .order_by(ShiftSession.accepted_at.desc())
                .limit(1)
            )
        ).first()
        if not row:
            return None
        prev, user = row[0], row[1]
        return {
            "user_name": f"{user.first_name} {user.last_name}".strip(),
            "accepted_at": prev.accepted_at.isoformat() if prev.accepted_at else None,
            "counted_cash": float(prev.counted_cash) if prev.counted_cash is not None else None,
        }

    async def _close_days_at_cut(
        self, s: ShiftSession, cut: dict, closed_by: UUID
    ) -> ShiftSession:
        """Smena tugallanishida sessiyani KUNLIK KESIM momentida yopadi va
        kesimdan keyingi qism uchun davom sessiyasini qaytaradi.

        "Faqat yopilgan kunlar" rejimida sessiya kesimdan oshib o'tmaydi:
        yopilgan kunlar alohida sessiya bo'lib qoladi, bugungi (kesimdan
        keyingi) tushum esa alohida — u kassa bilan birga keyingi xodimga
        o'tadi va kunlik kesimdan keyin topshiriladi.

        Bu yerda kassadan PUL CHIQMAYDI va pul SANALMAYDI — hammasi kassada
        qoladi. Shuning uchun yopilgan qismda kutilgan/sanalgan summa
        yozilmaydi (`kept_in_drawer`), faqat kesim momentidagi kassa
        (`carried_cash`) — u davom sessiyasining boshlang'ich kassasi
        bo'ladi. Pul bir marta — davom sessiyasi yopilganda sanaladi, farq
        ham o'sha yerda; pul harakati hisobotida bu qism ko'rinmaydi.
        """
        s.ended_at = cut["cut_at"]
        s.handed_at = datetime.now(timezone.utc)
        s.carried_cash = cut["expected_cash"]
        s.expected_cash = None
        s.counted_cash = None
        s.cash_diff = None
        s.closed_by = closed_by
        s.status = "CLOSED"
        note = (
            "Smena tugallanganda kunlik kesim bo'yicha yopildi — "
            "pul kassada qoldi va keyingi sessiyaga o'tdi"
        )
        s.notes = f"{s.notes}\n{note}" if s.notes else note
        # Yopilish davom sessiyasidan OLDIN yozilishi shart ("bir xodim —
        # bitta ochiq sessiya" cheklovi bazada indeks bilan qo'riqlanadi)
        await self.session.flush()
        rest = self._continuation(s)
        await self.session.flush()
        return rest

    def _continuation(self, s: ShiftSession) -> ShiftSession:
        """Kassir ishda davom etadi — yopilgan sessiyadan keyingi yangi sessiya.

        Oddiy topshirishda u HOZIRDAN va 0 so'mdan boshlanadi. Kunlik kesim
        bo'yicha topshirishda esa KESIM MOMENTIDAN boshlanadi — kesimdan
        keyin qabul qilingan pul shu sessiyaning hisobida bo'lishi uchun —
        va kassada qoldirilgan summa uning boshlang'ich kassasi bo'ladi.
        """
        by_cut = s.handed_at is not None and s.ended_at is not None
        new_s = ShiftSession(
            hotel_id=s.hotel_id,
            branch_id=s.branch_id,
            user_id=s.user_id,
            status="ACTIVE",
            started_at=(s.ended_at + _CUT_GAP) if by_cut else datetime.now(timezone.utc),
            opening_cash=_dec(s.carried_cash) if by_cut else Decimal("0"),
            continue_after_end=s.continue_after_end,
        )
        self.session.add(new_s)
        return new_s

    async def close_cash(
        self,
        hotel_id: UUID,
        current: dict,
        counted_cash: float,
        notes: str | None = None,
        cut_at: datetime | None = None,
    ) -> dict:
        """Kassani topshirish: sessiya yopiladi, xodim ishda davom etsa yangi
        sessiya 0 dan ochiladi (kunlik kesimda ham shu ishlatiladi).

        `cut_at` — KUNLIK KESIM bo'yicha topshirish (`expected-cash`
        javobidagi `cuts[].cut_at`): faqat shu kesimgacha bo'lgan kassa
        topshiriladi, kesimdan keyingi tushum esa kesim momentidan
        boshlanadigan yangi sessiyada qoladi. Berilmasa — avvalgidek,
        hozirgacha bo'lgan hamma pul.

        Topshirish tartibi (`handover_scope` sozlamasi) cheklangan bo'lsa —
        tanlov yo'q:
          "closed_days" — `cut_at` oxirgi kesim bo'lishi shart (yopilgan
            kunlarning hammasi birga), bugungi tushum topshirilmaydi
            (`_closed_days_cut`);
          "prev_shifts" — `cut_at` sessiya boshlanishi (`expected-cash`
            javobidagi `prev_shifts.cut_at`): faqat oldingi smenalardan
            qolgan pul topshiriladi, xodimning o'z tushumi kassada qoladi
            (`_prev_shifts_cut`).

        "Kassani topshirishda admin tasdig'i" sozlamasi YOQILGAN bo'lsa —
        sessiya yopilmaydi: TASDIQ kutadi (`pending_approval="close_cash"`);
        faqat admin/menejer tasdiqlagach yopilib, yangi kassa ochiladi.
        """
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        s = await self._my_active(hotel_id, user_id)
        settings = await self.get_settings(hotel_id)
        scope = handover_scope_of(settings)
        if scope == "closed_days":
            # Faqat yopilgan kunlar: oxirgi kesimgacha, hammasi birga
            cut = await self._closed_days_cut(s, settings["day_close"], cut_at)
        elif scope == "prev_shifts":
            # Faqat oldingi smenalar: boshlang'ich kassa; sessiya o'zi
            # boshlangan momentda yopiladi, xodimning tushumi davomida qoladi
            cut = await self._prev_shifts_cut(s, cut_at)
        else:
            cut = (
                await self._resolve_cut(s, settings["day_close"], cut_at)
                if cut_at is not None
                else None
            )
        await self._close_with_count(s, counted_cash, notes, user_id, cut)

        if settings.get("handover_approval"):
            # Tasdiq rejimi: hozircha yopilmaydi — admin/menejer tasdig'i
            s.status = "PENDING_HANDOVER"
            s.pending_approval = "close_cash"
            await self.session.flush()
            await self._notify_approvers(
                s,
                "Kassa topshirildi — tasdiq kutilmoqda",
                await self._approval_body(s, user_id, counted_cash),
            )
            breakdown = await self.cash_breakdown(s)
            report = self._serialize(s, include_cash=True)
            report["methods"] = breakdown["methods"]
            report["non_cash_income"] = breakdown["non_cash_income"]
            return report

        s.status = "CLOSED"
        # Yopilish YANGI sessiyadan OLDIN yozilishi shart: "bir xodim — bitta
        # faol sessiya" cheklovi bazada indeks bilan qo'riqlanadi, SQLAlchemy
        # esa odatda qo'shishni yangilashdan oldin yuboradi.
        await self.session.flush()

        # Yangi sessiya — xodim ishlashda davom etadi: oddiy topshirishda
        # kassa 0 dan, kesim bo'yicha topshirishda kesim momentidan
        new_s = self._continuation(s)
        await self.session.flush()
        breakdown = await self.cash_breakdown(s)
        report = self._serialize(s, include_cash=True)
        # Smenada qabul qilingan to'lov turlari — yopilgan sessiya hisoboti
        report["methods"] = breakdown["methods"]
        report["non_cash_income"] = breakdown["non_cash_income"]
        report["new_session"] = self._serialize(new_s)
        return report

    async def _approval_body(self, s: ShiftSession, user_id: UUID, counted_cash: float) -> str:
        """Tasdiq so'rovining matni: kim, qancha sanadi."""
        user = await self.session.get(User, user_id)
        name = f"{user.first_name} {user.last_name}".strip() if user else "Xodim"
        period = ""
        if s.handed_at is not None and s.ended_at is not None:
            # Kunlik kesim bo'yicha: qaysi kesimgacha topshirilgani ko'rinsin
            local = _as_utc(s.ended_at) + _tz_offset()
            period = f" ({local:%d.%m %H:%M} kesimigacha)"
        return (
            f"{name}: {float(counted_cash or 0):,.0f} So'm sanaldi{period} — "
            "tasdiqlangach sessiya yopiladi"
        )

    async def _notify_approvers(self, s: ShiftSession, title: str, body: str) -> None:
        """Tasdiq kutayotgan kassa haqida admin/menejerlarga xabar (push ham).

        Oluvchilar: mehmonxona administratorlari + shu filialning
        `shift.force_close` egalari. Xato bo'lsa jarayon to'xtamaydi.
        """
        from app.application.services.notification_service import NotificationService
        from app.infrastructure.database.models.permission import (
            Permission,
            UserPermission,
        )

        try:
            rows = await self.session.execute(
                select(User.id, User.user_type, User.branch_id).where(
                    User.hotel_id == s.hotel_id,
                    User.is_deleted.is_(False),
                    User.status == "ACTIVE",
                    User.user_type.in_(("ADMIN", "SUPER_ADMIN", "EMPLOYEE")),
                    # Filiallari cheklangan administrator — faqat o'zi mas'ul
                    # filial smenasi bo'yicha
                    *(
                        (
                            or_(
                                User.user_type != "ADMIN",
                                admin_serves_branch(User, s.branch_id),
                            ),
                        )
                        if s.branch_id
                        else ()
                    ),
                )
            )
            admin_ids: set = set()
            emp_ids: set = set()
            for uid, utype, ubranch in rows.all():
                if utype != "EMPLOYEE":
                    admin_ids.add(uid)
                elif s.branch_id is None or ubranch == s.branch_id:
                    emp_ids.add(uid)
            holders: set = set()
            if emp_ids:
                hres = await self.session.execute(
                    select(UserPermission.user_id)
                    .join(Permission, Permission.id == UserPermission.permission_id)
                    .where(
                        UserPermission.user_id.in_(emp_ids),
                        Permission.code == "shift.force_close",
                        Permission.is_active.is_(True),
                    )
                )
                holders = {row[0] for row in hres.all()}
            targets = admin_ids | holders
        except Exception:
            logger.exception("Tasdiq oluvchilarni yig'ishda xato (session=%s)", s.id)
            return

        notify = NotificationService(self.session)
        for uid in targets:
            try:
                await notify.notify(
                    hotel_id=s.hotel_id,
                    user_id=uid,
                    title=title,
                    body=body,
                    entity_type="shift",
                    entity_id=s.id,
                    send_push=True,
                )
            except Exception:
                logger.exception("Tasdiq xabari yuborilmadi (user=%s)", uid)

    async def approve_handover(
        self,
        hotel_id: UUID,
        current: dict,
        session_id: UUID,
        notes: str | None = None,
    ) -> dict:
        """Admin/menejer topshirilgan kassani TASDIQLAYDI (tasdiq rejimi).

        Faqat `close_cash` bilan topshirilgan sessiya tasdiqlanadi: sessiya
        yopiladi (pul kassadan chiqadi), kassir ishda davom etgani uchun yangi
        sessiya 0 so'mdan ochiladi. Tasdiqlovchi `accepted_by` da qoladi
        (kim tasdiqlagani ko'rinadi), kassirga xabar (push) ketadi.

        Smena tugallash (`end_shift`) tasdiq talab qilmaydi — pul keyingi
        kassirga o'tadi va u paroli bilan qabul qiladi.
        """
        is_admin = current["user_type"] in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        if not (is_admin or has_perm):
            raise ForbiddenException("Tasdiqlash huquqi yo'q", "FORBIDDEN")

        s = await self.session.get(ShiftSession, session_id)
        if not s or s.hotel_id != hotel_id:
            raise NotFoundException("Sessiya topilmadi", "SHIFT_NOT_FOUND")
        if s.status != "PENDING_HANDOVER" or not s.pending_approval:
            raise ConflictException("Sessiya tasdiq kutmayapti", "SHIFT_NOT_PENDING")

        if s.pending_approval != "close_cash":
            # Eski yozuv: ilgari smena tugallanganda ham tasdiq so'ralardi
            # ("end_shift") va tasdiq sessiyani butunlay yopib, sanalgan pulni
            # hisobdan chiqarib yuborardi. Endi bunday sessiya YOPILMAYDI —
            # belgi olib tashlanadi va u oddiy topshirilgan smenaga aylanadi:
            # keyingi kassir paroli bilan qabul qiladi, pul zanjiri uzilmaydi.
            s.pending_approval = None
            await self.session.flush()
            report = self._serialize(s, include_cash=True)
            report["accepted_at"] = None
            report["new_session"] = None
            return report

        approver_id = (
            UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        )
        s.status = "CLOSED"
        s.accepted_by = approver_id
        s.accepted_at = datetime.now(timezone.utc)
        s.pending_approval = None
        note = "Kassa admin/menejer tomonidan tasdiqlandi"
        if notes:
            note += f": {notes}"
        s.notes = f"{s.notes}\n{note}" if s.notes else note
        await self.session.flush()

        # Kassir ishda davom etgan edi — yangi sessiya ochiladi: oddiy
        # topshirishda 0 dan, kesim bo'yicha topshirishda kesim momentidan
        new_s = self._continuation(s)
        await self.session.flush()

        # Kassirga xabar (push) — xatosi tasdiqni buzmaydi
        try:
            from app.application.services.notification_service import NotificationService

            await NotificationService(self.session).notify(
                hotel_id=s.hotel_id,
                user_id=s.user_id,
                title="Kassangiz tasdiqlandi",
                body="Kassa topshirilishi admin/menejer tomonidan tasdiqlandi",
                entity_type="shift",
                entity_id=s.id,
                send_push=True,
            )
        except Exception:
            logger.exception("Tasdiq xabari yuborilmadi (session=%s)", s.id)

        report = self._serialize(s, include_cash=True)
        report["accepted_at"] = s.accepted_at.isoformat() if s.accepted_at else None
        report["new_session"] = self._serialize(new_s) if new_s else None
        return report

    async def end_shift(
        self, hotel_id: UUID, current: dict, counted_cash: float, notes: str | None = None
    ) -> dict:
        """Smenani tugallash: kassa yopiladi, sessiya keyingi xodim qabul
        qilishini kutadi (PENDING_HANDOVER).

        Admin tasdig'i BU YERDA SO'RALMAYDI — "Kassani topshirishda admin
        tasdig'i" sozlamasi yoqilgan bo'lsa ham. Tasdiq faqat pul kassadan
        chiqib adminga topshirilganda kerak (`close_cash`); smena
        tugallanganda esa pul keyingi kassirga o'tadi va u o'z paroli bilan
        qabul qiladi (to'rt ko'z tamoyili). Ilgari bu yerda ham tasdiq
        so'ralar edi va tasdiqlangach sessiya butunlay yopilib, keyingi
        xodim kassani 0 dan boshlardi — sanalgan pul hisobdan chiqib ketardi.

        "Faqat yopilgan kunlar" rejimida sessiya kunlik kesimdan oshib
        o'tmaydi: kesim tushgan bo'lsa, yopilgan kunlar kesim momentida
        alohida yopiladi (`_close_days_at_cut`, javobda `closed_days`) va
        qabul kutadigan sessiya — kesimdan keyingi qism.
        """
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        s = await self._my_active(hotel_id, user_id)
        settings = await self.get_settings(hotel_id)
        closed_days: ShiftSession | None = None
        if handover_scope_of(settings) == "closed_days":
            # Faqat yopilgan kunlar: smena KUNLIK KESIMDA yopiladi. Sessiyaga
            # kesim tushgan bo'lsa, yopilgan kunlar kesim momentida alohida
            # yopiladi; topshiriladigan sessiya — kesimdan keyingi qism.
            # Kassadagi pul butunligicha keyingi xodimga o'tadi (bir marta
            # sanaladi), kassadan chiqish esa faqat kesimdan keyin bo'ladi.
            plans = await self.cut_plans(
                s, settings["day_close"], datetime.now(timezone.utc)
            )
            if plans:
                closed_days = s
                s = await self._close_days_at_cut(s, plans[-1], user_id)
        await self._close_with_count(s, counted_cash, notes, user_id)
        s.status = "PENDING_HANDOVER"
        await self.session.flush()
        breakdown = await self.cash_breakdown(s)
        report = self._serialize(s, include_cash=True)
        report["methods"] = breakdown["methods"]
        report["non_cash_income"] = breakdown["non_cash_income"]
        if closed_days is not None:
            # Kesim momentida yopilgan qism — hisobotda qaysi kunlar ekani ko'rinadi
            report["closed_days"] = self._serialize(closed_days, include_cash=True)
        return report

    async def accept_shift(self, hotel_id: UUID, current: dict, password: str) -> dict:
        """Keyingi xodim topshirilgan smenani O'Z PAROLI bilan qabul qiladi
        (to'rt ko'z tamoyili).

        Kassadagi pul JISMONAN qabul qiluvchiga o'tadi — shuning uchun avvalgi
        xodim sanab topshirgan summa (counted_cash) yangi sessiyaning
        BOSHLANG'ICH kassasi bo'ladi. Shunda keyingi topshirishda kutilgan
        summa = qabul qilingan pul + o'z tushumlari bo'lib to'g'ri chiqadi."""
        user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        user = await self.session.get(User, user_id)
        if not user or not verify_password(password, user.password_hash):
            raise UnauthorizedException("Parol noto'g'ri", "INVALID_PASSWORD")

        branch_id = current.get("branch_id")
        branch_uuid = UUID(branch_id) if isinstance(branch_id, str) else branch_id
        sessions = await self._open_sessions(hotel_id, branch_uuid)

        # Qabul qiluvchida ochiq sessiya BO'LMASLIGI shart. `open_session` buni
        # tekshiradi, bu yerda esa tekshirilmagani uchun bitta xodimda ikkita
        # faol sessiya paydo bo'lishi mumkin edi — o'shanda kassa ko'rsatkichi
        # bir sessiyadan, topshiriladigan summa boshqasidan olinib, tushum
        # yo'qolgandek ko'rinardi.
        mine = next((s for s, _ in sessions if s.user_id == user_id), None)
        if mine is not None:
            raise ConflictException(
                "Sizda ochiq smena bor — avval uni yakunlang",
                "SHIFT_ALREADY_OPEN",
            )

        pending = next(
            (s for s, _ in sessions if s.status == "PENDING_HANDOVER" and s.user_id != user_id),
            None,
        )
        if not pending:
            raise NotFoundException("Qabul qilinadigan smena topilmadi", "NO_PENDING_SHIFT")
        if pending.pending_approval == "close_cash":
            # Tasdiq rejimi: pul adminga topshirilgan — keyingi xodim emas,
            # admin/menejer tasdiqlaydi. Boshqa belgi (eski "end_shift")
            # to'smaydi: smena tugallash endi tasdiqsiz, pul shu yerda
            # qabul qilinadi.
            raise ConflictException(
                "Kassa admin/menejer tasdig'ini kutmoqda — tasdiqlangach qabul qilinadi",
                "APPROVAL_REQUIRED",
            )

        pending.status = "CLOSED"
        pending.accepted_by = user_id
        pending.accepted_at = datetime.now(timezone.utc)

        # Qabul qiluvchining yangi sessiyasi — topshirilgan kassa bilan boshlanadi
        new_s = ShiftSession(
            hotel_id=hotel_id,
            branch_id=branch_uuid,
            user_id=user_id,
            status="ACTIVE",
            started_at=datetime.now(timezone.utc),
            opening_cash=_dec(pending.counted_cash or 0),
        )
        self.session.add(new_s)
        await self.session.flush()
        return self._serialize(new_s)

    async def force_close(
        self,
        hotel_id: UUID,
        current: dict,
        session_id: UUID,
        counted_cash: float | None = None,
        notes: str | None = None,
        hand_over: bool = True,
    ) -> dict:
        """Admin/menejer majburiy yopishi.

        counted_cash berilmasa kutilgan summa bo'yicha yopiladi (farq 0).
        Farq bo'lsa sessiya egasiga yoziladi.

        `hand_over` — kassadagi pul nima bo'ladi:

          True (asosiy holat) — sessiya TOPSHIRILGAN holatga o'tadi va keyingi
            xodim uni xuddi oddiy topshirishdagidek, O'Z PAROLI bilan qabul
            qiladi. Pul zanjiri uzilmaydi: sanalgan summa qabul qiluvchining
            boshlang'ich kassasi bo'ladi.
          False — pulni admin o'zi olgan; sessiya butunlay yopiladi va keyingi
            xodim kassani noldan boshlaydi.

        Ilgari faqat ikkinchi yo'l bor edi, ya'ni majburiy yopishdan keyin
        kassadagi pul hisobdan chiqib ketardi — keyingi xodim uni qabul
        qilmagan holda ish boshlar va smena topshirishda ortiqcha pul
        chiqardi."""
        is_admin = current["user_type"] in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        if not (is_admin or has_perm):
            raise ForbiddenException("Majburiy yopish huquqi yo'q", "FORBIDDEN")

        s = await self.session.get(ShiftSession, session_id)
        if not s or s.hotel_id != hotel_id or s.status == "CLOSED":
            raise NotFoundException("Sessiya topilmadi", "SHIFT_NOT_FOUND")

        closer_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        # Kunlik kesim bo'yicha topshirilgan va tasdiq kutayotgan kassa:
        # kassirning kesimdan keyingi tushumi hali hech qaysi sessiyada emas
        # (yangi sessiya tasdiqda ochiladi). Rahbar tasdiqlash o'rniga pulni
        # olib majburiy yopsa, o'sha tushum egasiz qolmasligi kerak.
        cut_awaiting_approval = (
            s.status == "PENDING_HANDOVER"
            and s.pending_approval == "close_cash"
            and s.handed_at is not None
        )
        s.ended_at = s.ended_at or datetime.now(timezone.utc)
        if s.expected_cash is None:
            s.expected_cash = await self.compute_expected_cash(s)
        if counted_cash is not None:
            s.counted_cash = _dec(counted_cash)
        elif s.counted_cash is None:
            # Sanamasdan yopish — kutilgan bo'yicha, farq 0
            s.counted_cash = s.expected_cash
        s.cash_diff = _dec(s.counted_cash) - _dec(s.expected_cash)
        # Topshirishda sessiya OCHIQ qoladi (qabul kutilmoqda), shuning uchun
        # u boshqa xodimning smena ochishini ham to'sib turadi — aynan oddiy
        # topshirishdagi kabi.
        s.status = "PENDING_HANDOVER" if hand_over else "CLOSED"
        s.force_closed = True
        s.closed_by = closer_id
        note = f"Majburiy yopildi ({current.get('user_type', '')})"
        if hand_over:
            note += " — kassa keyingi xodim qabul qilishini kutmoqda"
        s.notes = f"{s.notes}\n{note}" if s.notes else note
        if notes:
            s.notes += f": {notes}"
        await self.session.flush()
        report = self._serialize(s, include_cash=True)
        if cut_awaiting_approval and not hand_over:
            # Tasdiq bilan bir xil natija: kassir kesim momentidan boshlab
            # yangi sessiyada davom etadi
            new_s = self._continuation(s)
            await self.session.flush()
            report["new_session"] = self._serialize(new_s)
        return report

    async def correct_session(
        self,
        hotel_id: UUID,
        current: dict,
        session_id: UUID,
        counted_cash: float,
        note: str,
    ) -> dict:
        """Yopilgan sessiyadagi sanalgan summani tuzatish (admin/menejer).

        Audit: eski qiymat o'chirilmaydi — har bir tuzatish (eski/yangi,
        kim, qachon, izoh) corrections ro'yxatiga qo'shib boriladi.
        """
        is_admin = current["user_type"] in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        if not (is_admin or has_perm):
            raise ForbiddenException("Tuzatish huquqi yo'q", "FORBIDDEN")

        s = await self.session.get(ShiftSession, session_id)
        if not s or s.hotel_id != hotel_id:
            raise NotFoundException("Sessiya topilmadi", "SHIFT_NOT_FOUND")
        if s.status != "CLOSED":
            raise ConflictException(
                "Faqat yopilgan sessiyani tuzatish mumkin", "SHIFT_NOT_CLOSED"
            )
        if kept_in_drawer(s):
            # Kunlik kesimda yopilgan qism: pul sanalmagan (kassada qolgan) —
            # tuzatiladigan summa yo'q, farq keyingi sessiyada yozilgan
            raise ConflictException(
                "Bu sessiyada pul sanalmagan — kassa keyingi sessiyaga o'tgan. "
                "Summani o'sha sessiyada tuzating",
                "SHIFT_NOT_COUNTED",
            )

        corrector_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
        corrector = await self.session.get(User, corrector_id)

        old_counted = float(s.counted_cash) if s.counted_cash is not None else None
        old_diff = float(s.cash_diff) if s.cash_diff is not None else None
        s.counted_cash = _dec(counted_cash)
        s.cash_diff = _dec(counted_cash) - _dec(s.expected_cash or 0)

        entry = {
            "old_counted_cash": old_counted,
            "new_counted_cash": float(counted_cash),
            "old_diff": old_diff,
            "new_diff": float(s.cash_diff),
            "corrected_by": str(corrector_id),
            "corrected_by_name": (
                f"{corrector.first_name} {corrector.last_name}" if corrector else None
            ),
            "corrected_at": datetime.now(timezone.utc).isoformat(),
            "note": note,
        }
        # YANGI ro'yxat — JSONB o'zgarishini SQLAlchemy sezishi uchun
        s.corrections = [*(s.corrections or []), entry]
        await self.session.flush()
        return self._serialize(s, include_cash=True)

    async def get_handovers(
        self,
        hotel_id: UUID,
        current: dict,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 200,
    ) -> dict:
        """Smenadan smenaga o'tgan pullar — admin/menejer uchun.

        Har yopilgan (yoki topshirilayotgan) sessiya — bitta pul harakati:
        xodim sanab topshirgan summa qayerga ketgani (`handover_kind`):
        keyingi xodimga o'tdimi, qabul kutilyaptimi, kunlik kesimda kassadan
        chiqdimi yoki majburiy yopilib rahbar oldimi. Qabul qilinganida
        qabul qiluvchining yangi sessiyasi (boshlang'ich kassasi) ham
        ko'rsatiladi — zanjir uzilmaganini tekshirish uchun.

        Sana — sessiya YAKUNLANGAN (topshirilgan) mahalliy kun bo'yicha.
        "Ko'r sanash" buzilmaydi: faqat nazorat qiluvchiga ochiq.
        """
        is_admin = current.get("user_type") in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        if not (is_admin or has_perm):
            raise ForbiddenException(
                "Kassa harakatini faqat administrator yoki menejer ko'radi",
                "FORBIDDEN",
            )
        mode = (await self.get_settings(hotel_id))["mode"]

        stmt = (
            select(ShiftSession, User)
            .join(User, User.id == ShiftSession.user_id)
            .where(
                ShiftSession.hotel_id == hotel_id,
                ShiftSession.status.in_(["CLOSED", "PENDING_HANDOVER"]),
                ShiftSession.ended_at.is_not(None),
                # Smena tugallanishida kunlik kesimda yopilgan qism
                # (`kept_in_drawer`) — pul harakati emas: hech narsa
                # topshirilmagan, kassa keyingi sessiyaga o'tgan
                or_(
                    ShiftSession.handed_at.is_(None),
                    ShiftSession.counted_cash.is_not(None),
                ),
            )
        )
        start, end = local_day_bounds(date_from, date_to)
        if start is not None:
            stmt = stmt.where(ShiftSession.ended_at >= start)
        if end is not None:
            stmt = stmt.where(ShiftSession.ended_at < end)
        rows = (
            await self.session.execute(stmt.order_by(ShiftSession.ended_at.desc()).limit(limit))
        ).all()

        # Qabul qilgan / yopgan shaxslar va filiallar nomi
        people = {s.accepted_by for s, _ in rows if s.accepted_by} | {
            s.closed_by for s, _ in rows if s.closed_by
        }
        names: dict = {}
        if people:
            for u in (await self.session.execute(select(User).where(User.id.in_(people)))).scalars():
                names[u.id] = f"{u.first_name} {u.last_name}".strip()
        branch_ids = {s.branch_id for s, _ in rows if s.branch_id}
        branches: dict = {}
        if branch_ids:
            from app.infrastructure.database.models.branch import Branch

            for b in (await self.session.execute(select(Branch).where(Branch.id.in_(branch_ids)))).scalars():
                branches[b.id] = b.name

        # Qabul qiluvchining yangi sessiyasi: qabul paytida (±2 daqiqa) ochilgan
        accepted = [s for s, _ in rows if s.accepted_by and s.accepted_at]
        receivers: dict = {}
        if accepted:
            window = timedelta(minutes=2)
            cand = (
                await self.session.execute(
                    select(ShiftSession).where(
                        ShiftSession.hotel_id == hotel_id,
                        ShiftSession.user_id.in_({s.accepted_by for s in accepted}),
                        ShiftSession.started_at >= min(s.accepted_at for s in accepted) - window,
                        ShiftSession.started_at <= max(s.accepted_at for s in accepted) + window,
                    )
                )
            ).scalars().all()
            for s in accepted:
                match = [
                    c for c in cand
                    if c.user_id == s.accepted_by and abs(c.started_at - s.accepted_at) <= window
                ]
                if match:
                    receivers[s.id] = min(match, key=lambda c: abs(c.started_at - s.accepted_at))

        items = []
        summary = {
            "handed_over_total": 0.0, "handed_over_count": 0,
            "taken_out_total": 0.0, "taken_out_count": 0,
            "pending_total": 0.0, "pending_count": 0,
            "shortage_total": 0.0, "surplus_total": 0.0,
        }
        for s, u in rows:
            kind = handover_kind(s)
            amount = float(s.counted_cash) if s.counted_cash is not None else None
            diff = float(s.cash_diff) if s.cash_diff is not None else None
            receiver = receivers.get(s.id)
            items.append({
                "id": str(s.id),
                "kind": kind,
                "from_user_id": str(s.user_id),
                "from_user_name": f"{u.first_name} {u.last_name}".strip(),
                "to_user_id": str(s.accepted_by) if s.accepted_by else None,
                "to_user_name": names.get(s.accepted_by),
                "closed_by_name": names.get(s.closed_by),
                "branch_name": branches.get(s.branch_id),
                "started_at": s.started_at.isoformat() if s.started_at else None,
                "ended_at": s.ended_at.isoformat() if s.ended_at else None,
                "accepted_at": s.accepted_at.isoformat() if s.accepted_at else None,
                # Kunlik kesim bo'yicha topshirilgan: `ended_at` — kesim
                # momenti, `handed_at` — pul haqiqatda topshirilgan vaqt
                "handed_at": s.handed_at.isoformat() if s.handed_at else None,
                "carried_cash": float(s.carried_cash) if s.carried_cash is not None else None,
                # "Faqat oldingi smenalar" rejimida topshirilgan: oldingi
                # smenalardan qolgan pul (`ended_at` = `started_at`)
                "prev_shift_cash": prev_shift_cash(s),
                "opening_cash": float(s.opening_cash or 0),
                "expected_cash": float(s.expected_cash) if s.expected_cash is not None else None,
                "counted_cash": amount,
                "cash_diff": diff,
                "force_closed": bool(s.force_closed),
                "corrected": bool(s.corrections),
                # Tasdiq rejimida kassa topshirilgan: "close_cash" (aks holda None)
                "pending_approval": s.pending_approval,
                "notes": s.notes,
                "received_session_id": str(receiver.id) if receiver else None,
                "received_opening_cash": float(receiver.opening_cash or 0) if receiver else None,
            })
            value = amount or 0.0
            if kind == "HANDOVER":
                summary["handed_over_total"] += value
                summary["handed_over_count"] += 1
            elif kind == "PENDING":
                summary["pending_total"] += value
                summary["pending_count"] += 1
            else:
                summary["taken_out_total"] += value
                summary["taken_out_count"] += 1
            if diff is not None and diff < 0:
                summary["shortage_total"] += -diff
            elif diff is not None and diff > 0:
                summary["surplus_total"] += diff
        return {"mode": mode, "summary": summary, "items": items}

    async def get_history(
        self, hotel_id: UUID, current: dict, limit: int = 50
    ) -> list[dict]:
        """Smenalar tarixi: admin/menejer hammasini, xodim faqat o'zinikini ko'radi."""
        is_admin = current["user_type"] in ("ADMIN", "SUPER_ADMIN")
        has_perm = "shift.force_close" in (current.get("permissions") or [])
        stmt = (
            select(ShiftSession, User)
            .join(User, User.id == ShiftSession.user_id)
            .where(ShiftSession.hotel_id == hotel_id)
        )
        if not (is_admin or has_perm):
            user_id = UUID(current["id"]) if isinstance(current["id"], str) else current["id"]
            stmt = stmt.where(ShiftSession.user_id == user_id)
        result = await self.session.execute(
            stmt.order_by(ShiftSession.started_at.desc()).limit(limit)
        )
        rows = result.all()

        # Qabul qilgan / yopgan shaxslarning ism-familiyalari (bitta so'rovda)
        extra_ids = {s.accepted_by for s, _ in rows if s.accepted_by} | {
            s.closed_by for s, _ in rows if s.closed_by
        }
        names: dict = {}
        if extra_ids:
            ures = await self.session.execute(select(User).where(User.id.in_(extra_ids)))
            names = {u.id: f"{u.first_name} {u.last_name}" for u in ures.scalars()}

        # To'lov usullari tarkibi — faqat YOPILGAN sessiyalar uchun (ochiqlarida
        # "ko'r sanash" qoidasi: kassa raqamlari yopilgunga qadar yashiriladi,
        # usullar ham shu qoidaga bo'ysunadi). Barcha sessiyalar uchun bitta
        # to'plam so'rovda olinadi — tarixda yuzlab sessiya bo'lishi mumkin.
        closed = [s for s, _ in rows if s.status == "CLOSED"]
        methods = await self.methods_for_sessions(closed)

        out = []
        for s, u in rows:
            # Tarixda kassa raqamlari ochiq — sessiya allaqachon yopilgan
            d = self._serialize(s, u, include_cash=s.status == "CLOSED")
            if s.status == "CLOSED":
                d["methods"] = methods.get(s.id, [])
            d["accepted_at"] = s.accepted_at.isoformat() if s.accepted_at else None
            d["accepted_by_name"] = names.get(s.accepted_by)
            d["closed_by_name"] = names.get(s.closed_by)
            out.append(d)
        return out
