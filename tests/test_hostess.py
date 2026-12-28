"""Hostes — mijoz kirdi, mijoz chiqdi, xona tozalandi.

Ishga tushirish: pytest tests/test_hostess.py

Nozik joylar:

1. Hostes FAQAT uch narsani qila oladi va har biri alohida ruxsat. Ro'yxat
   javobida pul yo'q (narx, to'lov, qarz miqdori) — faqat "qarzi bor" belgisi.
2. Amallar qabulxona/farrosh yo'lidan o'tadi: kirish — check-in qoidalari
   bilan, chiqish — "mehmon chiqmoqda" jarayoni (xona tozalashga, farroshga
   vazifa), tozalash — vazifani yakunlash (bron shu yerda yopiladi).
3. Qarz hostesni to'xtatmaydi (u pul olmaydi) — kassirlar darhol xabar oladi.
4. Hostes farrosh emas: unga tozalash vazifasi biriktirilmaydi.
5. Tozalashni farrosh yakunlasa, filial hosteslari bildirishnoma oladi —
   xona haqiqatan tozalashdan chiqqanda, bir marta, o'zi yopganidan tashqari.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.infrastructure.database.models  # noqa: F401 — barcha jadvallar
from app.application.services import debt_reminder_service as reminders
from app.application.services import hostess_service
from app.application.services import automation_service
from app.application.services.cleaner_assignment import ROLE_STAFF, classify_role
from app.application.services.housekeeping_service import HousekeepingService
from app.application.services.notification_service import NotificationService
from app.application.services.hostess_service import (
    CHECK_IN_CODE,
    CHECK_OUT_CODE,
    HOSTESS_CODES,
    ROOM_CLEAN_CODE,
    HostessService,
    allowed_codes,
)
from app.core.database import get_db
from app.core.exceptions import AppException, ConflictException, ValidationException
from app.main import app_exception_handler
from app.infrastructure.database.models.audit_log import AuditLog
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.floor import Floor
from app.infrastructure.database.models.guest import Guest
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.housekeeping import HousekeepingTask
from app.infrastructure.database.models.notification import Notification
from app.infrastructure.database.models.permission import Permission, UserPermission
from app.infrastructure.database.models.reservation import Reservation
from app.infrastructure.database.models.room import Room
from app.infrastructure.database.models.room_type import RoomType
from app.infrastructure.database.models.user import User
from app.infrastructure.tenant.branch_scope import set_branch_scope
from app.presentation.api.v1 import hostess as hostess_api
from app.presentation.api.v1 import permissions as permissions_api
from app.presentation.api.v1._deps import require_active_hotel
from app.presentation.middleware.auth import get_current_user
from app.shared.utils import hotel_today


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, BRANCH, OTHER_BRANCH = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
HOSTESS, CLEANER = uuid.uuid4(), uuid.uuid4()
FLOOR, ROOM_TYPE, GUEST = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
ALL = set(HOSTESS_CODES)
TODAY = hotel_today()


class World:
    """Sinov mehmonxonasi: xona va bron yasash uchun qisqa yo'llar."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.service = HostessService(session)
        self.count = 0

    async def room(self, number: str, status: str = "AVAILABLE", branch=BRANCH) -> Room:
        room = Room(
            id=uuid.uuid4(), hotel_id=HOTEL, branch_id=branch, floor_id=FLOOR,
            room_type_id=ROOM_TYPE, room_number=number, base_price=100_000,
            current_status=status,
        )
        self.session.add(room)
        await self.session.flush()
        return room

    async def booking(
        self, room: Room, status: str = "CONFIRMED", *, starts=TODAY, nights=1,
        paid=100_000, branch=BRANCH,
    ) -> Reservation:
        self.count += 1
        total = 100_000 * nights
        reservation = Reservation(
            id=uuid.uuid4(), hotel_id=HOTEL, branch_id=branch,
            reservation_number=f"R-{self.count}", guest_id=GUEST, room_id=room.id,
            booking_type="DAILY", check_in_date=starts,
            check_out_date=starts + timedelta(days=nights), adults=2, children=1,
            status=status, total_amount=total, paid_amount=paid,
            payment_status="PAID" if paid >= total else "UNPAID",
            discount_amount=0, discount_percent=0, created_by=HOSTESS,
        )
        self.session.add(reservation)
        await self.session.flush()
        return reservation

    async def task(self, room: Room, **fields) -> HousekeepingTask:
        task = HousekeepingTask(**{
            "id": uuid.uuid4(), "hotel_id": HOTEL, "branch_id": BRANCH, "room_id": room.id,
            "task_type": "CLEANING", "status": "OPEN", "priority": "HIGH",
            "created_by": HOSTESS, **fields,
        })
        self.session.add(task)
        await self.session.flush()
        return task

    async def user(self, name: str, **fields) -> uuid.UUID:
        user = User(**{
            "id": uuid.uuid4(), "hotel_id": HOTEL, "branch_id": BRANCH, "user_type": "EMPLOYEE",
            "username": name.lower(), "first_name": name, "last_name": "A",
            "password_hash": "x", "status": "ACTIVE", **fields,
        })
        self.session.add(user)
        await self.session.flush()
        return user.id

    async def grant(self, user_id: uuid.UUID, *codes: str) -> None:
        for code in codes:
            permission = (
                await self.session.execute(select(Permission).where(Permission.code == code))
            ).scalar_one_or_none()
            if permission is None:
                permission = Permission(id=uuid.uuid4(), name=code, code=code, module="hostess")
                self.session.add(permission)
            self.session.add(UserPermission(
                id=uuid.uuid4(), user_id=user_id, permission_id=permission.id,
                hotel_id=HOTEL, granted_by=HOSTESS,
            ))
        await self.session.flush()

    async def cleaned_notes(self) -> list[tuple]:
        """Hosteslarga ketgan "xona tozalandi" xabarlari: (kimga, sarlavha, matn, xona)."""
        rows = await self.session.execute(
            select(Notification)
            .where(Notification.entity_type == hostess_service.ROOM_CLEANED_TYPE)
            .order_by(Notification.created_at)
        )
        return [(n.user_id, n.title, n.body, n.entity_id) for n in rows.scalars().all()]

    async def audits(self) -> list[str]:
        rows = await self.session.execute(select(AuditLog.action).order_by(AuditLog.created_at))
        return [row[0] for row in rows.all()]


