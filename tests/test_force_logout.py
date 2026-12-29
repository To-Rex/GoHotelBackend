"""Xodimni hisobdan chiqarish (administrator / menejer).

Ishga tushirish: pytest tests/test_force_logout.py
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.infrastructure.database.models  # noqa: F401 — barcha jadvallar
from app.application.services.auth_service import FORCED_LOGOUT_CODE, AuthService
from app.core.exceptions import NotFoundException, UnauthorizedException, ValidationException
from app.infrastructure.auth.jwt import create_refresh_token
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_session import UserSession
from app.infrastructure.tenant.branch_scope import set_branch_scope
from app.presentation.api.v1.users import list_employees, logout_employee
from app.presentation.middleware.auth import assert_session_open


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, OTHER_HOTEL, BRANCH, OTHER_BRANCH = (uuid.uuid4() for _ in range(4))
MANAGER, WORKER, COLLEAGUE, STRANGER = (uuid.uuid4() for _ in range(4))
NOW = datetime.now(timezone.utc)
ROTATED_AT = NOW - timedelta(minutes=20)


def user(user_id, name, hotel_id=HOTEL, branch_id=BRANCH) -> User:
    return User(
        id=user_id, hotel_id=hotel_id, branch_id=branch_id, user_type="EMPLOYEE", username=name,
        first_name=name.title(), last_name="A", password_hash="x", status="ACTIVE", fcm_token="push",
    )


def login(user_id, jti, *, revoked_at=None, expires_in=timedelta(days=7)) -> UserSession:
    return UserSession(
        id=uuid.uuid4(), user_id=user_id, token_jti=jti, refresh_token_hash="refresh",
        expires_at=NOW + expires_in, revoked_at=revoked_at,
    )


def run(body):
    """`body(new_session)` — har chaqiruv yangi sessiya, haqiqiy so'rovlardagidek."""

    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add_all([
                    user(MANAGER, "manager"), user(WORKER, "worker"), user(COLLEAGUE, "colleague"),
                    user(STRANGER, "stranger", OTHER_HOTEL, OTHER_BRANCH),
                    login(WORKER, "phone"),
                    login(WORKER, "site"),
                    # Token yangilanganda yopilgan: access tokeni hali amal qilishi mumkin
                    login(WORKER, "site-before-refresh", revoked_at=ROTATED_AT),
                    login(WORKER, "last-week", expires_in=timedelta(days=-1)),
                    login(COLLEAGUE, "colleague"),
                ])
                await session.commit()
            return await body(factory)
        finally:
            await engine.dispose()

    return asyncio.run(main())


def payload(jti, user_id=WORKER, user_type="EMPLOYEE") -> dict:
    return {"sub": str(user_id), "user_type": user_type, "hotel_id": str(HOTEL), "jti": jti}


async def kick(factory, employee_id=WORKER, by=MANAGER, branch=None, hotel=HOTEL) -> dict:
    async with factory() as session:
        if branch:
            set_branch_scope(session, hotel, branch)
        result = await logout_employee(
            employee_id=employee_id, session=session,
            current_user={"id": by, "user_type": "EMPLOYEE", "hotel_id": hotel, "permissions": ["employee.update"]},
        )
        await session.commit()
        return result


async def code_of(factory, jti, **claims) -> str | None:
    """So'rov shu token bilan kelsa nima bo'ladi: None — o'tadi, aks holda xato kodi."""
    async with factory() as session:
        try:
            await assert_session_open(session, payload(jti, **claims))
        except UnauthorizedException as err:
            return err.error_code
        return None


