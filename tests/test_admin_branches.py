"""Administratorni bir nechta filialga mas'ul qilish.

Ishga tushirish: pytest tests/test_admin_branches.py

Nozik joylar:

1. Cheklanmagan administrator avvalgidek ishlaydi — barcha filial.
2. Cheklangani o'z ro'yxatidan chiqa olmaydi: token boshqa filialni aytsa ham
   so'rov ro'yxat ichida qoladi; filial tanlash ro'yxati va almashtirish ham.
3. Ro'yxat har so'rovda bazadan o'qiladi — ochiq sessiya darhol ergashadi.
4. Filiali qolmagan cheklangan administrator "hamma filial"ga aylanmaydi —
   tizimga kira olmaydi.
5. Buni FAQAT sozlovchi va tizim ma'muri boshqaradi; administrator o'zinikini
   ham, boshqanikini ham o'zgartira olmaydi.
6. Boshqa filial voqealari (xabarnoma) cheklangan administratorga bormaydi.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from starlette.requests import Request

import app.infrastructure.database.models  # noqa: F401 — barcha jadvallar
from app.application.dto.branch import BranchCreateRequest
from app.application.services import debt_reminder_service as reminders
from app.application.services.auth_service import AuthService
from app.application.services.hotel_admins import (
    HotelAdminService,
    allowed_branch_ids,
    pick_branch,
    set_admin_branches,
)
from app.core.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.infrastructure.auth.jwt import create_access_token, decode_token
from app.infrastructure.auth.password import verify_password
from app.infrastructure.database.models.audit_log import AuditLog
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_branch import UserBranch
from app.infrastructure.tenant.branch_scope import set_branch_scope, users_in_branch
from app.presentation.api.v1 import admins as admins_api
from app.presentation.api.v1 import branches as branches_api
from app.presentation.api.v1 import users as users_api
from app.presentation.middleware.auth import get_current_user
from app.superadmin.broadcast_service import BroadcastService
from app.superadmin.estate_service import EstateService


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, OTHER_HOTEL = uuid.uuid4(), uuid.uuid4()
# Nomlar tartibi: asosiy birinchi, keyin nom bo'yicha — Chilonzor, Yunusobod
MAIN, SECOND, THIRD, FOREIGN = (uuid.uuid4() for _ in range(4))
ADMIN, LIMITED, WORKER, CONFIG, ROOT = (uuid.uuid4() for _ in range(5))


def run(body):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                for hotel_id, code in ((HOTEL, "GR"), (OTHER_HOTEL, "OT")):
                    session.add(Hotel(id=hotel_id, name=code, code=code, stars=3, status="ACTIVE", settings={}))
                for branch_id, hotel_id, name, main in (
                    (MAIN, HOTEL, "Markaz", True),
                    (SECOND, HOTEL, "Chilonzor", False),
                    (THIRD, HOTEL, "Yunusobod", False),
                    (FOREIGN, OTHER_HOTEL, "Begona", True),
                ):
                    session.add(Branch(
                        id=branch_id, hotel_id=hotel_id, name=name, code=name[:3].upper(),
                        is_main_branch=main, settings={},
                    ))
                for user_id, kind, hotel_id, branch_id, name in (
                    (ADMIN, "ADMIN", HOTEL, MAIN, "aziz"),
                    (LIMITED, "ADMIN", HOTEL, MAIN, "bobur"),
                    (WORKER, "EMPLOYEE", HOTEL, SECOND, "vali"),
                    (CONFIG, "CONFIGURATOR", None, None, "sozlovchi"),
                    (ROOT, "SUPER_ADMIN", None, None, "root"),
                ):
                    session.add(User(
                        id=user_id, hotel_id=hotel_id, branch_id=branch_id, user_type=kind,
                        username=name, first_name=name.title(), last_name="A",
                        password_hash="x", status="ACTIVE",
                    ))
                await session.flush()
                return await body(session)
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def limit(session, *branch_ids, user_id=LIMITED):
    return await set_admin_branches(session, await session.get(User, user_id), list(branch_ids))


def token_for(user_id=LIMITED, branch_id=MAIN, **claims) -> str:
    return create_access_token({
        "sub": str(user_id), "user_type": "ADMIN", "hotel_id": str(HOTEL),
        "branch_id": str(branch_id) if branch_id else None, "permissions": [],
        "jti": str(uuid.uuid4()), **claims,
    })


async def as_request(session, token: str, method: str = "GET") -> dict:
    """Haqiqiy so'rovdagidek: token → `get_current_user` (filial shu yerda tanlanadi)."""
    request = Request({"type": "http", "method": method, "path": "/api/v1/rooms", "headers": [], "query_string": b""})
    return await get_current_user(
        request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), session
    )