def run(body):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                session.add(Hotel(id=HOTEL, name="Grand", code="GR", stars=3, status="ACTIVE", settings={}))
                for branch_id, code, main in ((BRANCH, "M", True), (OTHER_BRANCH, "F", False)):
                    session.add(Branch(
                        id=branch_id, hotel_id=HOTEL, name=code, code=code,
                        is_main_branch=main, settings={},
                    ))
                for user_id, name in ((HOSTESS, "Nilufar"), (CLEANER, "Zarina")):
                    session.add(User(
                        id=user_id, hotel_id=HOTEL, branch_id=BRANCH, user_type="EMPLOYEE",
                        username=name.lower(), first_name=name, last_name="A",
                        password_hash="x", status="ACTIVE",
                    ))
                session.add(Floor(id=FLOOR, hotel_id=HOTEL, branch_id=BRANCH, floor_number=1))
                session.add(RoomType(id=ROOM_TYPE, hotel_id=HOTEL, name="Standart", capacity=2, base_price=100_000))
                session.add(Guest(id=GUEST, hotel_id=HOTEL, first_name="Ali", last_name="Valiyev", phone="+998901234567"))
                await session.flush()
                # Har so'rov bitta filial ichida — haqiqiy so'rovdagidek
                set_branch_scope(session, HOTEL, BRANCH)
                return await body(World(session))
        finally:
            await engine.dispose()

    return asyncio.run(main())


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """Push va farrosh tanlash — bu yerda sinalmaydi (o'z testlari bor)."""
    from app.application.services import reservation_service as rs

    async def no_push(*_args, **_kwargs):
        return None

    async def no_cleaner(*_args, **_kwargs):
        return rs.CleanerAssignment(mode=rs.ASSIGN_MODE_QUEUE, assignee=None, notify=())

    monkeypatch.setattr(rs, "notify_cleaners", no_push)
    monkeypatch.setattr(rs, "resolve_assignment", no_cleaner)


