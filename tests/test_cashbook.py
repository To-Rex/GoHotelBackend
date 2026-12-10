"""Kirim-chiqim va kassa pul aylanmasi (Moliya → Kirim-chiqim).

Ishga tushirish: pytest tests/test_cashbook.py

Nozik joylar:

1. Pul aylanmasi tengligi har doim saqlanadi:
   oxirgi qoldiq = dastlabki qoldiq + kirim − chiqim + tuzatish.
   Dastlabki qoldiq — davrgacha bo'lgan barcha yozuvlardan; "qoldiqni
   belgilash" yozuvi bor to'lov turida hisob o'sha yozuvdan boshlanadi.

2. Kirim — xarajatning ko'zgudagi aksi: NAQD kirim kirituvchining smena
   kassasiga qo'shiladi. "Qoldiqni belgilash" pul harakati emas — kassaga
   ham, kirimlar yig'indisiga ham kirmaydi.

3. Kirim toifalari xarajat toifalaridan mustaqil ro'yxat: bir nom
   ikkalasida ham bo'lishi mumkin, qayta nomlash faqat o'z jadvaliga o'tadi.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.application.services.cash_flow_service import (
    CashFlowService,
    assemble,
    method_key,
    pick_anchors,
)
from app.application.services.expense_category_service import ExpenseCategoryService
from app.application.services.income_service import OPENING_TITLE, IncomeService
from app.application.services.shift_service import plan_cuts
from app.core.database import get_db
from app.core.exceptions import NotFoundException, ValidationException
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.expense import Expense
from app.infrastructure.database.models.expense_category import ExpenseCategory
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.income import Income
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.shop import ShopSalePayment
from app.infrastructure.database.models.user import User
from app.presentation.api.v1 import cashbook
from app.presentation.api.v1._deps import require_active_hotel, require_open_shift
from app.presentation.middleware.auth import get_current_user
from app.shared.expense_categories import (
    COLORS,
    DEFAULT_INCOME_CATEGORIES,
    ICONS,
    MAX_NAME_LENGTH,
    OTHER_NAME,
)
from tests.test_shift_day_cut import CUT_16, CUT_17, START, local, pay, rows_of, spend
from tests.test_shift_methods import T0, service, session_obj


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL = uuid.uuid4()
OTHER_HOTEL = uuid.uuid4()
# Filial aniq beriladi: aks holda yozishda filial ota-hujjatdan qidiriladi
BRANCH = uuid.uuid4()
USER = uuid.uuid4()
ADMIN = {"user_type": "ADMIN", "id": USER, "branch_id": BRANCH, "permissions": []}
D = date(2026, 12, 1)


def day(n: int) -> date:
    return D + timedelta(days=n - 1)


def run(body):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        tables = [
            Hotel.__table__, Branch.__table__, User.__table__, Expense.__table__,
            ExpenseCategory.__table__, Income.__table__, Payment.__table__,
            ShopSalePayment.__table__,
        ]
        # Qaytarim — manfiy to'lov (reservation_service). `amount > 0` cheklovi
        # faqat modelda yozilgan, haqiqiy bazada yo'q — testda ham olib turiladi
        checks = {c for c in Payment.__table__.constraints if isinstance(c, CheckConstraint)}
        Payment.__table__.constraints -= checks
        try:
            async with engine.begin() as conn:
                await conn.run_sync(lambda s: Base.metadata.create_all(s, tables=tables))
        finally:
            Payment.__table__.constraints |= checks
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                await body(session)
        finally:
            await engine.dispose()

    asyncio.run(main())


def payment(amount, when: date, method="CASH", hotel=HOTEL):
    return Payment(
        hotel_id=hotel, branch_id=BRANCH, invoice_id=uuid.uuid4(), payment_number=f"P-{uuid.uuid4().hex[:8]}",
        amount=amount, payment_method=method, payment_date=when, created_by=USER,
        created_at=datetime.combine(when, datetime.min.time(), tzinfo=timezone.utc),
    )


def expense(amount, when: date, method="CASH", category=None, group=None, hotel=HOTEL):
    return Expense(
        hotel_id=hotel, branch_id=BRANCH, title="x", category=category, amount=amount, payment_method=method,
        expense_date=when, created_by=USER, split_group=group,
    )


def income(amount, when: date, method="CASH", category=None, kind="INCOME", hotel=HOTEL, at=None):
    return Income(
        hotel_id=hotel, branch_id=BRANCH, kind=kind, title="k", category=category, amount=amount,
        payment_method=method, income_date=when, created_by=USER,
        **({"created_at": at} if at else {}),
    )


def shop_payment(amount, paid_at: datetime, method="CASH"):
    return ShopSalePayment(
        hotel_id=HOTEL, branch_id=BRANCH, sale_id=uuid.uuid4(), amount=amount, payment_method=method,
        paid_at=paid_at, created_by=USER,
    )


def by_method(result) -> dict:
    return {row["method"]: row for row in result["methods"]}


def balanced(row) -> bool:
    return abs(row["opening"] + row["inflow"] - row["outflow"] + row["adjustment"] - row["closing"]) < 0.005


# ------------------------------------------------------ sof funksiyalar --


def test_method_codes_are_canonical():
    assert method_key("credit_card") == "CARD" and method_key("DEBIT_CARD") == "CARD"
    assert method_key("MOBILE_PAYMENT") == "ONLINE" and method_key("TRANSFER") == "BANK_TRANSFER"
    assert method_key(None) == "OTHER" and method_key("crypto") == "OTHER"


def test_anchor_at_or_before_period_start_is_the_base():
    marks = [(day(1), "CASH", 100.0), (day(3), "CASH", 300.0), (day(3), "CARD", 50.0), (day(5), "CASH", 500.0)]
    base, inner = pick_anchors(marks, day(3))
    # Davr boshidagi kunning belgisi ham "davr boshida amal qiladi"
    assert base == {"CASH": (day(3), 300.0), "CARD": (day(3), 50.0)}
    assert inner == {day(5): {"CASH": 500.0}}


def test_later_mark_on_the_same_day_wins():
    base, _ = pick_anchors([(day(1), "CASH", 100.0), (day(1), "CASH", 250.0)], day(2))
    assert base["CASH"] == (day(1), 250.0)


def test_assemble_keeps_the_balance_identity_day_by_day():
    moves = {
        (day(1), "CASH"): {"payments": 500.0, "expenses": 120.0},
        (day(2), "CASH"): {"shop": 80.0, "other": 40.0, "refunds": 100.0},
        (day(2), "CARD"): {"payments": 300.0},
    }
    out = assemble(day(1), day(3), {"CASH": 1000.0}, moves, {}, {})
    cash, card = out["methods"]
    assert (cash["method"], card["method"]) == ("CASH", "CARD")
    assert cash == {
        "method": "CASH", "opening": 1000.0, "payments": 500.0, "shop": 80.0, "other": 40.0,
        "expenses": 120.0, "refunds": 100.0, "inflow": 620.0, "outflow": 220.0,
        "adjustment": 0.0, "closing": 1400.0, "anchor_date": None,
    }
    assert card["opening"] == 0 and card["closing"] == 300.0
    # Har kun oldingi kunning qoldig'idan davom etadi
    cash_days = [next(r for r in d["rows"] if r["method"] == "CASH") for d in out["days"]]
    assert [(r["opening"], r["inflow"], r["outflow"], r["closing"]) for r in cash_days] == [
        (1000.0, 500.0, 120.0, 1380.0),
        (1380.0, 120.0, 100.0, 1400.0),
        (1400.0, 0.0, 0.0, 1400.0),
    ]
    # Harakatsiz va qoldiqsiz kun-tur juftligi qatorga kirmaydi
    assert [r["method"] for r in out["days"][0]["rows"]] == ["CASH"]


def test_mark_inside_the_period_corrects_the_balance_as_adjustment():
    moves = {(day(1), "CASH"): {"payments": 500.0}, (day(2), "CASH"): {"expenses": 50.0}}
    out = assemble(day(1), day(2), {"CASH": 100.0}, moves, {day(2): {"CASH": 450.0}}, {})
    (cash,) = out["methods"]
    # 1-kun oxiri 600, 2-kun boshida "aslida 450" deb belgilandi: tuzatish −150
    assert cash["adjustment"] == -150.0 and cash["closing"] == 400.0
    assert cash["inflow"] == 500.0 and cash["outflow"] == 50.0  # kirim/chiqimga aralashmaydi
    assert balanced(cash) and cash["anchor_date"] == day(2).isoformat()
    assert out["days"][1]["rows"][0]["opening"] == 450.0


def test_cash_row_is_always_present():
    out = assemble(day(1), day(1), {}, {}, {}, {})
    assert [m["method"] for m in out["methods"]] == ["CASH"]
    assert out["days"] == [{"date": day(1).isoformat(), "rows": []}]


# ------------------------------------------------------- hisobot (baza) --


def test_flow_matches_finance_definitions():
    async def body(session):
        split = uuid.uuid4()
        session.add_all([
            # Davrgacha: naqd 1 000 000 tushum, 200 000 xarajat; karta 300 000
            payment(1_000_000, day(-5)), expense(200_000, day(-4)), payment(300_000, day(-3), "CREDIT_CARD"),
            income(50_000, day(-2), category="Ijara"),
            # Davr: 1—3 dekabr
            payment(400_000, day(1)), payment(-100_000, day(1)),  # qaytarim
            payment(250_000, day(2), "CARD"),
            expense(60_000, day(2), category="Gaz", group=split),
            expense(40_000, day(2), "ONLINE", category="Gaz", group=split),
            expense(30_000, day(3)),
            income(70_000, day(3), category="Ijara"), income(20_000, day(3), "CARD"),
            # Mahalliy 2-dekabr 01:00 (UTC 1-dekabr 20:00) — 2-kunning savdosi
            shop_payment(90_000, datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)),
            # Davrdan keyin va boshqa mehmonxona — kirmaydi
            payment(999, day(4)), payment(777, day(2), hotel=OTHER_HOTEL),
            expense(555, day(2), hotel=OTHER_HOTEL), income(333, day(2), hotel=OTHER_HOTEL),
        ])
        await session.commit()

        out = await CashFlowService(session).build(HOTEL, day(1), day(3))
        rows = by_method(out)
        cash = rows["CASH"]
        assert cash["opening"] == 850_000  # 1 000 000 − 200 000 + 50 000
        assert (cash["payments"], cash["shop"], cash["other"]) == (400_000, 90_000, 70_000)
        assert (cash["expenses"], cash["refunds"]) == (90_000, 100_000)
        assert cash["closing"] == 850_000 + 560_000 - 190_000
        # Eski kod (CREDIT_CARD) o'z kanonik turiga yig'iladi
        assert rows["CARD"]["opening"] == 300_000 and rows["CARD"]["closing"] == 570_000
        assert rows["ONLINE"]["opening"] == 0 and rows["ONLINE"]["closing"] == -40_000
        assert all(balanced(row) for row in out["methods"])

        assert out["sources"] == {
            "payments": {"total": 650_000, "count": 2},
            "shop": {"total": 90_000, "count": 1},
            "other": {"total": 90_000, "count": 2},
            # Qisman to'lovning ikki bo'lagi — bitta xarajat
            "expenses": {"total": 130_000, "count": 2},
            "refunds": {"total": 100_000, "count": 1},
        }
        assert out["income_categories"] == [
            {"name": "Ijara", "total": 70_000, "count": 1},
            {"name": OTHER_NAME, "total": 20_000, "count": 1},
        ]
        assert out["expense_categories"] == [
            {"name": "Gaz", "total": 100_000, "count": 1},
            {"name": OTHER_NAME, "total": 30_000, "count": 1},
        ]
        # Do'kon savdosi mahalliy kunga tushgan
        second = next(r for r in out["days"][1]["rows"] if r["method"] == "CASH")
        assert second["inflow"] == 90_000 and second["outflow"] == 60_000

    run(body)


def test_opening_mark_restarts_the_balance_from_its_day():
    async def body(session):
        session.add_all([
            payment(5_000_000, day(-30)),  # belgidan oldin — qoldiqqa kirmaydi
            income(700_000, day(-10), kind="OPENING"),
            payment(100_000, day(-10)),  # belgi kunining harakati kiradi
            expense(30_000, day(-5)),
            payment(8_000_000, day(-30), "CARD"),  # kartada belgi yo'q — hammasi kiradi
            payment(50_000, day(1)),
        ])
        await session.commit()
        out = by_method(await CashFlowService(session).build(HOTEL, day(1), day(2)))
        assert out["CASH"]["opening"] == 770_000 and out["CASH"]["closing"] == 820_000
        assert out["CASH"]["anchor_date"] == day(-10).isoformat()
        assert out["CARD"]["opening"] == 8_000_000 and out["CARD"]["anchor_date"] is None
        # Belgi KIRIM emas
        assert out["CASH"]["other"] == 0 and out["CASH"]["inflow"] == 50_000

    run(body)


def test_mark_on_the_first_day_is_the_opening_balance_itself():
    async def body(session):
        session.add_all([
            payment(5_000_000, day(-1)),
            income(0, day(1), kind="OPENING"),  # "kassa bo'sh edi"
            payment(40_000, day(1)),
        ])
        await session.commit()
        (cash,) = (await CashFlowService(session).build(HOTEL, day(1), day(1)))["methods"]
        assert (cash["opening"], cash["closing"], cash["adjustment"]) == (0, 40_000, 0)

    run(body)


def test_mark_inside_the_period_shows_the_difference():
    async def body(session):
        session.add_all([
            payment(100_000, day(1)),
            income(60_000, day(2), kind="OPENING"),
            expense(10_000, day(2)),
        ])
        await session.commit()
        (cash,) = (await CashFlowService(session).build(HOTEL, day(1), day(2)))["methods"]
        assert cash["adjustment"] == -40_000 and cash["closing"] == 50_000 and balanced(cash)

    run(body)


# --------------------------------------------------------------- kirim --


def test_income_is_saved_with_its_category_spelling_and_local_date():
    async def body(session):
        session.add(User(id=USER, hotel_id=HOTEL, username="ali", first_name="Ali", last_name="Valiyev",
                         phone="+998900000000", password_hash="x", user_type="ADMIN"))
        await session.commit()
        svc = IncomeService(session)
        await ExpenseCategoryService(session, "income").list_categories(HOTEL)  # standart ro'yxat
        row = await svc.create(HOTEL, {"title": "  Zal ijarasi ", "amount": 250000, "category": "ijara",
                                       "payment_method": "CARD", "notes": " "}, ADMIN)
        assert row["title"] == "Zal ijarasi" and row["category"] == "Ijara"
        assert row["kind"] == "INCOME" and row["payment_method"] == "CARD" and row["notes"] is None
        assert row["created_by_name"] == "Ali Valiyev" and row["income_date"]

        mark = await svc.create(HOTEL, {"kind": "OPENING", "amount": 0, "title": "nima bo'lsa ham",
                                        "category": "Ijara", "income_date": day(1)}, ADMIN)
        assert mark["title"] == OPENING_TITLE and mark["category"] is None and mark["amount"] == 0

        listed = await svc.list(HOTEL, day(1), day(1))
        assert [r["id"] for r in listed] == [mark["id"]]
        assert await svc.list(OTHER_HOTEL) == []

    run(body)


def test_income_validation():
    async def body(session):
        svc = IncomeService(session)
        with pytest.raises(ValidationException):
            await svc.create(HOTEL, {"title": "x", "amount": 0}, ADMIN)
        with pytest.raises(ValidationException):
            await svc.create(HOTEL, {"title": "  ", "amount": 10}, ADMIN)
        with pytest.raises(ValidationException):
            await svc.create(HOTEL, {"kind": "OPENING", "amount": -1}, ADMIN)

    run(body)


def test_income_delete_is_scoped_to_the_hotel():
    async def body(session):
        row = income(10_000, day(1))
        session.add(row)
        await session.commit()
        svc = IncomeService(session)
        with pytest.raises(NotFoundException):
            await svc.delete(OTHER_HOTEL, row.id)
        await svc.delete(HOTEL, row.id)
        with pytest.raises(NotFoundException):
            await svc.delete(HOTEL, row.id)

    run(body)


# ------------------------------------------------------------ toifalar --


def test_default_income_categories_are_valid():
    names = [name for name, _i, _c in DEFAULT_INCOME_CATEGORIES]
    assert len({n.casefold() for n in names}) == len(names) and names[-1] == OTHER_NAME
    for name, icon, color in DEFAULT_INCOME_CATEGORIES:
        assert 0 < len(name) <= MAX_NAME_LENGTH and icon in ICONS and color in COLORS


def test_income_categories_are_a_separate_list():
    async def body(session):
        expenses = ExpenseCategoryService(session)
        incomes = ExpenseCategoryService(session, "income")
        expense_names = [c["name"] for c in await expenses.list_categories(HOTEL)]
        income_rows = await incomes.list_categories(HOTEL)
        assert [c["name"] for c in income_rows] == [n for n, _i, _c in DEFAULT_INCOME_CATEGORIES]
        assert {c["kind"] for c in income_rows} == {"income"}
        # Xarajat ro'yxati o'zgarmagan; "Boshqa" ikkalasida ham bor
        assert "Ijara" not in expense_names and OTHER_NAME in expense_names
        assert [c["name"] for c in await expenses.list_categories(HOTEL)] == expense_names

        # Bir nom ikki ro'yxatda mustaqil yashaydi
        await expenses.create(HOTEL, {"name": "Ijara"}, ADMIN)
        session.add_all([expense(10_000, day(1), category="Ijara"), income(70_000, day(1), category="Ijara")])
        await session.flush()
        rent = next(c for c in await incomes.list_categories(HOTEL) if c["name"] == "Ijara")
        assert (rent["usage_count"], rent["usage_total"]) == (1, 70_000)

        # Qayta nomlash faqat kirimlarga o'tadi
        renamed = await incomes.update(HOTEL, uuid.UUID(rent["id"]), {"name": "Zal ijarasi"}, ADMIN)
        assert renamed["renamed_expenses"] == 1
        await session.flush()
        session.expire_all()
        assert [e.category for e in (await session.execute(Expense.__table__.select())).all()] == ["Ijara"]
        assert [i.category for i in (await session.execute(Income.__table__.select())).all()] == ["Zal ijarasi"]

        # Boshqa ro'yxatning toifasi bu yerdan ko'rinmaydi
        with pytest.raises(NotFoundException):
            await expenses.delete(HOTEL, uuid.UUID(rent["id"]), ADMIN)
        with pytest.raises(ValidationException):
            ExpenseCategoryService(session, "boshqa")

    run(body)


# ------------------------------------------------------- smena kassasi --


def test_cash_income_increases_the_shift_drawer():
    s = session_obj(end=T0 + timedelta(hours=8), opening=100000)
    svc = service(
        payments=[("CASH", 300000)],
        expenses=[("CASH", 25000)],
        incomes=[("CASH", 70000), ("CARD", 40000)],
    )
    out = asyncio.run(svc.cash_breakdown(s))
    assert out["incomes_cash"] == Decimal("70000")  # kartadagi kirim kassaga tushmaydi
    assert out["expected_cash"] == Decimal("445000")  # 100k + 300k + 70k − 25k
    cash = next(r for r in out["methods"] if r["method"] == "CASH")
    # Tushum (to'lov + do'kon) ta'rifi o'zgarmagan — kirim alohida
    assert (cash["income"], cash["incomes"], cash["expenses"]) == (300000.0, 70000.0, 25000.0)
    assert out["non_cash_income"] == 0.0
    # Faqat haqiqiy kirimlar so'ralgan ("qoldiqni belgilash" emas)
    assert any("FROM incomes" in sql and "incomes.kind" in sql for sql in svc.session.sql)


def test_drawer_without_incomes_is_unchanged():
    s = session_obj(end=T0 + timedelta(hours=8), opening=100000)
    out = asyncio.run(service(payments=[("CASH", 300000)], expenses=[("CASH", 25000)]).cash_breakdown(s))
    assert out["incomes_cash"] == 0 and out["expected_cash"] == Decimal("375000")


def test_cut_plan_counts_income_on_its_day():
    moves = [
        pay(500_000, local(15, 14)),
        ("incomes", moves_user := pay(0, START)[1], "CASH", 200_000, local(16, 11)),
        spend(50_000, local(16, 20)),
        ("incomes", moves_user, "CARD", 90_000, local(16, 12)),
    ]
    first, second = plan_cuts(Decimal("0"), [CUT_16, CUT_17], rows_of(moves), START)
    assert first["expected_cash"] == 500_000 and first["incomes_cash"] == 0
    assert second["day_cash"] == 150_000 and second["expected_cash"] == 650_000
    assert second["incomes_cash"] == 200_000 and second["expenses_cash"] == 50_000


# -------------------------------------------------------------- ruxsat --


def client(user_type="EMPLOYEE", permissions=()):
    app = FastAPI()
    app.include_router(cashbook.router, prefix="/cashbook")

    async def user():
        return {"id": str(USER), "user_type": user_type, "hotel_id": HOTEL, "permissions": list(permissions)}

    class Empty:
        def all(self):
            return []

    class NoDb:
        async def execute(self, stmt):
            return Empty()

    async def db():
        yield NoDb()

    async def nothing():
        return None

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[require_active_hotel] = nothing
    app.dependency_overrides[require_open_shift] = nothing
    return TestClient(app)


FLOW = "/cashbook/flow?date_from=2026-12-01&date_to=2026-12-03"


@pytest.mark.parametrize(
    "user_type, permissions, status",
    [
        ("ADMIN", [], 200),
        ("SUPER_ADMIN", [], 200),
        ("EMPLOYEE", ["finance.view"], 200),
        ("EMPLOYEE", ["shift.force_close"], 403),
        ("EMPLOYEE", ["reservation.create", "expense.delete"], 403),
    ],
)
def test_cashbook_needs_finance_view(user_type, permissions, status):
    api = client(user_type, permissions)
    assert api.get(FLOW).status_code == status
    assert api.get("/cashbook/incomes").status_code == status


def test_income_delete_needs_expense_delete():
    income_id = uuid.uuid4()
    assert client("EMPLOYEE", ["finance.view"]).delete(f"/cashbook/incomes/{income_id}").status_code == 403


def test_flow_rejects_bad_ranges():
    api = client("ADMIN")
    # Ilovada bu xatolar 4xx javobga aylanadi (umumiy xato ishlovchisi)
    with pytest.raises(ValidationException):
        api.get("/cashbook/flow?date_from=2026-12-03&date_to=2026-12-01")
    with pytest.raises(ValidationException):
        api.get("/cashbook/flow?date_from=2025-01-01&date_to=2026-12-01")
    assert api.get("/cashbook/flow").status_code == 422


def test_income_body_is_validated():
    api = client("ADMIN")
    assert api.post("/cashbook/incomes", json={"title": "x", "amount": -5}).status_code == 422
    assert api.post("/cashbook/incomes", json={"title": "x", "amount": 5, "payment_method": "BTC"}).status_code == 422
    assert api.post("/cashbook/incomes", json={"title": "x", "amount": 5, "kind": "EXPENSE"}).status_code == 422