def configurator(**kw) -> dict:
    return {"id": CONFIG, "user_type": "ADMIN", "actual_user_type": "CONFIGURATOR", "hotel_id": HOTEL,
            "branch_id": MAIN, "allowed_branch_ids": None, "permissions": [], **kw}


def admin(user_id=ADMIN, allowed=None, branch_id=MAIN) -> dict:
    return {"id": user_id, "user_type": "ADMIN", "actual_user_type": "ADMIN", "hotel_id": HOTEL,
            "branch_id": branch_id, "allowed_branch_ids": allowed, "permissions": []}


def code_of(err) -> str:
    return err.value.error_code


# ------------------------------------------------------------ so'rov filiali --


def test_unrestricted_admin_reaches_every_branch_as_before():
    async def body(session):
        assert await allowed_branch_ids(session, ADMIN, HOTEL) is None
        for branch in (MAIN, SECOND, THIRD):
            user = await as_request(session, token_for(ADMIN, branch))
            assert user["branch_id"] == branch and user["allowed_branch_ids"] is None
        options = await AuthService(session).context_options(admin())
        assert {b["id"] for b in options[0]["branches"]} == {str(MAIN), str(SECOND), str(THIRD)}

    run(body)


def test_restricted_admin_never_leaves_the_list():
    async def body(session):
        assert await limit(session, THIRD, SECOND) == [SECOND, THIRD]
        assert await allowed_branch_ids(session, LIMITED, HOTEL) == [SECOND, THIRD]
        # Uy filiali (kirgandagi boshlang'ich) ro'yxat ichiga ko'chdi
        assert (await session.get(User, LIMITED)).branch_id == SECOND

        # Token ro'yxatdan tashqaridagi filialni aytsa ham — ro'yxat ichida qoladi
        user = await as_request(session, token_for(LIMITED, MAIN))
        assert user["branch_id"] == SECOND and user["allowed_branch_ids"] == [SECOND, THIRD]
        assert (await as_request(session, token_for(LIMITED, THIRD)))["branch_id"] == THIRD
        # Boshqa mehmonxona filiali ham, filialsiz token ham
        assert (await as_request(session, token_for(LIMITED, FOREIGN)))["branch_id"] == SECOND
        assert (await as_request(session, token_for(LIMITED, None)))["branch_id"] == SECOND

    run(body)


def test_open_session_follows_the_change_at_once():
    async def body(session):
        token = token_for(LIMITED, THIRD)
        await limit(session, SECOND, THIRD)
        assert (await as_request(session, token))["branch_id"] == THIRD
        await limit(session, MAIN)  # sozlovchi ro'yxatni almashtirdi — token o'sha
        assert (await as_request(session, token))["branch_id"] == MAIN
        await set_admin_branches(session, await session.get(User, LIMITED), None)
        user = await as_request(session, token)
        assert user["branch_id"] == THIRD and user["allowed_branch_ids"] is None

    run(body)