def money_keys(value, path="") -> list[str]:
    """Javobdagi pulga oid kalitlar (`has_debt` — ha/yo'q, u mumkin)."""
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            if key != "has_debt" and any(
                word in key for word in ("amount", "price", "total", "paid", "debt", "payment", "discount")
            ):
                found.append(f"{path}.{key}")
            found += money_keys(item, f"{path}.{key}")
        return found
    if isinstance(value, list):
        return [k for i, item in enumerate(value) for k in money_keys(item, f"{path}[{i}]")]
    return []


# --------------------------------------------------------------- ruxsatlar --


def test_each_action_is_a_separate_permission():
    employee = lambda *codes: {"user_type": "EMPLOYEE", "permissions": list(codes)}  # noqa: E731
    assert allowed_codes(employee(CHECK_IN_CODE, "room.view")) == {CHECK_IN_CODE}
    assert allowed_codes(employee("reservation.update", "housekeeping.task.update")) == set()
    assert allowed_codes({"user_type": "ADMIN", "permissions": []}) == ALL


def test_codes_are_the_same_in_seed_and_migration():
    root = pathlib.Path(__file__).resolve().parents[1]

    def load(path):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    migration = load(next((root / "alembic" / "versions").glob("*_hostess_permissions.py")))
    seed = load(root / "scripts" / "seed_permissions.py")
    assert [row[0] for row in migration.PERMISSIONS] == list(HOSTESS_CODES)
    assert [row[0] for row in seed.PERMISSIONS if row[2] == "hostess"] == list(HOSTESS_CODES)


def test_hostess_is_not_a_cleaner_and_a_manager_may_grant_the_role():
    # Farrosh sanalmaydi — tozalash vazifasi unga biriktirilmaydi
    assert classify_role(HOSTESS_CODES) == ROLE_STAFF
    assert all(permissions_api._is_manager_assignable(code) for code in HOSTESS_CODES)


# ------------------------------------------------------------------ ro'yxat --


def test_board_lists_what_can_be_confirmed_and_never_money():
    async def body(w: World):
        ready = await w.room("9", "RESERVED")
        busy = await w.room("10", "CLEANING")
        await w.booking(ready)
        await w.booking(busy)
        await w.booking(await w.room("11", "RESERVED"), starts=TODAY + timedelta(days=1))
        await w.booking(await w.room("12", "OCCUPIED"), "CHECKED_IN", paid=0)
        await w.booking(await w.room("13", "OCCUPIED"), "CHECKED_IN", starts=TODAY - timedelta(days=3))
        await w.task(busy, assigned_to=CLEANER, status="IN_PROGRESS", progress=40)

        board = await w.service.board(HOTEL, ALL)
        assert board["can"] == {"check_in": True, "check_out": True, "room_clean": True}
        # Kelajakdagi bron yo'q; xona raqami tabiiy tartibda (9, keyin 10)
        assert [(a["room_number"], a["ready"]) for a in board["arrivals"]] == [("9", True), ("10", False)]
        assert board["arrivals"][0]["guest_name"] == "Ali Valiyev" and board["arrivals"][0]["guests"] == 3
        # Kechikkan mehmon birinchi; to'lamagan — belgi bilan, summasiz
        assert [(g["room_number"], g["is_overdue"], g["has_debt"]) for g in board["in_house"]] == [
            ("13", True, False), ("12", False, True),
        ]
        assert board["cleaning"] == [{
            "room_id": str(busy.id), "room_number": "10", "room_status": "CLEANING",
            "task_status": "IN_PROGRESS", "progress": 40, "cleaner_name": "Zarina A",
            "started_at": None,
        }]
        assert money_keys(board) == []
        assert "phone" not in str(board)

    run(body)


def test_board_shows_only_the_sections_the_employee_may_act_on():
    async def body(w: World):
        await w.booking(await w.room("1", "RESERVED"))
        await w.booking(await w.room("2", "OCCUPIED"), "CHECKED_IN")
        await w.room("3", "CLEANING")
        board = await w.service.board(HOTEL, {ROOM_CLEAN_CODE})
        assert board["can"] == {"check_in": False, "check_out": False, "room_clean": True}
        assert board["arrivals"] == [] and board["in_house"] == []
        assert [c["room_number"] for c in board["cleaning"]] == ["3"]
        assert board["cleaning"][0]["task_status"] is None

    run(body)


