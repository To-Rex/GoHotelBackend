"""Kassa pul aylanmasi: davr boshidagi qoldiq, kirim, chiqim, oxirgi qoldiq.

Pul harakatlari — moliya yig'masi (`finance_summary_service`) bilan AYNAN
bir xil manba va bir xil kun ta'rifi, shuning uchun raqamlar Moliya
sahifasi bilan mos keladi:

  KIRIM   bron to'lovlari (`payment_date`, musbat summalar),
          do'kon savdosi (to'langan kun),
          boshqa kirimlar (`incomes.income_date`);
  CHIQIM  xarajatlar (`expense_date`),
          qaytarimlar (manfiy to'lovlar).

Har bir harakat o'z TO'LOV TURI bo'yicha yuritiladi (naqd, karta, ...):
naqd qator — kassadagi pul, qolganlari — hisobdagi pul.

QOLDIQ — yig'ma: davrgacha bo'lgan barcha kirimlar minus chiqimlar. Tizimga
kiritilmagan pul harakati (masalan, ta'sischi kassadan pul oldi) qoldiqni
haqiqatdan uzoqlashtiradi, shuning uchun "QOLDIQNI BELGILASH" bor
(`incomes.kind = OPENING`): "shu kun BOSHIDA shu to'lov turida shuncha pul
bor edi". Hisob shu yozuvdan davom etadi — undan oldingi harakatlar
qoldiqqa kirmaydi. Bir to'lov turida bir necha belgi bo'lsa, eng yaqini
amal qiladi; davr ICHIDAGI belgi qoldiqni o'sha kuni to'g'rilaydi va farq
"tuzatish" bo'lib ko'rinadi (kirim/chiqimga aralashmaydi).

Tenglik har doim saqlanadi:
  oxirgi qoldiq = dastlabki qoldiq + kirim − chiqim + tuzatish.
"""
from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.finance_stats_service import CANONICAL_METHODS
from app.infrastructure.database.models.expense import Expense
from app.infrastructure.database.models.income import KIND_INCOME, KIND_OPENING, Income
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.shop import ShopSalePayment
from app.shared.expense_categories import OTHER_NAME
from app.shared.utils import local_date_of, local_day_bounds

#: Hisobotning eng uzun davri — bir yil (kabisa bilan)
MAX_DAYS = 366
#: Notanish yoki ko'rsatilmagan to'lov turi — yo'qolmasligi uchun alohida qator
OTHER_METHOD = "OTHER"
METHOD_ORDER = ("CASH", "CARD", "ONLINE", "BANK_TRANSFER", OTHER_METHOD)

#: Kirim manbalari va chiqim turlari (javob kalitlari)
INFLOWS = ("payments", "shop", "other")
OUTFLOWS = ("expenses", "refunds")


def method_key(method) -> str:
    """To'lov kodi → kanonik tur (eski kodlar o'z turiga, notanishi OTHER)."""
    return CANONICAL_METHODS.get(str(method or "").strip().upper(), OTHER_METHOD)


def _num(value) -> float:
    return float(value or 0)


def _r(value: float) -> float:
    return round(value, 2)


def pick_anchors(
    marks: list[tuple[date, str, float]], date_from: date
) -> tuple[dict[str, tuple[date, float]], dict[date, dict[str, float]]]:
    """Qoldiq belgilarini davrga nisbatan ajratadi.

    `marks` — (sana, to'lov turi, summa), ESKIDAN YANGIGA tartibda (bir
    kunda bir necha belgi bo'lsa keyin kiritilgani ustun).

    Qaytaradi:
      base  — davr boshida amal qiladigan belgi (sana <= date_from),
              har to'lov turi uchun eng yaqini;
      inner — davr ichidagi belgilar: {sana: {tur: summa}}.
    """
    base: dict[str, tuple[date, float]] = {}
    inner: dict[date, dict[str, float]] = {}
    for day, method, amount in marks:
        if day <= date_from:
            base[method] = (day, amount)
        else:
            inner.setdefault(day, {})[method] = amount
    return base, inner