def test_admin_left_without_branches_is_locked_out_not_promoted():
    async def body(session):
        await limit(session, THIRD)
        # Filial o'chirilganda qatorlar ham ketadi (ON DELETE CASCADE)
        await session.execute(delete(UserBranch).where(UserBranch.user_id == LIMITED))
        assert await allowed_branch_ids(session, LIMITED, HOTEL) == []

        with pytest.raises(ForbiddenException) as err:
            await as_request(session, token_for(LIMITED, MAIN))
        assert code_of(err) == "NO_BRANCH_ACCESS"
        with pytest.raises(ForbiddenException) as err:
            await AuthService(session).issue_tokens(await session.get(User, LIMITED))
        assert code_of(err) == "NO_BRANCH_ACCESS"
        # Boshqa administratorga ta'siri yo'q
        assert (await as_request(session, token_for(ADMIN, THIRD)))["branch_id"] == THIRD

    run(body)


def test_login_and_refresh_start_inside_the_list():
    async def body(session):
        await limit(session, SECOND, THIRD)
        user = await session.get(User, LIMITED)
        user.branch_id = MAIN  # eskirgan uy filiali — baribir ro'yxatdan tanlanadi
        auth = AuthService(session)
        tokens = await auth.issue_tokens(user)
        assert decode_token(tokens["access_token"])["branch_id"] == str(SECOND)

        # Yangilashda tanlangan filial saqlanadi, ro'yxatdan chiqqani — yo'q
        switched = await auth.switch_context(
            await as_request(session, tokens["access_token"]), HOTEL, THIRD
        )
        assert decode_token(switched["access_token"])["branch_id"] == str(THIRD)
        refreshed = await auth.refresh_token(switched["refresh_token"])
        assert decode_token(refreshed["access_token"])["branch_id"] == str(THIRD)
        await limit(session, SECOND)
        again = await auth.refresh_token(refreshed["refresh_token"])
        assert decode_token(again["access_token"])["branch_id"] == str(SECOND)

    run(body)


def test_branch_picker_and_switch_stay_inside_the_list():
    async def body(session):
        await limit(session, SECOND, THIRD)
        auth = AuthService(session)
        tokens = await auth.issue_tokens(await session.get(User, LIMITED))
        me = await as_request(session, tokens["access_token"])

        options = await auth.context_options(me)
        assert [b["id"] for b in options[0]["branches"]] == [str(SECOND), str(THIRD)]

        with pytest.raises(ForbiddenException) as err:
            await auth.switch_context(me, HOTEL, MAIN)
        assert code_of(err) == "BRANCH_NOT_ALLOWED"
        with pytest.raises(ForbiddenException):
            await auth.switch_context(me, OTHER_HOTEL, FOREIGN)

        # Filial aytilmasa — ro'yxatning birinchisi, asosiy filial emas
        default = await auth.switch_context(me, HOTEL, None)
        assert decode_token(default["access_token"])["branch_id"] == str(SECOND)

    run(body)


# ------------------------------------------------------------- ro'yxatni belgilash --


def test_pick_branch():
    assert pick_branch([SECOND, THIRD], MAIN, THIRD) == THIRD
    assert pick_branch([SECOND, THIRD], MAIN, None) == SECOND
    assert pick_branch([], MAIN) is None


def test_list_is_validated_before_anything_changes():
    async def body(session):
        await limit(session, SECOND)
        for bad, code in (([], "BRANCH_REQUIRED"), ([THIRD, FOREIGN], "BRANCH_NOT_IN_HOTEL"),
                          ([uuid.uuid4()], "BRANCH_NOT_IN_HOTEL")):
            with pytest.raises(ValidationException) as err:
                await limit(session, *bad)
            assert code_of(err) == code
            assert await allowed_branch_ids(session, LIMITED, HOTEL) == [SECOND]  # eski ro'yxat joyida

        # Takror — bir marta; xodim va sozlovchiga belgilanmaydi
        assert await limit(session, THIRD, THIRD) == [THIRD]
        for other in (WORKER, CONFIG):
            with pytest.raises(ValidationException) as err:
                await limit(session, SECOND, user_id=other)
            assert code_of(err) == "NOT_HOTEL_ADMIN"

        # Cheklovni olib tashlash: qatorlar ham ketadi
        assert await set_admin_branches(session, await session.get(User, LIMITED), None) is None
        assert (await session.execute(select(UserBranch))).first() is None
        assert await allowed_branch_ids(session, LIMITED, HOTEL) is None

    run(body)