def test_kicked_employee_is_out_on_every_device_at_once():
    async def body(factory):
        before = [await code_of(factory, jti) for jti in ("phone", "site", "site-before-refresh")]
        result = await kick(factory)
        after = {
            jti: await code_of(factory, jti)
            for jti in ("phone", "site", "site-before-refresh", "mcp:connection")
        }
        colleague = await code_of(factory, "colleague", user_id=COLLEAGUE)
        async with factory() as session:
            worker = await session.get(User, WORKER)
            rows = {
                row.token_jti: row
                for row in (await session.execute(UserSession.__table__.select())).all()
            }
        return before, result, after, colleague, worker.fcm_token, rows

    before, result, after, colleague, fcm_token, rows = run(body)
    assert before == [None, None, None]
    # Ikki ochiq kirish yopildi; eski (yangilangan) va muddati o'tgani sanalmaydi
    assert result == {"sessions": 2}
    assert after == {
        "phone": FORCED_LOGOUT_CODE,
        "site": FORCED_LOGOUT_CODE,
        # Yangilanishdan oldingi access token bilan ham kirib bo'lmaydi
        "site-before-refresh": FORCED_LOGOUT_CODE,
        # Sessiya yozuvi yo'q token (MCP ulanishi) — avvalgidek
        "mcp:connection": None,
    }
    assert colleague is None and rows["colleague"].revoked_at is None
    # Chiqarilgan xodimga push bormaydi
    assert fcm_token is None
    assert rows["phone"].revoked_at is not None
    assert rows["phone"].refresh_token_hash == f"forced:{MANAGER}"
    # Avval yopilgan sessiyaning vaqti o'zgarmaydi; muddati o'tganiga tegilmaydi
    assert rows["site-before-refresh"].revoked_at.replace(tzinfo=timezone.utc) == ROTATED_AT
    assert rows["last-week"].refresh_token_hash == "refresh"


def test_refresh_says_why_and_a_new_login_works_again():
    async def refresh_code(factory, jti, user_id=WORKER):
        token = create_refresh_token(payload(jti, user_id))
        async with factory() as session:
            try:
                await AuthService(session).refresh_token(token)
            except UnauthorizedException as err:
                return err.error_code
            return None

    async def body(factory):
        await kick(factory)
        forced = await refresh_code(factory, "site")
        # O'zi chiqqan xodim: token yangilanmaydi, lekin "administrator chiqardi" emas
        async with factory() as session:
            await AuthService(session).logout("colleague")
            await session.commit()
        own = await refresh_code(factory, "colleague", COLLEAGUE), await code_of(factory, "colleague", user_id=COLLEAGUE)
        # Qayta kirgan xodim yana ishlaydi
        async with factory() as session:
            session.add(login(WORKER, "site-again"))
            await session.commit()
        return forced, own, await code_of(factory, "site-again"), await kick(factory)

    forced, own, again, second_kick = run(body)
    assert forced == FORCED_LOGOUT_CODE
    assert own == ("SESSION_REVOKED", None)
    assert again is None
    assert second_kick == {"sessions": 1}


def test_who_may_be_kicked():
    async def body(factory):
        with pytest.raises(ValidationException) as own:
            await kick(factory, MANAGER)
        # Boshqa mehmonxona xodimi — topilmaydi
        with pytest.raises(NotFoundException):
            await kick(factory, STRANGER)
        # Boshqa filialda ishlayotgan menejer bu filial xodimini ko'rmaydi
        with pytest.raises(NotFoundException):
            await kick(factory, branch=OTHER_BRANCH)
        untouched = await code_of(factory, "site")
        return own.value.error_code, untouched, await kick(factory, branch=BRANCH)

    assert run(body) == ("SELF_LOGOUT", None, {"sessions": 2})


def test_hotel_less_super_admin_kicks_within_the_employees_hotel():
    async def body(factory):
        async with factory() as session:
            result = await logout_employee(
                employee_id=STRANGER, session=session,
                current_user={"id": MANAGER, "user_type": "SUPER_ADMIN", "hotel_id": None, "permissions": []},
            )
            await session.commit()
            return result

    assert run(body) == {"sessions": 0}


def test_list_tells_who_is_signed_in_only_to_those_who_may_kick():
    async def signed_in(factory, permissions, user_type="EMPLOYEE") -> dict:
        async with factory() as session:
            rows = await list_employees(
                status=None, skip=0, limit=100, hotel_id=None, session=session,
                current_user={"id": MANAGER, "user_type": user_type, "hotel_id": HOTEL, "permissions": permissions},
            )
            return {row.username: row.active_sessions for row in rows}

    async def body(factory):
        before = await signed_in(factory, ["employee.update"])
        await kick(factory)
        return (
            before,
            await signed_in(factory, ["employee.update"]),
            await signed_in(factory, [], "ADMIN"),
            await signed_in(factory, ["employee.view"]),
        )

    before, after, admin, viewer = run(body)
    # Yopilgan va muddati tugagan sessiyalar hisobga kirmaydi; boshqa mehmonxona ko'rinmaydi
    assert before == {"manager": 0, "worker": 2, "colleague": 1}
    assert after == {"manager": 0, "worker": 0, "colleague": 1} == admin
    assert viewer == {"manager": None, "worker": None, "colleague": None}