def test_board_stays_inside_the_branch():
    async def body(w: World):
        set_branch_scope(w.session, None, None)
        other_floor = Floor(id=uuid.uuid4(), hotel_id=HOTEL, branch_id=OTHER_BRANCH, floor_number=1)
        w.session.add(other_floor)
        room = Room(
            id=uuid.uuid4(), hotel_id=HOTEL, branch_id=OTHER_BRANCH, floor_id=other_floor.id,
            room_type_id=ROOM_TYPE, room_number="77", base_price=1, current_status="CLEANING",
        )
        w.session.add(room)
        await w.session.flush()
        await w.booking(room, "CHECKED_IN", branch=OTHER_BRANCH)
        set_branch_scope(w.session, HOTEL, BRANCH)

        board = await w.service.board(HOTEL, ALL)
        assert board["arrivals"] == board["in_house"] == board["cleaning"] == []
        with pytest.raises(AppException) as error:
            await w.service.cleaned(room.id, HOTEL, HOSTESS)
        assert error.value.error_code == "ROOM_NOT_FOUND"

    run(body)


# ------------------------------------------------------------------ amallar --


def test_guest_arrived():
    async def body(w: World):
        room = await w.room("5", "RESERVED")
        reservation = await w.booking(room)
        result = await w.service.arrived(reservation.id, HOTEL, HOSTESS)
        assert result == {
            "reservation_id": str(reservation.id), "reservation_number": "R-1",
            "room_number": "5", "status": "CHECKED_IN",
        }
        assert reservation.status == "CHECKED_IN" and room.current_status == "OCCUPIED"
        assert await w.audits() == ["HOSTESS_CHECK_IN"]

        # Xona tayyor emas (oldingi mehmondan keyin tozalanmoqda) — rad etiladi
        waiting = await w.booking(await w.room("6", "CLEANING"))
        with pytest.raises(ValidationException) as error:
            await w.service.arrived(waiting.id, HOTEL, HOSTESS)
        assert error.value.error_code == "ROOM_NOT_READY" and waiting.status == "CONFIRMED"

    run(body)


def test_guest_departed_then_room_cleaned_closes_the_booking():
    async def body(w: World):
        room = await w.room("7", "OCCUPIED")
        reservation = await w.booking(room, "CHECKED_IN")

        left = await w.service.departed(reservation.id, HOTEL, HOSTESS)
        assert left["room_status"] == "CLEANING" and left["has_debt"] is False
        # Bron hali yopilmagan — xona tozalangach yopiladi ("mehmon chiqmoqda" yo'li)
        assert reservation.status == "CHECKED_IN" and reservation.checkout_requested_at is not None
        task = (await w.session.execute(select(HousekeepingTask))).scalar_one()
        assert (task.task_type, task.status, task.reservation_id) == ("CLEANING", "OPEN", reservation.id)

        board = await w.service.board(HOTEL, ALL)
        assert board["in_house"] == [] and [c["room_number"] for c in board["cleaning"]] == ["7"]

        with pytest.raises(ConflictException) as error:
            await w.service.departed(reservation.id, HOTEL, HOSTESS)
        assert error.value.error_code == "CHECKOUT_ALREADY_REQUESTED"

        done = await w.service.cleaned(room.id, HOTEL, HOSTESS)
        assert done == {
            "room_id": str(room.id), "room_number": "7", "room_status": "AVAILABLE",
            "completed_tasks": 1,
        }
        assert task.status == "COMPLETED" and reservation.status == "CHECKED_OUT"
        assert await w.audits() == ["HOSTESS_CHECK_OUT", "HOSTESS_ROOM_CLEAN"]

        with pytest.raises(ConflictException) as error:
            await w.service.cleaned(room.id, HOTEL, HOSTESS)
        assert error.value.error_code == "ROOM_NOT_CLEANING"

    run(body)


def test_departure_needs_a_checked_in_guest():
    async def body(w: World):
        reservation = await w.booking(await w.room("8", "RESERVED"))
        with pytest.raises(ConflictException) as error:
            await w.service.departed(reservation.id, HOTEL, HOSTESS)
        assert error.value.error_code == "NOT_CHECKED_IN"
        assert reservation.checkout_requested_at is None

    run(body)