# --------------------------------------------------- kim boshqaradi: /admins --


def test_only_configurator_and_system_admin_manage_admins():
    async def body(session):
        await limit(session, SECOND)
        create = admins_api.AdminCreateRequest(username="yangi", password="secret1", first_name="Yangi")
        update = admins_api.AdminUpdateRequest(all_branches=True)
        for nobody in (admin(), admin(LIMITED, [SECOND], SECOND),
                       {"id": WORKER, "user_type": "EMPLOYEE", "hotel_id": HOTEL, "permissions": ["employee.update"]}):
            for call in (
                lambda u: admins_api.list_admins(session=session, current_user=u),
                lambda u: admins_api.create_admin(create, session=session, current_user=u),
                # Administrator o'zinikini ham o'zgartira olmaydi
                lambda u: admins_api.update_admin(update, admin_id=LIMITED, session=session, current_user=u),
            ):
                with pytest.raises(ForbiddenException) as err:
                    await call(nobody)
                assert code_of(err) == "SETTINGS_CONFIGURATOR_ONLY"
        assert await allowed_branch_ids(session, LIMITED, HOTEL) == [SECOND]

        # Mehmonxona tanlanmagan bo'lsa — hech kimniki emas
        with pytest.raises(ForbiddenException):
            await admins_api.list_admins(
                session=session,
                current_user={"id": ROOT, "user_type": "SUPER_ADMIN", "hotel_id": None},
            )

        for manager in (configurator(), {"id": ROOT, "user_type": "SUPER_ADMIN", "hotel_id": HOTEL}):
            rows = await admins_api.list_admins(session=session, current_user=manager)
            assert {r["username"] for r in rows} == {"aziz", "bobur"}

    run(body)


def test_configurator_creates_an_admin_for_several_branches():
    async def body(session):
        set_branch_scope(session, HOTEL, MAIN)  # sozlovchining so'rovi — asosiy filialda
        made = await admins_api.create_admin(
            admins_api.AdminCreateRequest(
                username="Sardor", password="secret1", first_name=" Sardor ", last_name="Aliyev",
                phone="+998901112233", all_branches=False, branch_ids=[THIRD, SECOND],
            ),
            session=session, current_user=configurator(),
        )
        assert made["all_branches"] is False and made["branch_ids"] == [str(SECOND), str(THIRD)]
        assert (made["username"], made["first_name"], made["status"]) == ("Sardor", "Sardor", "ACTIVE")
        user = await session.get(User, uuid.UUID(made["id"]))
        assert (user.user_type, user.hotel_id, user.branch_id) == ("ADMIN", HOTEL, SECOND)
        assert verify_password("secret1", user.password_hash)
        # Kirgan zahoti faqat o'z filiallarida
        assert (await as_request(session, token_for(user.id, MAIN)))["branch_id"] == SECOND
        set_branch_scope(session, HOTEL, MAIN)  # yana sozlovchining so'rovi

        changed = await admins_api.update_admin(
            admins_api.AdminUpdateRequest(branch_ids=[MAIN], all_branches=False, password="another1"),
            admin_id=user.id, session=session, current_user=configurator(),
        )
        assert changed["branch_ids"] == [str(MAIN)] and verify_password("another1", user.password_hash)
        # Faqat ism o'zgarsa — filiallarga tegilmaydi
        renamed = await admins_api.update_admin(
            admins_api.AdminUpdateRequest(first_name="Sardorbek"),
            admin_id=user.id, session=session, current_user=configurator(),
        )
        assert renamed["first_name"] == "Sardorbek" and renamed["branch_ids"] == [str(MAIN)]
        freed = await admins_api.update_admin(
            admins_api.AdminUpdateRequest(all_branches=True),
            admin_id=user.id, session=session, current_user=configurator(),
        )
        assert freed["all_branches"] is True and freed["branch_ids"] == []

        # Jurnal: kim, nima — parolsiz
        logs = (await session.execute(select(AuditLog))).scalars().all()
        assert sorted(log.action for log in logs) == ["ADMIN_CREATE"] + ["ADMIN_UPDATE"] * 3
        assert all(log.user_id == CONFIG and log.hotel_id == HOTEL for log in logs)
        values = str([log.new_values for log in logs])
        assert "secret1" not in values and "another1" not in values
        assert sum(1 for log in logs if (log.new_values or {}).get("password_changed")) == 2

    run(body)