def assemble(
    date_from: date,
    date_to: date,
    opening: dict[str, float],
    moves: dict[tuple[date, str], dict[str, float]],
    inner: dict[date, dict[str, float]],
    anchored: dict[str, date],
) -> dict:
    """Kunlar va to'lov turlari bo'yicha qoldiqlarni yig'adi — sof funksiya.

    `opening` — davr boshidagi qoldiq (tur bo'yicha); `moves` — davr
    ichidagi harakatlar: {(kun, tur): {"payments"|"shop"|"other"|
    "expenses"|"refunds": summa}}; `inner` — davr ichidagi qoldiq
    belgilari; `anchored` — tur → oxirgi amal qilgan belgi sanasi.
    """
    keys = set(opening) | {m for _, m in moves} | {m for marks in inner.values() for m in marks}
    keys.add("CASH")  # kassa qatori harakat bo'lmasa ham ko'rinadi
    order = [m for m in METHOD_ORDER if m in keys]

    def blank() -> dict[str, float]:
        return {k: 0.0 for k in (*INFLOWS, *OUTFLOWS, "adjustment")}

    totals = {m: blank() for m in order}
    running = {m: _num(opening.get(m)) for m in order}
    start = dict(running)
    last_anchor = dict(anchored)

    days: list[dict] = []
    cursor = date_from
    while cursor <= date_to:
        rows = []
        for m in order:
            mark = inner.get(cursor, {}).get(m)
            if mark is not None:
                # Belgi kun BOSHIGA tegishli: farq — tuzatish
                totals[m]["adjustment"] += mark - running[m]
                running[m] = mark
                last_anchor[m] = cursor
            move = moves.get((cursor, m))
            day_open = running[m]
            inflow = outflow = 0.0
            if move:
                for k in INFLOWS:
                    totals[m][k] += move.get(k, 0.0)
                    inflow += move.get(k, 0.0)
                for k in OUTFLOWS:
                    totals[m][k] += move.get(k, 0.0)
                    outflow += move.get(k, 0.0)
                running[m] = day_open + inflow - outflow
            if day_open or inflow or outflow or mark is not None:
                rows.append(
                    {
                        "method": m,
                        "opening": _r(day_open),
                        "inflow": _r(inflow),
                        "outflow": _r(outflow),
                        "closing": _r(running[m]),
                    }
                )
        days.append({"date": cursor.isoformat(), "rows": rows})
        cursor += timedelta(days=1)

    methods = []
    for m in order:
        t = totals[m]
        inflow = sum(t[k] for k in INFLOWS)
        outflow = sum(t[k] for k in OUTFLOWS)
        methods.append(
            {
                "method": m,
                "opening": _r(start[m]),
                **{k: _r(t[k]) for k in (*INFLOWS, *OUTFLOWS)},
                "inflow": _r(inflow),
                "outflow": _r(outflow),
                "adjustment": _r(t["adjustment"]),
                "closing": _r(running[m]),
                # Qoldiq qaysi belgidan sanalmoqda (yo'q — barcha yozuvlardan)
                "anchor_date": last_anchor[m].isoformat() if m in last_anchor else None,
            }
        )
    return {"methods": methods, "days": days}