def test_debt_does_not_stop_the_hostess_but_cashiers_are_told(monkeypatch):
    calls = []

    async def capture(_session, reservation, debt, room_number, *, event, actor_id):
        calls.append((event, actor_id, room_number, float(debt["total_debt"])))

    monkeypatch.setattr(reminders, "notify_checkout_with_debt", capture)

    async def body(w: World):
        reservation = await w.booking(await w.room("14", "OCCUPIED"), "CHECKED_IN", paid=30_000)
        left = await w.service.departed(reservation.id, HOTEL, HOSTESS)
        assert left["has_debt"] is True and money_keys(left) == []
        assert reservation.debt_ack_at is None  # qarzni hostes "tan olmaydi"
        assert calls == [("hostess", HOSTESS, "14", 70_000.0)]

    run(body)


def test_debt_message_names_the_hostess(monkeypatch):
    sent = []

    async def fake_send(_session, _hotel, targets, title, body, entity_type, entity_id):
        sent.append((title, body, entity_type))

    async def fake_recipients(_session, _hotel, _branch=None):
        return {CLEANER}

    async def fake_names(_session, _reservation):
        return "Ali Valiyev", "14"

    class Session:
        async def get(self, _model, _key):
            return SimpleNamespace(first_name="Nilufar", last_name="A")

    monkeypatch.setattr(reminders, "_send", fake_send)
    monkeypatch.setattr(reminders, "recipients", fake_recipients)
    monkeypatch.setattr(reminders, "_guest_and_room", fake_names)
    reservation = SimpleNamespace(id=uuid.uuid4(), hotel_id=HOTEL, branch_id=BRANCH, debt_ack_note=None)
    debt = {"total_debt": 70_000, "items": [{"kind": "room", "amount": 70_000}]}
    asyncio.run(reminders.notify_checkout_with_debt(
        Session(), reservation, debt, "14", event="hostess", actor_id=HOSTESS
    ))
    title, body, entity_type = sent[0]
    assert title == "Qarzdor mehmon chiqdi" and entity_type == reminders.TYPE_CLEANER
    assert body.startswith("Hostes Nilufar A: ") and "70 000 so'm" in body and "Farrosh" not in body


def test_room_cleaned_without_a_task_and_with_other_work():
    async def body(w: World):
        # Vazifasiz qolgan xona — hostes baribir bo'shata oladi
        orphan = await w.room("20", "CLEANING")
        assert (await w.service.cleaned(orphan.id, HOTEL, HOSTESS))["room_status"] == "AVAILABLE"

        # Kelgusi kunga qo'yilgan tozalash bugungi tasdiq bilan yopilmaydi
        later = await w.room("21", "CLEANING")
        future = await w.task(later, scheduled_date=TODAY + timedelta(days=2))
        today = await w.task(later, scheduled_date=TODAY)
        result = await w.service.cleaned(later.id, HOTEL, HOSTESS)
        assert result["completed_tasks"] == 1 and result["room_status"] == "AVAILABLE"
        assert (today.status, future.status) == ("COMPLETED", "OPEN")

        # Ta'mir hali ochiq — xona "Bo'sh" emas, "Ta'mirda" bo'ladi
        broken = await w.room("22", "CLEANING")
        await w.task(broken)
        await w.task(broken, task_type="MAINTENANCE")
        assert (await w.service.cleaned(broken.id, HOTEL, HOSTESS))["room_status"] == "MAINTENANCE"

    run(body)


# ------------------------------------------ farrosh tugatdi — hostes biladi --

FREE = "Xona bo'sh — mehmon qabul qilish mumkin"