def test_admin_account_rules():
    async def body(session):
        service = HotelAdminService(session)
        base = {"username": "yangi", "password": "secret1", "first_name": "Yangi"}
        for change, error, code in (
            ({"username": "aziz"}, ConflictException, "USERNAME_EXISTS"),
            ({"username": "ab"}, ValidationException, "USERNAME_TOO_SHORT"),
            ({"password": "123"}, ValidationException, "PASSWORD_TOO_SHORT"),
            ({"first_name": "  "}, ValidationException, "NAME_REQUIRED"),
            ({"all_branches": False, "branch_ids": []}, ValidationException, "BRANCH_REQUIRED"),
            ({"all_branches": False, "branch_ids": [FOREIGN]}, ValidationException, "BRANCH_NOT_IN_HOTEL"),
        ):
            with pytest.raises(error) as err:
                await service.create(HOTEL, {**base, **change})
            assert code_of(err) == code
        # Xato bilan tugagan urinishlardan yarim yaratilgan administrator qolmadi
        assert {r["username"] for r in await service.list(HOTEL)} == {"aziz", "bobur"}

        # Boshqa mehmonxona administratori ham, xodim ham bu yerdan tahrirlanmaydi
        for hotel_id, user_id in ((OTHER_HOTEL, ADMIN), (HOTEL, WORKER), (HOTEL, uuid.uuid4())):
            with pytest.raises(NotFoundException) as err:
                await service.update(hotel_id, user_id, {"first_name": "X"})
            assert code_of(err) == "ADMIN_NOT_FOUND"
        with pytest.raises(ValidationException) as err:
            await service.update(HOTEL, ADMIN, {"status": "BOSS"})
        assert code_of(err) == "INVALID_STATUS"
        assert (await service.update(HOTEL, ADMIN, {"status": "inactive"}))["status"] == "INACTIVE"

    run(body)


# -------------------------------------------------- filiallar va xodimlar API --


def test_restricted_admin_sees_and_touches_only_own_branches():
    async def body(session):
        limited = admin(LIMITED, [SECOND, THIRD], SECOND)
        listed = await branches_api.list_branches(
            skip=0, limit=100, hotel_id=None, session=session, current_user=limited
        )
        assert {b.id for b in listed} == {SECOND, THIRD}
        everything = await branches_api.list_branches(
            skip=0, limit=100, hotel_id=None, session=session, current_user=admin()
        )
        assert {b.id for b in everything} == {MAIN, SECOND, THIRD}

        with pytest.raises(NotFoundException):
            branches_api._assert_branch_visible(limited, MAIN)
        branches_api._assert_branch_visible(limited, THIRD)
        branches_api._assert_branch_visible(admin(), MAIN)

        # Yangi filial — butun mehmonxona ishi
        with pytest.raises(ForbiddenException) as err:
            await branches_api.create_branch(
                BranchCreateRequest(name="Yangi", code="YN"), hotel_id=None,
                session=session, current_user=limited,
            )
        assert code_of(err) == "BRANCH_SCOPE_LIMITED"

        # Xodimni faqat o'z filiallariga qo'shadi / o'tkazadi
        with pytest.raises(ForbiddenException) as err:
            users_api._assert_own_branch(limited, MAIN)
        assert code_of(err) == "BRANCH_SCOPE"
        users_api._assert_own_branch(limited, THIRD)
        users_api._assert_own_branch(limited, None)
        users_api._assert_own_branch(admin(), MAIN)

    run(body)


