"""Xodim o'z parolini almashtiradi (profil sahifasi).

Ishga tushirish: pytest tests/test_change_password.py
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from starlette.requests import Request

import app.infrastructure.database.models  # noqa: F401 — barcha jadvallar
from app.application.dto.auth import ChangePasswordRequest
from app.application.services.auth_service import (
    FORCED_LOGOUT_CODE,
    PASSWORD_CHANGED_CODE,
    AuthService,
)
from app.core.exceptions import UnauthorizedException, ValidationException
from app.infrastructure.auth.jwt import create_refresh_token
from app.infrastructure.auth.password import hash_password, verify_password
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_session import UserSession
from app.presentation.api.v1.auth import change_password
from app.presentation.middleware.auth import assert_session_open


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, ME, COLLEAGUE, ADMIN = (uuid.uuid4() for _ in range(4))
NOW = datetime.now(timezone.utc)
OLD, NEW = "eski-parol-1", "yangi-parol-2"
OLD_HASH = hash_password(OLD)


def login(user_id, jti, revoked_at=None) -> UserSession:
    return UserSession(
        id=uuid.uuid4(), user_id=user_id, token_jti=jti, refresh_token_hash="refresh",
        expires_at=NOW + timedelta(days=7), revoked_at=revoked_at,
    )


def run(body):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as session:
                for user_id, name in ((ME, "me"), (COLLEAGUE, "colleague")):
                    session.add(User(
                        id=user_id, hotel_id=HOTEL, user_type="EMPLOYEE", username=name, first_name=name,
                        last_name="A", password_hash=OLD_HASH, status="ACTIVE", fcm_token="push",
                    ))
                session.add_all([
                    login(ME, "site"), login(ME, "phone"),
                    login(ME, "site-before-refresh", revoked_at=NOW - timedelta(minutes=20)),
                    login(COLLEAGUE, "colleague"),
                ])
                await session.commit()
            return await body(factory)
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def change(factory, current=OLD, new=NEW, agent="Mozilla/5.0") -> dict:
    """Sayt (yoki mobil ilova) "site" sessiyasidan parolni almashtiradi."""
    request = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"",
                       "headers": [(b"user-agent", agent.encode())]})
    async with factory() as session:
        result = await change_password(
            data=ChangePasswordRequest(current_password=current, new_password=new),
            request=request, session=session, current_user={"id": ME, "jti": "site"},
        )
        await session.commit()
        return result


async def code_of(factory, jti, user_id=ME) -> str | None:
    """So'rov shu sessiya tokeni bilan kelsa: None — o'tadi, aks holda xato kodi."""
    async with factory() as session:
        try:
            await assert_session_open(session, {"sub": str(user_id), "user_type": "EMPLOYEE", "jti": jti})
        except UnauthorizedException as err:
            return err.error_code
        return None


async def me(factory) -> User:
    async with factory() as session:
        return await session.get(User, ME)


def test_wrong_input_changes_nothing():
    async def body(factory):
        codes = []
        for current, new in ((OLD + "x", NEW), (OLD, OLD), ("ю" * 40, NEW), (OLD, "ю" * 40)):
            with pytest.raises(ValidationException) as err:
                await change(factory, current, new)
            codes.append(err.value.error_code)
        user = await me(factory)
        return codes, user.password_hash, user.fcm_token, await code_of(factory, "phone")

    codes, password_hash, fcm_token, phone = run(body)
    # Noto'g'ri joriy parol 401 emas — aks holda sayt xodimni tizimdan chiqarib yuborardi
    assert codes == ["WRONG_PASSWORD", "SAME_PASSWORD", "WRONG_PASSWORD", "PASSWORD_TOO_LONG"]
    assert password_hash == OLD_HASH and fcm_token == "push" and phone is None
    with pytest.raises(ValueError):
        ChangePasswordRequest(current_password=OLD, new_password="12345")


def test_new_password_works_and_other_devices_are_signed_out():
    async def body(factory):
        result = await change(factory)
        user = await me(factory)
        codes = {jti: await code_of(factory, jti) for jti in ("site", "phone", "site-before-refresh")}
        async with factory() as session:
            with pytest.raises(UnauthorizedException) as refused:
                await AuthService(session).refresh_token(
                    create_refresh_token({"sub": str(ME), "jti": "phone"})
                )
        colleague = await code_of(factory, "colleague", COLLEAGUE)
        # Keyin administrator chiqarsa — sabab o'shanisi
        async with factory() as session:
            await AuthService(session).force_logout(user, ADMIN)
            await session.commit()
        return result, user, codes, refused.value.error_code, colleague, await code_of(factory, "site")

    result, user, codes, refresh_code, colleague, kicked = run(body)
    assert result == {"changed": True, "other_sessions": 1}
    assert verify_password(NEW, user.password_hash) and not verify_password(OLD, user.password_hash)
    assert codes == {
        "site": None,  # parolni almashtirgan qurilma ishlashda davom etadi
        "phone": PASSWORD_CHANGED_CODE,
        "site-before-refresh": PASSWORD_CHANGED_CODE,
    }
    assert refresh_code == PASSWORD_CHANGED_CODE
    assert colleague is None
    # Yopilgan telefonga push bormaydi
    assert user.fcm_token is None
    assert kicked == FORCED_LOGOUT_CODE


def test_changing_from_the_mobile_app_keeps_its_push_token():
    async def body(factory):
        await change(factory, agent="Dart/3.5 (dart:io)")
        return (await me(factory)).fcm_token

    assert run(body) == "push"