class CashFlowService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def build(self, hotel_id: UUID | None, date_from: date, date_to: date) -> dict:
        marks = await self._marks(hotel_id, date_to)
        base, inner = pick_anchors(marks, date_from)
        opening = await self._opening(hotel_id, date_from, base)
        moves, sources = await self._moves(hotel_id, date_from, date_to)
        anchored = {m: day for m, (day, _amount) in base.items()}
        result = assemble(date_from, date_to, opening, moves, inner, anchored)
        categories = await self._categories(hotel_id, date_from, date_to)
        # Xarajatlar soni toifalar bo'yicha sanaladi (qisman to'lov bo'laklari — bitta)
        sources["expenses"]["count"] = sum(row["count"] for row in categories["expense_categories"])
        return {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            **result,
            "sources": sources,
            **categories,
        }

    # ------------------------------------------------ qoldiq belgilari --

    async def _marks(self, hotel_id, date_to: date) -> list[tuple[date, str, float]]:
        stmt = (
            select(Income.income_date, Income.payment_method, Income.amount)
            .where(Income.kind == KIND_OPENING, Income.income_date <= date_to)
            .order_by(Income.income_date, Income.created_at)
        )
        if hotel_id is not None:
            stmt = stmt.where(Income.hotel_id == hotel_id)
        return [
            (day, method_key(method), _num(amount))
            for day, method, amount in (await self.session.execute(stmt)).all()
        ]

    # ------------------------------------------- davr boshidagi qoldiq --

    async def _opening(
        self, hotel_id, date_from: date, base: dict[str, tuple[date, float]]
    ) -> dict[str, float]:
        """Har to'lov turi uchun davr boshidagi qoldiq.

        Belgisi bor tur — belgidan (belgi kuni ham kiradi) davr boshigacha
        bo'lgan harakatlar belgi summasiga qo'shiladi; belgisiz tur —
        barcha yozuvlardan. Pastki chegarasi bir xil turlar bitta so'rovda.
        """
        opening = {m: amount for m, (_day, amount) in base.items()}
        bounds: dict[date | None, set[str] | None] = {None: None}  # None — belgisiz turlar
        for m, (day, _amount) in base.items():
            if day < date_from:
                bounds.setdefault(day, set()).add(m)

        for lower, only in bounds.items():
            net = await self._net_before(hotel_id, lower, date_from)
            for m, value in net.items():
                if only is None:
                    if m in base:
                        continue  # belgili tur — o'z chegarasi bilan sanaladi
                elif m not in only:
                    continue
                opening[m] = opening.get(m, 0.0) + value
        return opening

    async def _net_before(self, hotel_id, lower: date | None, before: date) -> dict[str, float]:
        """[lower, before) oralig'idagi sof harakat (kirim − chiqim), tur bo'yicha."""
        net: dict[str, float] = {}

        def add(method, value, sign=1.0) -> None:
            key = method_key(method)
            net[key] = net.get(key, 0.0) + sign * _num(value)

        def dated(stmt, column, hotel_column):
            stmt = stmt.where(column < before)
            if lower is not None:
                stmt = stmt.where(column >= lower)
            if hotel_id is not None:
                stmt = stmt.where(hotel_column == hotel_id)
            return stmt

        # Bron to'lovlari: qaytarimlar manfiy — yig'indi allaqachon sof
        pay = dated(
            select(Payment.payment_method, func.coalesce(func.sum(Payment.amount), 0)),
            Payment.payment_date,
            Payment.hotel_id,
        ).group_by(Payment.payment_method)
        for method, total in (await self.session.execute(pay)).all():
            add(method, total)

        shop_from, shop_to = local_day_bounds(lower, before - timedelta(days=1))
        shop = select(
            ShopSalePayment.payment_method, func.coalesce(func.sum(ShopSalePayment.amount), 0)
        ).where(ShopSalePayment.paid_at < shop_to)
        if shop_from is not None:
            shop = shop.where(ShopSalePayment.paid_at >= shop_from)
        if hotel_id is not None:
            shop = shop.where(ShopSalePayment.hotel_id == hotel_id)
        for method, total in (
            await self.session.execute(shop.group_by(ShopSalePayment.payment_method))
        ).all():
            add(method, total)

        inc = dated(
            select(Income.payment_method, func.coalesce(func.sum(Income.amount), 0)).where(
                Income.kind == KIND_INCOME
            ),
            Income.income_date,
            Income.hotel_id,
        ).group_by(Income.payment_method)
        for method, total in (await self.session.execute(inc)).all():
            add(method, total)

        exp = dated(
            select(Expense.payment_method, func.coalesce(func.sum(Expense.amount), 0)),
            Expense.expense_date,
            Expense.hotel_id,
        ).group_by(Expense.payment_method)
        for method, total in (await self.session.execute(exp)).all():
            add(method, total, -1.0)
        return net

    # ------------------------------------------------ davr harakatlari --

    async def _moves(self, hotel_id, date_from: date, date_to: date):
        moves: dict[tuple[date, str], dict[str, float]] = {}
        sources = {k: {"total": 0.0, "count": 0} for k in (*INFLOWS, *OUTFLOWS)}

        def add(day, method, kind: str, value) -> None:
            amount = _num(value)
            if not amount:
                return
            row = moves.setdefault((day, method_key(method)), {})
            row[kind] = row.get(kind, 0.0) + amount
            sources[kind]["total"] += amount

        def scoped(stmt, column, hotel_column):
            stmt = stmt.where(column >= date_from, column <= date_to)
            if hotel_id is not None:
                stmt = stmt.where(hotel_column == hotel_id)
            return stmt

        positive = case((Payment.amount > 0, Payment.amount), else_=0)
        negative = case((Payment.amount < 0, -Payment.amount), else_=0)
        pay = scoped(
            select(
                Payment.payment_date,
                Payment.payment_method,
                func.coalesce(func.sum(positive), 0),
                func.coalesce(func.sum(negative), 0),
                func.coalesce(func.sum(case((Payment.amount > 0, 1), else_=0)), 0),
                func.coalesce(func.sum(case((Payment.amount < 0, 1), else_=0)), 0),
            ),
            Payment.payment_date,
            Payment.hotel_id,
        ).group_by(Payment.payment_date, Payment.payment_method)
        for day, method, got, back, got_count, back_count in (
            await self.session.execute(pay)
        ).all():
            add(day, method, "payments", got)
            add(day, method, "refunds", back)
            sources["payments"]["count"] += int(got_count or 0)
            sources["refunds"]["count"] += int(back_count or 0)

        # Do'kon: to'langan kun MAHALLIY vaqt bo'yicha (moliya yig'masi kabi)
        shop_from, shop_to = local_day_bounds(date_from, date_to)
        shop = select(
            ShopSalePayment.paid_at,
            ShopSalePayment.payment_method,
            ShopSalePayment.amount,
            ShopSalePayment.sale_id,
        ).where(ShopSalePayment.paid_at >= shop_from, ShopSalePayment.paid_at < shop_to)
        if hotel_id is not None:
            shop = shop.where(ShopSalePayment.hotel_id == hotel_id)
        sales: set = set()
        for paid_at, method, amount, sale_id in (await self.session.execute(shop)).all():
            add(local_date_of(paid_at), method, "shop", amount)
            sales.add(sale_id)
        sources["shop"]["count"] = len(sales)

        inc = scoped(
            select(
                Income.income_date,
                Income.payment_method,
                func.coalesce(func.sum(Income.amount), 0),
                func.count(Income.id),
            ).where(Income.kind == KIND_INCOME),
            Income.income_date,
            Income.hotel_id,
        ).group_by(Income.income_date, Income.payment_method)
        for day, method, total, count in (await self.session.execute(inc)).all():
            add(day, method, "other", total)
            sources["other"]["count"] += int(count or 0)

        exp = scoped(
            select(
                Expense.expense_date,
                Expense.payment_method,
                func.coalesce(func.sum(Expense.amount), 0),
            ),
            Expense.expense_date,
            Expense.hotel_id,
        ).group_by(Expense.expense_date, Expense.payment_method)
        for day, method, total in (await self.session.execute(exp)).all():
            add(day, method, "expenses", total)

        return moves, {
            k: {"total": _r(v["total"]), "count": v["count"]} for k, v in sources.items()
        }

    # ---------------------------------------------------- toifalar --

    async def _categories(self, hotel_id, date_from: date, date_to: date) -> dict:
        def rows_of(result) -> list[dict]:
            merged: dict[str, dict] = {}
            for name, total, count in result:
                key = (name or "").strip() or OTHER_NAME
                row = merged.setdefault(key, {"name": key, "total": 0.0, "count": 0})
                row["total"] += _num(total)
                row["count"] += int(count or 0)
            return sorted(
                ({**row, "total": _r(row["total"])} for row in merged.values()),
                key=lambda row: row["total"],
                reverse=True,
            )

        inc = select(
            Income.category, func.coalesce(func.sum(Income.amount), 0), func.count(Income.id)
        ).where(
            Income.kind == KIND_INCOME,
            Income.income_date >= date_from,
            Income.income_date <= date_to,
        )
        # Qisman to'lov bo'laklari — bitta xarajat (expense_service)
        exp = select(
            Expense.category,
            func.coalesce(func.sum(Expense.amount), 0),
            func.count(func.distinct(func.coalesce(Expense.split_group, Expense.id))),
        ).where(Expense.expense_date >= date_from, Expense.expense_date <= date_to)
        if hotel_id is not None:
            inc = inc.where(Income.hotel_id == hotel_id)
            exp = exp.where(Expense.hotel_id == hotel_id)
        income_rows = rows_of((await self.session.execute(inc.group_by(Income.category))).all())
        expense_rows = rows_of((await self.session.execute(exp.group_by(Expense.category))).all())
        return {"income_categories": income_rows, "expense_categories": expense_rows}