# ------------------------------------------------------------- xabarnomalar --


def test_other_branch_events_do_not_reach_a_restricted_admin():
    async def body(session):
        await limit(session, SECOND, THIRD)

        # Qarz eslatmasi
        assert await reminders.recipients(session, HOTEL, MAIN) == {ADMIN}
        assert await reminders.recipients(session, HOTEL, SECOND) == {ADMIN, LIMITED}

        # Xodimlar ro'yxati (hisobot, bildirishnoma, yuz bazasi)
        async def in_branch(branch_id):
            set_branch_scope(session, HOTEL, branch_id)
            rows = await session.execute(
                select(User.id).where(User.hotel_id == HOTEL, users_in_branch(User, session, HOTEL))
            )
            return {r[0] for r in rows.all()}

        assert await in_branch(MAIN) == {ADMIN}
        assert await in_branch(SECOND) == {ADMIN, LIMITED, WORKER}
        assert await in_branch(THIRD) == {ADMIN, LIMITED}

        # Panel xabarnomasi
        hotel = await session.get(Hotel, HOTEL)
        send = BroadcastService(session)._recipients
        ids = lambda users: {u.id for u in users}  # noqa: E731
        assert ids(await send(hotel, await session.get(Branch, MAIN), "admins")) == {ADMIN}
        assert ids(await send(hotel, await session.get(Branch, SECOND), "admins")) == {ADMIN, LIMITED}
        assert ids(await send(hotel, await session.get(Branch, SECOND), "all")) == {ADMIN, LIMITED, WORKER}

    run(body)


# ------------------------------------------------------------ panel (tizim ma'muri) --


def test_panel_sets_admin_branches():
    async def body(session):
        estate = EstateService(session)
        row = {r["id"]: r for r in await estate.list_users(HOTEL)}[str(LIMITED)]
        assert row["all_branches"] is True and row["branch_ids"] == []

        result = await estate.set_admin_branches(LIMITED, [SECOND, THIRD])
        assert result["all_branches"] is False and result["branch_ids"] == [str(SECOND), str(THIRD)]
        rows = {r["id"]: r for r in await estate.list_users(HOTEL)}
        assert set(rows[str(LIMITED)]["branch_ids"]) == {str(SECOND), str(THIRD)}
        assert rows[str(ADMIN)]["all_branches"] is True

        # Uy filialini ro'yxatdan tashqariga ko'chirib bo'lmaydi
        with pytest.raises(ValidationException) as err:
            await estate.move_staff_to_branch(LIMITED, MAIN)
        assert code_of(err) == "BRANCH_NOT_ALLOWED"
        await estate.move_staff_to_branch(LIMITED, THIRD)
        assert (await session.get(User, LIMITED)).branch_id == THIRD
        await estate.move_staff_to_branch(ADMIN, THIRD)  # cheklanmagani — avvalgidek

        with pytest.raises(ValidationException):
            await estate.set_admin_branches(WORKER, [SECOND])
        with pytest.raises(NotFoundException):
            await estate.set_admin_branches(uuid.uuid4(), [SECOND])
        assert (await estate.set_admin_branches(LIMITED, None))["all_branches"] is True

        made = await estate.create_staff(HOTEL, {
            "username": "Panel.Admin", "password": "secret1", "first_name": "Panel",
            "user_type": "ADMIN", "branch_ids": [THIRD],
        })
        assert made["all_branches"] is False
        assert await allowed_branch_ids(session, uuid.UUID(made["id"]), HOTEL) == [THIRD]
        # Xodimga filial ro'yxati berilmaydi — e'tiborsiz qoladi
        worker = await estate.create_staff(HOTEL, {
            "username": "ishchi", "password": "secret1", "first_name": "Ishchi",
            "user_type": "EMPLOYEE", "branch_ids": [THIRD],
        })
        assert worker["all_branches"] is True

    run(body)