def test_hostess_is_told_when_the_cleaner_finishes():
    async def body(w: World):
        await w.grant(HOSTESS, CHECK_IN_CODE)  # hostes ruxsatidan bittasi ham yetadi
        # Olmaydiganlar: boshqa filial, administrator, ishdan ketgan, o'zi yakunlagan
        await w.grant(await w.user("Kamola", branch_id=OTHER_BRANCH), *HOSTESS_CODES)
        await w.grant(await w.user("Sardor", user_type="ADMIN"), *HOSTESS_CODES)
        await w.grant(await w.user("Dilnoza", status="INACTIVE"), ROOM_CLEAN_CODE)
        await w.grant(CLEANER, ROOM_CLEAN_CODE)

        room = await w.room("7", "CLEANING")
        task = await w.task(room, assigned_to=CLEANER)
        housekeeping = HousekeepingService(w.session)
        await housekeeping.update_task_status(task.id, HOTEL, "COMPLETED", CLEANER)
        assert await w.cleaned_notes() == [
            (HOSTESS, "7-xona tozalandi", f"Farrosh Zarina A tozalashni yakunladi. {FREE}", room.id)
        ]
        # Takroriy "yakunlandi" — ikkinchi xabar yo'q
        await housekeeping.update_task_status(task.id, HOTEL, "COMPLETED", CLEANER)
        assert len(await w.cleaned_notes()) == 1

    run(body)


def test_message_waits_for_the_last_cleaning_and_skips_the_hostess_who_confirmed():
    async def body(w: World):
        colleague = await w.user("Kamola")
        await w.grant(HOSTESS, *HOSTESS_CODES)
        await w.grant(colleague, ROOM_CLEAN_CODE)
        room = await w.room("21", "CLEANING")
        first = await w.task(room, assigned_to=CLEANER)
        await w.task(room, task_type="DEEP_CLEANING")

        await HousekeepingService(w.session).update_task_status(first.id, HOTEL, "COMPLETED", CLEANER)
        # Xonada yana tozalash bor — hali "tozalandi" emas
        assert room.current_status == "CLEANING" and await w.cleaned_notes() == []

        # Oxirgisini hostes o'zi tasdiqladi: unga xabar yo'q, hamkasbiga bor
        await w.service.cleaned(room.id, HOTEL, HOSTESS)
        assert await w.cleaned_notes() == [
            (colleague, "21-xona tozalandi", f"Yakunladi: Nilufar A. {FREE}", room.id)
        ]

    run(body)


def test_automatic_closing_tells_the_hostess_and_says_it_was_automatic():
    async def body(w: World):
        await w.grant(HOSTESS, CHECK_OUT_CODE)
        room = await w.room("9", "CLEANING")
        task = await w.task(room)  # vazifani hostesning "mijoz chiqdi"si yaratgan
        # Rejalashtiruvchi yopganda `user_id` — vazifani yaratgan odam: u
        # yopgan emas, shuning uchun xabardan chetda qolmaydi
        await HousekeepingService(w.session).update_task_status(
            task.id, HOTEL, "COMPLETED", task.created_by, automatic=True
        )
        assert await w.cleaned_notes() == [
            (HOSTESS, "9-xona tozalandi", f"Vazifa vaqti tugab, avtomatik yopildi. {FREE}", room.id)
        ]

    run(body)
    source = pathlib.Path(automation_service.__file__).read_text(encoding="utf-8")
    assert '"COMPLETED", task.created_by, automatic=True' in source


def test_message_says_what_state_the_room_is_left_in():
    async def body(w: World):
        await w.grant(HOSTESS, ROOM_CLEAN_CODE)
        housekeeping = HousekeepingService(w.session)

        # Mehmon turgan xona (kundalik tozalash) — xona holati o'zgarmaydi
        stay = await w.room("30", "OCCUPIED")
        task = await w.task(stay, assigned_to=CLEANER)
        await housekeeping.update_task_status(task.id, HOTEL, "COMPLETED", CLEANER)
        # Tozalash tugadi, ta'mir hali ochiq
        broken = await w.room("31", "CLEANING")
        cleaning = await w.task(broken, assigned_to=CLEANER)
        repair = await w.task(broken, task_type="MAINTENANCE")
        await housekeeping.update_task_status(cleaning.id, HOTEL, "COMPLETED", CLEANER)
        assert [(title, text.split(". ", 1)[1]) for _, title, text, _ in await w.cleaned_notes()] == [
            ("30-xona tozalandi", "Xonada mehmon bor"),
            ("31-xona tozalandi", "Xonada ta'mir davom etmoqda — hali bo'sh emas"),
        ]

        # Tozalash emas (ta'mir) va bekor qilingan tozalash — xabar yo'q
        await housekeeping.update_task_status(repair.id, HOTEL, "COMPLETED", CLEANER)
        cancelled = await w.task(await w.room("32", "CLEANING"), assigned_to=CLEANER)
        await housekeeping.update_task_status(cancelled.id, HOTEL, "CANCELLED", CLEANER)
        assert len(await w.cleaned_notes()) == 2

    run(body)


