"""Moliya sahifasining yig'ma ko'rsatkichlari — bitta yengil so'rovda.

Ilgari bu raqamlar mijoz tomonida hisoblanardi: sahifa davrdagi BARCHA
to'lovlar, hisob-fakturalar, xarajatlar va do'kon sotuvlarini yuklab olib,
ularni brauzerda qo'shib chiqardi. Bunda ikkita muammo bor edi.

Birinchisi — NOTO'G'RI RAQAM. `/finance/invoices` bir so'rovda ko'pi bilan
500 ta hujjat qaytaradi (`limit` chegarasi qat'iy), do'kon sotuvlari esa
1000 ta. Davrda shundan ko'p yozuv bo'lsa qolganlari umuman kelmasdi va
"Hisob-fakturalar", "To'langan", "Qarzdorlik" kartalari jimgina kam
ko'rsatardi — moliya sahifasi uchun bu eng yomon nosozlik turi, chunki
xato ko'rinmaydi.

Ikkinchisi — OG'IRLIK. Bir necha ming yozuvni JSON qilib uzatish va
brauzerda aylanib chiqish sahifani sekinlashtiradi. Endi jadvallar
sahifalab olinadi, ya'ni to'liq ro'yxat umuman kelmaydi — demak
yig'indini baribir shu yerda hisoblash kerak.

Formulalar mijozdagi eski hisob-kitobning AYNAN o'zi: sahifadagi raqamlar
o'zgarmasligi kerak, faqat qayerda hisoblangani o'zgardi.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services import presence_service
from app.infrastructure.database.models.expense import Expense
from app.infrastructure.database.models.income import KIND_INCOME, Income
from app.infrastructure.database.models.invoice import Invoice
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.presence import UserPresence
from app.infrastructure.database.models.shift import ShiftSession
from app.infrastructure.database.models.shop import ShopSale, ShopSalePayment
from app.infrastructure.database.models.user import User
from app.shared.utils import local_date_of, local_day_bounds

#: Bekor qilingan va qaytarilgan hujjatlar qarzdorlikka kirmaydi —
#: ular bo'yicha olinadigan pul qolmagan.
NON_DEBT_STATUSES = ("VOID", "REFUNDED")

#: Usuli ko'rsatilmagan pul harakati ham ko'rinishi kerak: aks holda summa
#: jadvalda yo'qolib qolgandek tuyuladi.
UNKNOWN_METHOD = "UNKNOWN"

#: To'langan do'kon savdosi tushumga kiradi, `PENDING` esa bronga yozilgan
#: qarz bo'lib qoladi.
SHOP_PAID = "PAID"
SHOP_PENDING = "PENDING"

#: Kunlik qatorning eng uzun davri — bir yil (kabisa bilan)
MAX_DAILY_DAYS = 366

#: Xodimlar kesimidagi hisobotni ko'ra oladiganlar (admin doim). Bu boshqa
#: xodimlar qancha pul olganini ochib beradi, shuning uchun `/finance/summary`
#: dan torroq: moliya yoki kassa nazorati huquqi kerak.
STAFF_REPORT_CODES = ("finance.view", "shift.force_close", "report.view")


def can_view_staff_report(current_user: dict) -> bool:
    if current_user.get("user_type") in ("ADMIN", "SUPER_ADMIN"):
        return True
    codes = current_user.get("permissions") or []
    return any(code in codes for code in STAFF_REPORT_CODES)


def _num(value) -> float:
    """`Decimal | None` ni floatga keltiradi."""
    return float(value or 0)


def clip(
    started: datetime,
    ended: datetime | None,
    lo: datetime | None,
    hi: datetime | None,
    now: datetime,
) -> tuple[datetime, datetime]:
    """Oraliqning `[lo, hi)` davrga tushgan qismi: (boshi, oxiri).

    Ochiq oraliq (`ended` yo'q) hozirgacha; chegara berilmasa o'sha
    tomondan kesilmaydi. Davrdan tashqarida bo'lsa oxiri boshidan oldin.
    """
    start = max(started, lo) if lo else started
    end = min(ended or now, hi) if hi else (ended or now)
    return start, end


def overlap_seconds(
    started: datetime,
    ended: datetime | None,
    lo: datetime | None,
    hi: datetime | None,
    now: datetime,
) -> float:
    """Smena sessiyasining `[lo, hi)` davrga tushgan qismi (soniyada);
    davrdan tashqarida bo'lsa — 0."""
    start, end = clip(started, ended, lo, hi, now)
    return max(0.0, (end - start).total_seconds())


def _method_key(method: str | None) -> str:
    return (method or "").upper() or UNKNOWN_METHOD


class FinanceSummaryService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def build(
        self,
        hotel_id: UUID | None,
        date_from: date | None = None,
        date_to: date | None = None,
        status: str | None = None,
    ) -> dict:
        """Davr bo'yicha barcha yig'ma ko'rsatkichlar.

        `status` faqat hisob-fakturalarga tegishli: sahifada holat filtri
        tanlanganda kartalar ham o'sha to'plam bo'yicha hisoblanadi —
        mijoz tomonida ham aynan shunday bo'lgan.
        """
        # Usullar jadvali uch manbadan yig'iladi: bron to'lovlari, do'kon
        # savdosi va xarajatlar
        methods: dict[str, dict[str, float]] = {}

        def bucket(method: str | None) -> dict[str, float]:
            key = _method_key(method)
            if key not in methods:
                methods[key] = {"pay": 0.0, "shop": 0.0, "expense": 0.0}
            return methods[key]

        payments = await self._payments(hotel_id, date_from, date_to, bucket)
        invoices = await self._invoices(hotel_id, date_from, date_to, status)
        expenses = await self._expenses(hotel_id, date_from, date_to, bucket)
        shop = await self._shop(hotel_id, date_from, date_to, bucket)
        # Davrda yozilgan faol jarimalar (kech chiqish, shikast) — yangi
        # maydonlar, mavjudlari o'zgarmaydi
        from app.application.services.reservation_penalty_service import (
            penalty_totals,
        )

        penalties = await penalty_totals(self.session, hotel_id, date_from, date_to)

        return {
            **payments,
            **invoices,
            **expenses,
            **shop,
            **penalties,
            "methods": [{"key": key, **values} for key, values in methods.items()],
        }

    # --------------------------------------------- xodimlar kesimida --

    async def by_staff(
        self,
        hotel_id: UUID | None,
        date_from: date | None = None,
        date_to: date | None = None,
        work: bool = False,
    ) -> dict:
        """Davr tushumi KIM tomonidan olingan — xodimlar kesimida.

        Pul har doim yozuvning o'zidan bog'lanadi: to'lov — `Payment.created_by`,
        do'kon — `ShopSalePayment.created_by` (to'lovni qabul qilgan xodim,
        qisman to'lovlar ham), xarajat — `Expense.created_by`
        ("Mening hisobotim" va smena kassasi bilan bir xil ta'rif). Sana
        chegaralari `build` bilan AYNAN bir xil, ya'ni xodimlar bo'yicha
        tushum yig'indisi "Jami tushum" (bron to'lovlari + do'kon) ga teng.

        `work=True` — qo'shimcha: xodim necha soat ishlagani
        (`worked_minutes`, `session_count` — smena sessiyalarining davrga
        tushgan qismi) va boshqa kirimlari (`other_income` — Kirim-chiqim,
        `Income.created_by`). Faqat smenasi yoki kirimi bor xodim ham
        ro'yxatga kiradi. Standart javob o'zgarmaydi (mobil ilova).

        Online/offline (ham `work=True`): `online_minutes` — smena vaqtining
        xodim dasturda faol bo'lgan qismi, `offline_minutes` — qolgani.
        Faqat xodimning BIRINCHI faollik signalidan keyingi smena vaqti
        ajratiladi (undan oldingi tarix yo'q — "offline" deb ko'rsatilmaydi):
        `worked - online - offline` = hisobga olinmagan vaqt.
        `presence_minutes` — davrdagi jami online (smenasiz ham),
        `last_seen_at` / `online_now` — hozirgi holat. Faqat online bo'lgan
        xodim ham ro'yxatga kiradi. Ta'rif: presence_service.
        """
        rows: dict = {}

        def row(user_id) -> dict:
            if user_id not in rows:
                rows[user_id] = {
                    "user_id": str(user_id) if user_id else None,
                    "income": 0.0,
                    "payment_count": 0,
                    "refunds": 0.0,
                    "shop": 0.0,
                    "shop_count": 0,
                    "expense": 0.0,
                    "expense_count": 0,
                    "cash_expense": 0.0,
                    "methods": {},
                }
                if work:
                    rows[user_id].update(
                        worked_minutes=0, session_count=0, other_income=0.0, other_income_count=0
                    )
            return rows[user_id]

        def method(r: dict, key: str | None) -> dict:
            return r["methods"].setdefault(_method_key(key), {"pay": 0.0, "shop": 0.0})

        # Bron to'lovlari (qaytarimlar manfiy — tushumni kamaytiradi)
        pay = select(
            Payment.created_by,
            Payment.payment_method,
            func.coalesce(func.sum(Payment.amount), 0),
            func.count(Payment.id),
            func.coalesce(
                func.sum(case((Payment.amount < 0, -Payment.amount), else_=0)), 0
            ),
        )
        if hotel_id is not None:
            pay = pay.where(Payment.hotel_id == hotel_id)
        if date_from:
            pay = pay.where(Payment.payment_date >= date_from)
        if date_to:
            pay = pay.where(Payment.payment_date <= date_to)
        for user_id, pay_method, total, count, refunds in (
            await self.session.execute(
                pay.group_by(Payment.created_by, Payment.payment_method)
            )
        ).all():
            r = row(user_id)
            r["income"] += _num(total)
            r["payment_count"] += int(count or 0)
            r["refunds"] += _num(refunds)
            method(r, pay_method)["pay"] += _num(total)

        # Do'kon: har TO'LOV (qisman ham) — uni qabul qilgan xodimga, to'lov
        # sanasi bo'yicha (build bilan bir xil)
        shop = select(
            ShopSalePayment.created_by,
            ShopSalePayment.sale_id,
            ShopSalePayment.amount,
            ShopSalePayment.payment_method,
        )
        if hotel_id is not None:
            shop = shop.where(ShopSalePayment.hotel_id == hotel_id)
        # Kun chegarasi MAHALLIY (UTC yarim tun emas) — build va daily bilan bir xil
        shop_from, shop_to = local_day_bounds(date_from, date_to)
        if shop_from:
            shop = shop.where(ShopSalePayment.paid_at >= shop_from)
        if shop_to:
            shop = shop.where(ShopSalePayment.paid_at < shop_to)
        sales_by_user: dict = {}
        for user_id, sale_id, amount, pay_method in (await self.session.execute(shop)).all():
            r = row(user_id)
            r["shop"] += _num(amount)
            sales_by_user.setdefault(user_id, set()).add(sale_id)
            method(r, pay_method)["shop"] += _num(amount)
        for user_id, sale_ids in sales_by_user.items():
            rows[user_id]["shop_count"] = len(sale_ids)

        # Xarajatlar — kim kassadan pul chiqargani
        exp = select(
            Expense.created_by,
            Expense.payment_method,
            func.coalesce(func.sum(Expense.amount), 0),
            func.count(Expense.id),
        )
        if hotel_id is not None:
            exp = exp.where(Expense.hotel_id == hotel_id)
        if date_from:
            exp = exp.where(Expense.expense_date >= date_from)
        if date_to:
            exp = exp.where(Expense.expense_date <= date_to)
        for user_id, exp_method, total, _count in (
            await self.session.execute(
                exp.group_by(Expense.created_by, Expense.payment_method)
            )
        ).all():
            r = row(user_id)
            r["expense"] += _num(total)
            if _method_key(exp_method) == "CASH":
                r["cash_expense"] += _num(total)
        # Soni alohida — XARAJATLAR bo'yicha: qisman to'lovning bo'laklari
        # ikki usul qatorida turadi, lekin bitta xarajat (expense_service)
        exp_count = select(
            Expense.created_by,
            func.count(func.distinct(func.coalesce(Expense.split_group, Expense.id))),
        )
        if hotel_id is not None:
            exp_count = exp_count.where(Expense.hotel_id == hotel_id)
        if date_from:
            exp_count = exp_count.where(Expense.expense_date >= date_from)
        if date_to:
            exp_count = exp_count.where(Expense.expense_date <= date_to)
        for user_id, count in (
            await self.session.execute(exp_count.group_by(Expense.created_by))
        ).all():
            row(user_id)["expense_count"] += int(count or 0)

        if work:
            # Ish vaqti: sessiyaning davrga tushgan qismi (mahalliy kun
            # chegaralari — do'kon bilan bir xil). Tun yarmidan o'tgan smena
            # ikki kunga bo'linadi; ochiq sessiya hozirgacha sanaladi.
            # Smena yuritilmasa (oddiy rejim) sessiya yo'q — vaqt 0.
            now = datetime.now(timezone.utc)
            ses = select(ShiftSession.user_id, ShiftSession.started_at, ShiftSession.ended_at)
            if hotel_id is not None:
                ses = ses.where(ShiftSession.hotel_id == hotel_id)
            if shop_to:
                ses = ses.where(ShiftSession.started_at < shop_to)
            if shop_from:
                ses = ses.where(
                    or_(ShiftSession.ended_at.is_(None), ShiftSession.ended_at > shop_from)
                )
            seconds: dict = {}
            shifts: dict = {}
            for user_id, started, ended in (await self.session.execute(ses)).all():
                start, end = clip(started, ended, shop_from, shop_to, now)
                worked = (end - start).total_seconds()
                if worked <= 0:
                    continue
                row(user_id)["session_count"] += 1
                seconds[user_id] = seconds.get(user_id, 0.0) + worked
                shifts.setdefault(user_id, []).append((start, end))
            for user_id, total in seconds.items():
                rows[user_id]["worked_minutes"] = round(total / 60)

            # Boshqa kirimlar (bron to'lovi va do'kondan tashqari) — kim
            # qabul qilgani; "qoldiqni belgilash" pul harakati emas
            inc = select(
                Income.created_by,
                func.coalesce(func.sum(Income.amount), 0),
                func.count(Income.id),
            ).where(Income.kind == KIND_INCOME)
            if hotel_id is not None:
                inc = inc.where(Income.hotel_id == hotel_id)
            if date_from:
                inc = inc.where(Income.income_date >= date_from)
            if date_to:
                inc = inc.where(Income.income_date <= date_to)
            for user_id, total, count in (
                await self.session.execute(inc.group_by(Income.created_by))
            ).all():
                r = row(user_id)
                r["other_income"] += _num(total)
                r["other_income_count"] += int(count or 0)

            # Online oraliqlar: har biri oxirgi signaldan keyin yana IDLE
            # davom etadi (hozirdan nariga emas), keyin davrga kesiladi
            idle = presence_service.IDLE
            pres = select(
                UserPresence.user_id, UserPresence.started_at, UserPresence.last_seen_at
            )
            # Xodimning birinchi va oxirgi signali (davrdan qat'i nazar)
            # shortcut: mehmonxonaning barcha qatorlarini guruhlaydi; jadval
            # millionlab qatorga yetsa xodim bo'yicha yig'ma jadval kerak
            seen = select(
                UserPresence.user_id,
                func.min(UserPresence.started_at),
                func.max(UserPresence.last_seen_at),
            )
            if hotel_id is not None:
                pres = pres.where(UserPresence.hotel_id == hotel_id)
                seen = seen.where(UserPresence.hotel_id == hotel_id)
            if shop_to:
                pres = pres.where(UserPresence.started_at < shop_to)
            if shop_from:
                pres = pres.where(UserPresence.last_seen_at > shop_from - idle)
            online: dict = {}
            for user_id, started, last in (await self.session.execute(pres)).all():
                start, end = clip(started, min(last + idle, now), shop_from, shop_to, now)
                if end > start:
                    row(user_id)
                    online.setdefault(user_id, []).append((start, end))
            known = {
                user_id: (first, last)
                for user_id, first, last in (
                    await self.session.execute(seen.group_by(UserPresence.user_id))
                ).all()
            }
            for user_id, r in rows.items():
                first, last = known.get(user_id, (None, None))
                merged = presence_service.merge(online.get(user_id, ()))
                online_s = tracked_s = 0.0
                for start, end in shifts.get(user_id, ()):
                    online_s += presence_service.overlap(start, end, merged)
                    if first is not None:
                        tracked_s += max(0.0, (end - max(start, first)).total_seconds())
                r["online_minutes"] = round(online_s / 60)
                r["offline_minutes"] = max(0, round(tracked_s / 60) - r["online_minutes"])
                r["presence_minutes"] = round(
                    sum((end - start).total_seconds() for start, end in merged) / 60
                )
                r["last_seen_at"] = last.isoformat() if last else None
                r["online_now"] = bool(last and now - last <= idle)

        ids = [uid for uid in rows if uid is not None]
        people: dict = {}
        if ids:
            for uid, first, last, user_type, status in (
                await self.session.execute(
                    select(
                        User.id, User.first_name, User.last_name, User.user_type, User.status
                    ).where(User.id.in_(ids))
                )
            ).all():
                people[uid] = (
                    f"{first or ''} {last or ''}".strip() or None,
                    user_type,
                    status,
                )

        items = []
        for uid, r in rows.items():
            name, user_type, status = people.get(uid, (None, None, None))
            methods = r.pop("methods")
            cash = methods.get("CASH", {"pay": 0.0, "shop": 0.0})
            items.append(
                {
                    **r,
                    "name": name,
                    "user_type": user_type,
                    "status": status,
                    "revenue": r["income"] + r["shop"],
                    "cash": cash["pay"] + cash["shop"],
                    "methods": [{"key": k, **v} for k, v in methods.items()],
                }
            )
        # Eng ko'p tushum olgan birinchi; teng bo'lsa — ko'proq xarajat
        # qilgan, keyin ism bo'yicha (tartib har safar bir xil bo'lsin)
        items.sort(key=lambda i: (-i["revenue"], -i["expense"], i["name"] or ""))

        total = {
            "revenue": sum(i["revenue"] for i in items),
            "income": sum(i["income"] for i in items),
            "shop": sum(i["shop"] for i in items),
            "refunds": sum(i["refunds"] for i in items),
            "expense": sum(i["expense"] for i in items),
            "payment_count": sum(i["payment_count"] for i in items),
        }
        if work:
            total["worked_minutes"] = sum(i["worked_minutes"] for i in items)
            total["other_income"] = sum(i["other_income"] for i in items)
            total["online_minutes"] = sum(i["online_minutes"] for i in items)
            total["offline_minutes"] = sum(i["offline_minutes"] for i in items)
        return {"items": items, "total": total}

    # ------------------------------------------------- kunlik qatorlar --

    async def daily(self, hotel_id: UUID | None, date_from: date, date_to: date) -> list[dict]:
        """Davrning HAR KUNI uchun: bron tushumi, to'lovlar soni, qaytarim,
        xarajat va do'kon savdosi — grafik uchun bitta so'rovda.

        Kun ta'rifi `build` bilan AYNAN bir xil (to'lov — `payment_date`,
        xarajat — `expense_date`, do'kon — to'langan kun), ya'ni kunlar
        yig'indisi davr yig'masiga teng bo'ladi. Harakat bo'lmagan kun ham
        qatorga kiradi (nollar bilan) — grafikda bo'shliq bo'lmasin.
        """
        days: dict[date, dict] = {}
        cursor = date_from
        while cursor <= date_to:
            days[cursor] = {
                "date": cursor.isoformat(),
                "income": 0.0,
                "payment_count": 0,
                "refunds": 0.0,
                "expense": 0.0,
                "shop": 0.0,
            }
            cursor += timedelta(days=1)

        pay = select(
            Payment.payment_date,
            func.coalesce(func.sum(Payment.amount), 0),
            func.count(Payment.id),
            func.coalesce(
                func.sum(case((Payment.amount < 0, -Payment.amount), else_=0)), 0
            ),
        ).where(Payment.payment_date >= date_from, Payment.payment_date <= date_to)
        if hotel_id is not None:
            pay = pay.where(Payment.hotel_id == hotel_id)
        for day, total, count, refunds in (
            await self.session.execute(pay.group_by(Payment.payment_date))
        ).all():
            row = days.get(day)
            if row is not None:
                row["income"] += _num(total)
                row["payment_count"] += int(count or 0)
                row["refunds"] += _num(refunds)

        exp = select(
            Expense.expense_date, func.coalesce(func.sum(Expense.amount), 0)
        ).where(Expense.expense_date >= date_from, Expense.expense_date <= date_to)
        if hotel_id is not None:
            exp = exp.where(Expense.hotel_id == hotel_id)
        for day, total in (
            await self.session.execute(exp.group_by(Expense.expense_date))
        ).all():
            row = days.get(day)
            if row is not None:
                row["expense"] += _num(total)

        # Do'kon — har TO'LOV o'z MAHALLIY kuniga (qisman to'lovlar ham).
        # Kun bazada emas, shu yerda aniqlanadi: `func.date(paid_at)` UTC
        # kunini berardi va tungi 00:00–05:00 dagi savdo kechaga tushardi.
        shop_from, shop_to = local_day_bounds(date_from, date_to)
        shop = select(ShopSalePayment.paid_at, ShopSalePayment.amount).where(
            ShopSalePayment.paid_at >= shop_from,
            ShopSalePayment.paid_at < shop_to,
        )
        if hotel_id is not None:
            shop = shop.where(ShopSalePayment.hotel_id == hotel_id)
        for paid_at, amount in (await self.session.execute(shop)).all():
            row = days.get(local_date_of(paid_at))
            if row is not None:
                row["shop"] += _num(amount)

        return list(days.values())

    # ------------------------------------------------------ to'lovlar --

    async def _payments(self, hotel_id, date_from, date_to, bucket) -> dict:
        def scoped(stmt):
            if hotel_id is not None:
                stmt = stmt.where(Payment.hotel_id == hotel_id)
            if date_from:
                stmt = stmt.where(Payment.payment_date >= date_from)
            if date_to:
                stmt = stmt.where(Payment.payment_date <= date_to)
            return stmt

        income, count, refunds = (
            await self.session.execute(
                scoped(
                    select(
                        func.coalesce(func.sum(Payment.amount), 0),
                        func.count(Payment.id),
                        # Qaytarimlar manfiy to'lov bo'lib yoziladi: ular
                        # tushumni o'zi kamaytiradi, lekin alohida ham
                        # ko'rsatiladi — aks holda "tushum nega kamaydi"
                        # degan savol javobsiz qoladi
                        func.coalesce(
                            func.sum(
                                case((Payment.amount < 0, -Payment.amount), else_=0)
                            ),
                            0,
                        ),
                    )
                )
            )
        ).one()

        for method, total in (
            await self.session.execute(
                scoped(
                    select(
                        Payment.payment_method,
                        func.coalesce(func.sum(Payment.amount), 0),
                    )
                ).group_by(Payment.payment_method)
            )
        ).all():
            bucket(method)["pay"] += _num(total)

        return {
            "income": _num(income),
            "payment_count": int(count or 0),
            "refunds": _num(refunds),
        }

    # ------------------------------------------------ hisob-fakturalar --

    async def _invoices(self, hotel_id, date_from, date_to, status) -> dict:
        stmt = select(
            func.coalesce(func.sum(Invoice.total_amount), 0),
            func.coalesce(func.sum(Invoice.discount_amount), 0),
            func.coalesce(func.sum(Invoice.paid_amount), 0),
            func.count(Invoice.id),
            # Qoldiq hech qachon manfiy bo'lmaydi: ortiqcha to'langan hujjat
            # boshqasining qarzini yopib yubormasligi kerak
            func.coalesce(
                func.sum(
                    case(
                        (
                            Invoice.status.notin_(NON_DEBT_STATUSES),
                            func.greatest(
                                Invoice.total_amount - Invoice.paid_amount, 0
                            ),
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        if hotel_id is not None:
            stmt = stmt.where(Invoice.hotel_id == hotel_id)
        if status:
            stmt = stmt.where(Invoice.status == status)
        if date_from:
            stmt = stmt.where(Invoice.invoice_date >= date_from)
        if date_to:
            stmt = stmt.where(Invoice.invoice_date <= date_to)

        total, discount, paid, count, debt = (await self.session.execute(stmt)).one()
        return {
            "invoice_total": _num(total),
            "invoice_discount": _num(discount),
            "invoice_paid": _num(paid),
            "invoice_count": int(count or 0),
            "debt": _num(debt),
        }

    # ------------------------------------------------------ xarajatlar --

    async def _expenses(self, hotel_id, date_from, date_to, bucket) -> dict:
        def scoped(stmt):
            if hotel_id is not None:
                stmt = stmt.where(Expense.hotel_id == hotel_id)
            if date_from:
                stmt = stmt.where(Expense.expense_date >= date_from)
            if date_to:
                stmt = stmt.where(Expense.expense_date <= date_to)
            return stmt

        # Soni — XARAJATLAR bo'yicha: qisman to'lov bo'laklari (bir
        # `split_group`) bitta xarajat (expense_service)
        total, count = (
            await self.session.execute(
                scoped(
                    select(
                        func.coalesce(func.sum(Expense.amount), 0),
                        func.count(func.distinct(func.coalesce(Expense.split_group, Expense.id))),
                    )
                )
            )
        ).one()

        for method, amount in (
            await self.session.execute(
                scoped(
                    select(
                        Expense.payment_method,
                        func.coalesce(func.sum(Expense.amount), 0),
                    )
                ).group_by(Expense.payment_method)
            )
        ).all():
            bucket(method)["expense"] += _num(amount)

        # Toifalar: bazada bo'sh yoki faqat probeldan iborat nom uchraydi,
        # ular mijozdagidek "Boshqa" ga yig'iladi — shuning uchun guruhlash
        # natijasi Pythonda birlashtiriladi
        categories: dict[str, dict[str, float]] = {}
        for name, amount, cnt in (
            await self.session.execute(
                scoped(
                    select(
                        Expense.category,
                        func.coalesce(func.sum(Expense.amount), 0),
                        func.count(func.distinct(func.coalesce(Expense.split_group, Expense.id))),
                    )
                ).group_by(Expense.category)
            )
        ).all():
            key = (name or "").strip() or "Boshqa"
            row = categories.setdefault(key, {"total": 0.0, "count": 0})
            row["total"] += _num(amount)
            row["count"] += int(cnt or 0)

        return {
            "expense_total": _num(total),
            "expense_count": int(count or 0),
            "expense_categories": sorted(
                ({"name": k, **v} for k, v in categories.items()),
                key=lambda c: c["total"],
                reverse=True,
            ),
        }

    # ---------------------------------------------------------- do'kon --

    async def _shop(self, hotel_id, date_from, date_to, bucket) -> dict:
        # Do'kon tushumi — har TO'LOV o'z sanasida: bronga yozilib keyin
        # (qisman ham) to'langan sotuvning har to'lovi o'sha kun tushumiga
        # tushadi. Bo'lib to'lashda har bo'lak o'z usuliga ("MIXED" emas)
        paid = select(
            ShopSalePayment.sale_id, ShopSalePayment.amount, ShopSalePayment.payment_method
        )
        if hotel_id is not None:
            paid = paid.where(ShopSalePayment.hotel_id == hotel_id)
        # Kun chegarasi MAHALLIY: to'lovlar `payment_date` (sana) bilan
        # filtrlanadi, do'kon esa vaqt belgisi bilan — ikkalasi bir kunni
        # anglatishi uchun UTC yarim tun emas, mahalliy yarim tun olinadi
        shop_from, shop_to = local_day_bounds(date_from, date_to)
        if shop_from:
            paid = paid.where(ShopSalePayment.paid_at >= shop_from)
        if shop_to:
            paid = paid.where(ShopSalePayment.paid_at < shop_to)

        revenue = 0.0
        sale_ids: set = set()
        for sale_id, amount, method in (await self.session.execute(paid)).all():
            revenue += _num(amount)
            sale_ids.add(sale_id)
            bucket(method)["shop"] += _num(amount)
        paid_count = len(sale_ids)

        # Bronga yozilgan to'lanmagan QOLDIQ (qisman to'langanining qolgani
        # ham) — JORIY holat, davrga bog'liq emas, sana filtri qo'llanmaydi
        debts = select(
            func.coalesce(func.sum(ShopSale.total_amount - ShopSale.paid_amount), 0),
            func.count(ShopSale.id),
        ).where(ShopSale.status == SHOP_PENDING)
        if hotel_id is not None:
            debts = debts.where(ShopSale.hotel_id == hotel_id)
        debt_total, debt_count = (await self.session.execute(debts)).one()

        return {
            "shop_revenue": revenue,
            "shop_paid_count": paid_count,
            "shop_debt": _num(debt_total),
            "shop_debt_count": int(debt_count or 0),
        }