def test_failed_message_never_breaks_the_cleaning(monkeypatch):
    real, calls = NotificationService.notify, []

    async def second_one_fails(self, **fields):
        calls.append(fields["user_id"])
        if len(calls) > 1:
            raise RuntimeError("bildirishnoma yozilmadi")
        return await real(self, **fields)

    monkeypatch.setattr(NotificationService, "notify", second_one_fails)

    async def body(w: World):
        await w.grant(HOSTESS, ROOM_CLEAN_CODE)
        await w.grant(await w.user("Kamola"), ROOM_CLEAN_CODE)
        room = await w.room("40", "CLEANING")
        task = await w.task(room, assigned_to=CLEANER)
        await HousekeepingService(w.session).update_task_status(task.id, HOTEL, "COMPLETED", CLEANER)
        assert len(calls) == 2
        # Vazifa yakunlandi va saqlanadi; yarim yozilgan xabar qolmaydi
        await w.session.commit()
        assert (task.status, room.current_status) == ("COMPLETED", "AVAILABLE")
        assert await w.cleaned_notes() == []

    run(body)


# -------------------------------------------------------------------- HTTP --


def client_for(permissions, calls):
    class FakeService:
        def __init__(self, _session):
            pass

        async def board(self, hotel_id, allowed):
            calls.append(("board", allowed))
            return {"ok": True}

        async def arrived(self, *args):
            calls.append(("arrived", *args))
            return {"ok": True}

        async def departed(self, *args):
            calls.append(("departed", *args))
            return {"ok": True}

        async def cleaned(self, *args):
            calls.append(("cleaned", *args))
            return {"ok": True}

    user = {"id": HOSTESS, "hotel_id": HOTEL, "user_type": "EMPLOYEE", "permissions": permissions}
    application = FastAPI()
    application.include_router(hostess_api.router, prefix="/hostess")
    application.add_exception_handler(AppException, app_exception_handler)
    application.dependency_overrides[get_current_user] = lambda: user
    application.dependency_overrides[require_active_hotel] = lambda: None
    application.dependency_overrides[get_db] = lambda: None
    return TestClient(application), FakeService


def test_endpoints_enforce_each_permission(monkeypatch):
    calls = []
    client, fake = client_for([CHECK_IN_CODE], calls)
    monkeypatch.setattr(hostess_api, "HostessService", fake)
    some = uuid.uuid4()

    assert client.get("/hostess/board").status_code == 200
    assert client.post(f"/hostess/reservations/{some}/arrived").status_code == 200
    assert client.post(f"/hostess/reservations/{some}/departed").status_code == 403
    assert client.post(f"/hostess/rooms/{some}/cleaned").status_code == 403
    assert calls == [("board", {CHECK_IN_CODE}), ("arrived", some, HOTEL, HOSTESS)]


def test_reception_and_cleaner_permissions_do_not_open_the_hostess_board(monkeypatch):
    calls = []
    client, fake = client_for(["reservation.update", "housekeeping.task.update"], calls)
    monkeypatch.setattr(hostess_api, "HostessService", fake)

    response = client.get("/hostess/board")
    assert response.status_code == 403 and calls == []
    assert response.json()["error_code"] == "HOSTESS_ONLY"
    assert client.post(f"/hostess/reservations/{uuid.uuid4()}/arrived").status_code == 403


def test_service_module_exposes_no_other_action():
    # Uchta amaldan boshqasi yo'q: bron tahriri, to'lov, bekor qilish — yo'q
    public = {name for name in vars(HostessService) if not name.startswith("_")}
    assert public == {"board", "arrived", "departed", "cleaned"}
    assert hostess_service.HOSTESS_CODES == (CHECK_IN_CODE, CHECK_OUT_CODE, ROOM_CLEAN_CODE)
