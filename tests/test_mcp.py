"""MCP — tashqi AI ilovalar (Claude, ChatGPT) ulanishi.

Ishga tushirish: pytest tests/test_mcp.py

Nozik joylar:

1. Ulanish faqat filialda yoqilgan bo'lsa va faqat xodimning roziligi bilan.
   Yozish — alohida: filial ruxsati VA xodimning tanlovi.
2. Kod bir martalik va PKCE bilan; yangilash tokeni har safar almashadi.
3. MCP tokeni oddiy API'da ishlamaydi; ulanish o'chirilsa, xodim
   bloklansa yoki sozlama o'chirilsa — keyingi so'rovdayoq to'xtaydi.
4. AI faqat o'qish ro'yxati va amallar registridagi yo'llarga yeta oladi;
   shaxsiy hujjat ma'lumotlari yashiriladi.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.application.services import mcp_oauth, mcp_server
from app.application.services.ai.executor import ApiResult, Auth
from app.application.services.mcp_oauth import Access, AccessDenied, McpOAuthService, OAuthError
from app.core.exceptions import ForbiddenException, NotFoundException
from app.infrastructure.auth.jwt import create_access_token, decode_token
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.oauth import OAuthClient, OAuthGrant
from app.infrastructure.database.models.permission import Permission, UserPermission
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_branch import UserBranch
from app.presentation.api.v1 import mcp as mcp_api


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, BRANCH, USER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def run(body, mcp=None, user_type="EMPLOYEE"):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        tables = [
            Hotel.__table__, Branch.__table__, User.__table__, Permission.__table__,
            UserPermission.__table__, OAuthClient.__table__, OAuthGrant.__table__,
            UserBranch.__table__,
        ]
        async with engine.begin() as conn:
            await conn.run_sync(lambda s: Base.metadata.create_all(s, tables=tables))
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                session.add(Hotel(id=HOTEL, name="Grand", code="GR", stars=3, status="ACTIVE", settings={}))
                session.add(Branch(
                    id=BRANCH, hotel_id=HOTEL, name="Markaz", code="M", is_main_branch=True,
                    settings={"mcp": mcp} if mcp else {},
                ))
                session.add(User(
                    id=USER, hotel_id=HOTEL, branch_id=BRANCH, user_type=user_type, username="dilnoza",
                    first_name="Dilnoza", last_name="Karimova", password_hash="x", status="ACTIVE",
                ))
                await session.flush()
                await body(session)
        finally:
            await engine.dispose()

    asyncio.run(main())


def staff(**kw):
    return {"id": USER, "hotel_id": HOTEL, "branch_id": BRANCH, "actual_user_type": "EMPLOYEE",
            "user_type": "EMPLOYEE", "permissions": [], **kw}


def request(client_id, **kw):
    return {"client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "st-1", **kw}


async def connect(session, write=False, **form):
    """Ro'yxatdan o'tish → rozilik → kodni tokenga almashtirish."""
    svc = McpOAuthService(session)
    client_id = (await svc.register({"client_name": "Claude", "redirect_uris": [REDIRECT]}))["client_id"]
    redirect, grant = await svc.approve(staff(), request(client_id), write)
    code = parse_qs(urlsplit(redirect).query)["code"][0]
    tokens = await svc.exchange_code({
        "code": code, "client_id": client_id, "redirect_uri": REDIRECT, "code_verifier": VERIFIER, **form,
    })
    return svc, client_id, grant, code, tokens


ON = {"enabled": True, "write": False}
ON_WRITE = {"enabled": True, "write": True}


# ---------------------------------------------------------------- yordamchi --


def test_redirect_must_be_https_or_this_computer():
    ok = mcp_oauth.valid_redirect_uri
    assert ok(REDIRECT) and ok("http://localhost:33418/callback") and ok("http://127.0.0.1/cb")
    assert not ok("http://evil.example/cb")
    assert not ok("https://claude.ai/cb#frag")
    assert not ok("javascript:alert(1)") and not ok("claude://cb") and not ok(None)


def test_pkce_only_matches_the_original_verifier():
    assert mcp_oauth.verify_pkce(VERIFIER, CHALLENGE)
    assert not mcp_oauth.verify_pkce("w" * 64, CHALLENGE)
    assert not mcp_oauth.verify_pkce("short", CHALLENGE)


def test_client_id_may_come_in_a_basic_header():
    basic = lambda raw: "Basic " + base64.b64encode(raw.encode()).decode()  # noqa: E731
    assert mcp_oauth.client_id_from_basic(basic("mcp_abc:")) == "mcp_abc"
    assert mcp_oauth.client_id_from_basic(basic("mcp%5Fabc:secret")) == "mcp_abc"
    for bad in (None, "", "Bearer x", "Basic !!!", basic(":x")):
        assert mcp_oauth.client_id_from_basic(bad) is None


def test_write_needs_the_connection_switch_too():
    resolve = mcp_oauth.resolve_mcp_settings
    assert resolve(None) == {"enabled": False, "write": False}
    assert resolve({"mcp": {"enabled": False, "write": True}}) == {"enabled": False, "write": False}
    assert resolve({"mcp": ON_WRITE}) == {"enabled": True, "write": True}
    assert resolve({"mcp": {"enabled": "yes"}})["enabled"] is False


def test_granted_scope_never_exceeds_the_request():
    scope = mcp_oauth.grant_scope
    assert scope(None, True) == "gohotel.read gohotel.write" and scope(None, False) == "gohotel.read"
    assert scope("gohotel.read", True) == "gohotel.read"  # ilova yozishni so'ramagan
    assert scope("gohotel.read gohotel.write offline_access", True) == "gohotel.read gohotel.write offline_access"
    assert scope("gohotel.write offline_access", False) == "gohotel.read offline_access"
    assert scope("admin everything", True) == "gohotel.read"


def test_discovery_documents_point_at_each_other():
    resource, server = mcp_oauth.protected_resource_metadata(), mcp_oauth.authorization_server_metadata()
    assert resource["resource"] == "https://gohotels.uz/api/v1/mcp"
    assert resource["authorization_servers"] == [server["issuer"]]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint"].startswith(server["issuer"] + "/")
    assert server["registration_endpoint"].startswith(server["issuer"] + "/")
    assert 'resource_metadata="https://gohotels.uz/.well-known/oauth-protected-resource/api/v1/mcp"' in (
        mcp_oauth.www_authenticate()
    )


# -------------------------------------------------------------------- OAuth --


def test_registration_rejects_unsafe_redirects():
    async def body(session):
        svc = McpOAuthService(session)
        for bad in ([], ["http://evil.example/cb"], "https://a.example/cb", [REDIRECT] * 11):
            with pytest.raises(OAuthError) as err:
                await svc.register({"redirect_uris": bad})
            assert err.value.error == "invalid_redirect_uri"
        made = await svc.register({"redirect_uris": [REDIRECT, REDIRECT]})
        assert made["redirect_uris"] == [REDIRECT] and made["token_endpoint_auth_method"] == "none"
        assert made["client_name"] == "MCP client"

    run(body)


def test_request_is_checked_before_the_employee_sees_it():
    async def body(session):
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        for bad, code in (
            (request("nobody"), "invalid_client"),
            (request(cid, redirect_uri="https://evil.example/cb"), "invalid_request"),
            (request(cid, response_type="token"), "unsupported_response_type"),
            (request(cid, code_challenge_method="plain"), "invalid_request"),
            (request(cid, code_challenge=None), "invalid_request"),
            (request(cid, resource="https://other.example/mcp"), "invalid_target"),
        ):
            with pytest.raises(OAuthError) as err:
                await svc.check_request(bad)
            assert err.value.error == code
        for mine in ("https://gohotels.uz/api/v1/mcp", "https://gohotels.uz/api/v1/mcp/", "https://gohotels.uz"):
            await svc.check_request(request(cid, resource=mine))
        info = await svc.consent_info(staff(), request(cid))
        assert info == {"client_name": "MCP client", "redirect_host": "claude.ai", "staff": True,
                        "enabled": True, "write": False}
        branch = await session.get(Branch, BRANCH)
        branch.settings = {"mcp": ON_WRITE}
        assert (await svc.consent_info(staff(), request(cid)))["write"] is True
        # Ilova faqat o'qishni so'ragan bo'lsa, yozish taklif qilinmaydi
        assert (await svc.consent_info(staff(), request(cid, scope="gohotel.read")))["write"] is False

    run(body, mcp=ON)


def test_nobody_connects_until_the_branch_allows_it():
    async def body(session):
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        with pytest.raises(ForbiddenException) as err:
            await svc.approve(staff(), request(cid), False)
        assert err.value.error_code == "MCP_DISABLED"

    run(body)


def test_only_hotel_staff_connect():
    async def body(session):
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        # Sozlovchi mehmonxonada administrator bo'lib ko'rinadi, lekin xodim emas
        with pytest.raises(ForbiddenException) as err:
            await svc.approve(staff(actual_user_type="CONFIGURATOR", user_type="ADMIN"), request(cid), False)
        assert err.value.error_code == "MCP_STAFF_ONLY"

    run(body, mcp=ON)


def test_code_is_single_use_and_bound_to_the_verifier():
    async def body(session):
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        redirect, _ = await svc.approve(staff(), request(cid), False)
        query = parse_qs(urlsplit(redirect).query)
        assert redirect.startswith(REDIRECT + "?") and query["state"] == ["st-1"]
        assert query["iss"] == ["https://gohotels.uz"]
        form = {"code": query["code"][0], "client_id": cid, "redirect_uri": REDIRECT, "code_verifier": VERIFIER}
        for wrong in ({"code_verifier": "w" * 64}, {"redirect_uri": REDIRECT + "/x"}, {"client_id": "nobody"},
                      {"code": "guess"}):
            with pytest.raises(OAuthError) as err:
                await svc.exchange_code({**form, **wrong})
            assert err.value.error == "invalid_grant"
        tokens = await svc.exchange_code(form)
        assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600 and tokens["refresh_token"]
        with pytest.raises(OAuthError):
            await svc.exchange_code(form)
        # OAuth 2.1: token so'rovida redirect_uri bo'lmasligi mumkin — kodni PKCE bog'laydi
        redirect, _ = await svc.approve(staff(), request(cid), False)
        code = parse_qs(urlsplit(redirect).query)["code"][0]
        with pytest.raises(OAuthError):
            await svc.exchange_code({"code": code, "client_id": cid, "code_verifier": "w" * 64})
        assert (await svc.exchange_code({"code": code, "client_id": cid, "code_verifier": VERIFIER}))["access_token"]

    run(body, mcp=ON)


def test_expired_code_is_refused():
    async def body(session):
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        redirect, grant = await svc.approve(staff(), request(cid), False)
        grant.code_expires_at = mcp_oauth._now() - timedelta(seconds=1)
        with pytest.raises(OAuthError):
            await svc.exchange_code({"code": parse_qs(urlsplit(redirect).query)["code"][0], "client_id": cid,
                                     "redirect_uri": REDIRECT, "code_verifier": VERIFIER})

    run(body, mcp=ON)


def test_write_scope_needs_both_the_branch_and_the_employee():
    async def body(session):
        _, _, _, _, asked = await connect(session, write=True)
        assert asked["scope"] == "gohotel.read gohotel.write"
        _, _, _, _, not_asked = await connect(session, write=False)
        assert not_asked["scope"] == "gohotel.read"
        svc = McpOAuthService(session)
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        _, grant = await svc.approve(staff(), request(cid, scope="gohotel.read offline_access"), True)
        assert grant.scope == "gohotel.read offline_access"

    run(body, mcp=ON_WRITE)

    async def read_only_branch(session):
        _, _, _, _, tokens = await connect(session, write=True)
        assert tokens["scope"] == "gohotel.read"

    run(read_only_branch, mcp=ON)


def test_refresh_token_rotates_with_a_short_grace():
    async def body(session):
        svc, cid, grant, _, first = await connect(session)
        second = await svc.refresh({"refresh_token": first["refresh_token"], "client_id": cid})
        assert second["refresh_token"] != first["refresh_token"]
        # Javob yo'lda yo'qolgan bo'lsa: oldingi token qisqa muddat yaroqli
        third = await svc.refresh({"refresh_token": first["refresh_token"]})
        assert third["refresh_token"]
        grant.rotated_at = mcp_oauth._now() - mcp_oauth.ROTATION_GRACE - timedelta(seconds=1)
        with pytest.raises(OAuthError) as err:
            await svc.refresh({"refresh_token": second["refresh_token"]})
        assert err.value.error == "invalid_grant"
        fourth = await svc.refresh({"refresh_token": third["refresh_token"]})
        with pytest.raises(OAuthError):
            await svc.refresh({"refresh_token": fourth["refresh_token"], "client_id": "nobody"})
        grant.expires_at = mcp_oauth._now() - timedelta(seconds=1)
        with pytest.raises(OAuthError):
            await svc.refresh({"refresh_token": fourth["refresh_token"]})
        with pytest.raises(OAuthError):
            await svc.token({"grant_type": "password"})

    run(body, mcp=ON)


# ------------------------------------------------------------ MCP so'rovi --


def test_access_carries_the_employees_current_rights():
    async def body(session):
        perm = Permission(id=uuid.uuid4(), code="reservations.view", name="Bronlar", module="reservations",
                          is_active=True)
        session.add(perm)
        session.add(UserPermission(user_id=USER, permission_id=perm.id, hotel_id=HOTEL, granted_by=USER))
        await session.flush()
        svc, _, grant, _, tokens = await connect(session, write=True)
        access = await svc.resolve_access(tokens["access_token"])
        assert (access.user_name, access.hotel_name, access.branch_name) == ("Dilnoza Karimova", "Grand", "Markaz")
        assert access.permissions == ["reservations.view"] and access.write and access.client_name == "Claude"
        assert grant.last_used_at is not None
        inner = decode_token(access.auth.token)
        assert inner["type"] == "access" and inner["sub"] == str(USER) and inner["device_id"] is None
        assert inner["permissions"] == ["reservations.view"] and inner["branch_id"] == str(BRANCH)
        # MCP tokeni oddiy API uchun yaroqsiz: boshqa manzilga (aud) berilgan va turi "access" emas
        assert (decode_token(tokens["access_token"]) or {}).get("type") != "access"
        assert mcp_oauth.decode_mcp_token(tokens["access_token"])["type"] == "mcp"

    run(body, mcp=ON_WRITE)


def test_only_real_mcp_tokens_get_in():
    async def body(session):
        svc, _, grant, _, tokens = await connect(session)
        login_token = create_access_token({"sub": str(USER), "gid": str(grant.id)})
        for bad in ("garbage", login_token, tokens["refresh_token"]):
            with pytest.raises(AccessDenied) as err:
                await svc.resolve_access(bad)
            assert err.value.reauth

    run(body, mcp=ON)


def test_access_stops_at_once_when_anything_is_switched_off():
    async def body(session):
        svc, _, grant, _, tokens = await connect(session, write=True)
        token = tokens["access_token"]
        user, branch = await session.get(User, USER), await session.get(Branch, BRANCH)

        branch.settings = {"mcp": ON}  # yozish o'chirildi
        assert not (await svc.resolve_access(token)).write

        branch.settings = {}
        with pytest.raises(AccessDenied) as err:
            await svc.resolve_access(token)
        assert not err.value.reauth
        branch.settings = {"mcp": ON_WRITE}

        user.status = "BLOCKED"
        with pytest.raises(AccessDenied) as err:
            await svc.resolve_access(token)
        assert not err.value.reauth
        user.status = "ACTIVE"

        (await session.get(Hotel, HOTEL)).status = "SUSPENDED"
        with pytest.raises(AccessDenied):
            await svc.resolve_access(token)
        (await session.get(Hotel, HOTEL)).status = "ACTIVE"

        await svc.revoke(grant.id, staff(), manage=False)
        with pytest.raises(AccessDenied) as err:
            await svc.resolve_access(token)
        assert err.value.reauth  # ulanish o'chirilgan — ilova qayta ulanishi kerak
        with pytest.raises(OAuthError):
            await svc.refresh({"refresh_token": tokens["refresh_token"]})

    run(body, mcp=ON_WRITE)


def test_admin_connection_follows_the_branch_list():
    """Filiallari cheklangan administrator: ulanish ochilgan filial undan
    olinsa — ulanish to'xtaydi (boshqa filialga jimgina o'tib ketmaydi)."""
    from app.application.services.hotel_admins import set_admin_branches

    async def body(session):
        svc, _, _, _, tokens = await connect(session)
        token = tokens["access_token"]
        assert (await svc.resolve_access(token)).branch_name == "Markaz"

        other = Branch(id=uuid.uuid4(), hotel_id=HOTEL, name="Filial", code="F", is_main_branch=False, settings={})
        session.add(other)
        await session.flush()
        user = await session.get(User, USER)
        await set_admin_branches(session, user, [other.id])
        with pytest.raises(AccessDenied) as err:
            await svc.resolve_access(token)
        assert err.value.reauth

        await set_admin_branches(session, user, [other.id, BRANCH])
        assert (await svc.resolve_access(token)).branch_name == "Markaz"

    run(body, mcp=ON, user_type="ADMIN")


def test_connections_list_and_revoke_rules():
    async def body(session):
        svc, _, grant, _, _ = await connect(session, write=True)
        other = staff(id=uuid.uuid4())
        mine = await svc.connections(HOTEL, USER)
        assert [(c["client_name"], c["user_name"], c["write"]) for c in mine] == [("Claude", "Dilnoza Karimova", True)]
        assert await svc.connections(HOTEL, other["id"]) == []
        assert len(await svc.connections(HOTEL)) == 1
        # Tugallanmagan ulanish (kod almashtirilmagan) ro'yxatda ko'rinmaydi
        cid = (await svc.register({"redirect_uris": [REDIRECT]}))["client_id"]
        await svc.approve(staff(), request(cid), False)
        assert len(await svc.connections(HOTEL)) == 1

        # Muddati o'tgan (90 kun ishlatilmagan) ulanish ham ko'rinmaydi
        live = grant.expires_at
        grant.expires_at = mcp_oauth._now() - timedelta(seconds=1)
        assert await svc.connections(HOTEL) == []
        grant.expires_at = live

        with pytest.raises(NotFoundException):
            await svc.revoke(grant.id, other, manage=False)
        with pytest.raises(NotFoundException):
            await svc.revoke(grant.id, staff(hotel_id=uuid.uuid4()), manage=True)
        await svc.revoke(grant.id, other, manage=True)
        assert await svc.connections(HOTEL) == []

    run(body, mcp=ON_WRITE)


# ---------------------------------------------------------------- asboblar --


def access(write=False, user_type="EMPLOYEE", permissions=()):
    return Access(
        grant_id=uuid.uuid4(), client_name="Claude", user_id=USER, user_name="Dilnoza Karimova",
        user_type=user_type, permissions=list(permissions), hotel_id=HOTEL, hotel_name="Grand",
        branch_id=BRANCH, branch_name="Markaz", write=write, auth=Auth(token="inner"),
    )


def rpc(method, params=None, msg_id=1, who=None):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method, **({"params": params} if params else {})}
    return asyncio.run(mcp_server.handle(message, who or access()))


def call(name, arguments=None, who=None):
    result = rpc("tools/call", {"name": name, "arguments": arguments or {}}, who=who)["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


@pytest.fixture
def api(monkeypatch):
    """Ichki API chaqiruvlari yozib olinadi; javob — `api.reply`."""
    class Recorder:
        calls: list = []
        reply = ApiResult(200, {"items": []}, {})

    recorder = Recorder()
    recorder.calls = []

    async def fake_call(method, path, auth, params=None, body=None):
        recorder.calls.append((method, path, params, body))
        return recorder.reply

    async def no_audit(*args):
        recorder.calls.append(("AUDIT", args[1].key, args[3]))

    monkeypatch.setattr(mcp_server, "call_api", fake_call)
    monkeypatch.setattr(mcp_server, "_audit", no_audit)
    return recorder


def test_handshake():
    reply = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x"}})
    assert reply["result"]["protocolVersion"] == "2025-06-18"
    assert reply["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert reply["result"]["serverInfo"]["name"] == "gohotel" and reply["result"]["instructions"]
    assert rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-11-25"
    assert rpc("ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert rpc("resources/list")["error"]["code"] == -32601
    # Bildirishnomaga javob yo'q
    assert asyncio.run(mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, access())) is None
    assert asyncio.run(mcp_server.handle([], access()))["error"]["code"] == -32600


def test_write_tool_is_listed_only_for_write_connections():
    names = lambda who: [t["name"] for t in rpc("tools/list", who=who)["result"]["tools"]]  # noqa: E731
    assert names(access()) == ["whoami", "find_api", "describe_api", "api_get"]
    assert names(access(write=True))[-1] == "api_action"
    tools = {t["name"]: t for t in rpc("tools/list", who=access(write=True))["result"]["tools"]}
    assert all(t["annotations"]["readOnlyHint"] for n, t in tools.items() if n != "api_action")
    assert tools["api_action"]["annotations"]["readOnlyHint"] is False
    assert rpc("tools/call", {"name": "drop_database"})["error"]["code"] == -32602


def test_whoami():
    data, is_error = call("whoami", who=access(permissions=["reservations.view"]))
    assert not is_error and data["user"] == "Dilnoza Karimova" and data["access"] == "read only"
    assert data["permissions"] == ["reservations.view"] and data["hotel"] == "Grand"
    assert call("whoami", who=access(write=True, user_type="ADMIN"))[0]["access"] == "read and change"


def test_reading_stays_inside_the_allowed_list(api):
    for path in ("/users", "/auth/me", "/mcp-connect/connections", "/superadmin/hotels", "/nope"):
        data, is_error = call("api_get", {"path": path}, who=access(user_type="ADMIN"))
        assert is_error and "not available" in data["error"], path
    assert api.calls == []

    api.reply = ApiResult(200, {"items": [{"id": "g1", "first_name": "Ali", "passport_number": "AA1234567",
                                           "pinfl": "12345678901234"}], "total": 1}, {"x-total-count": "1"})
    data, is_error = call("api_get", {"path": "/api/v1/guests", "params": {"search": "Ali", "hotel_id": "x"}},
                          who=access(user_type="ADMIN"))
    assert not is_error and api.calls == [("GET", "/guests/", {"search": "Ali"}, None)]
    row = data["rows"][0]
    assert row["first_name"] == "Ali" and "AA1234567" not in json.dumps(data) and "12345678901234" not in json.dumps(data)
    assert data["total_count"] == 1 and data["meta"] == {"total": 1}


def test_api_errors_reach_the_model_as_errors(api):
    api.reply = ApiResult(403, {"detail": "Ruxsat yo'q"}, {})
    data, is_error = call("api_get", {"path": "/rooms"}, who=access(user_type="ADMIN"))
    assert is_error and data == {"error": "HTTP 403", "detail": "Ruxsat yo'q"}


def test_large_lists_are_cut_and_say_so():
    rows = [{"id": i, "note": "x" * 900} for i in range(200)]
    data = json.loads(mcp_server.format_result({"items": rows}))
    assert data["truncated"] and 0 < data["returned_rows"] < 200 and "200" in data["note"]
    assert len(mcp_server.format_result({"items": rows})) < mcp_server.MAX_CHARS + 2000
    assert "truncated" not in json.loads(mcp_server.format_result([{"id": 1}]))


def test_read_only_connection_cannot_change_anything(api):
    data, is_error = call("api_action", {"method": "POST", "path": "/expenses", "body": {"title": "x"}})
    assert is_error and "read-only" in data["error"] and api.calls == []
    assert call("describe_api", {"method": "POST", "path": "/expenses"})[1]
    found, _ = call("find_api", {"query": "expense", "kind": "action"})
    assert found["endpoints"] == [] and "read-only" in found["note"]


def test_only_registered_actions_run(api):
    writer = access(write=True, user_type="ADMIN")
    for method, path in (("DELETE", "/expenses/1"), ("POST", "/users"), ("PUT", "/mcp-connect/settings"),
                         ("POST", "/mcp-connect/approve"), ("PUT", "/hotels/payment-edit-settings")):
        _, is_error = call("api_action", {"method": method, "path": path, "body": {}}, who=writer)
        assert is_error, (method, path)
    assert call("api_action", {"method": "POST", "path": "/expenses", "body": "x"}, who=writer)[1]
    assert api.calls == []

    api.reply = ApiResult(201, {"id": "e1", "title": "Suv", "amount": 50000}, {})
    data, is_error = call("api_action", {"method": "post", "path": "/expenses",
                                         "body": {"title": "Suv", "amount": 50000, "hacked": True}}, who=writer)
    assert not is_error and data["ok"] is True
    (method, path, _params, body), audit = api.calls
    assert (method, path) == ("POST", "/expenses/") and "hacked" not in body and body["title"] == "Suv"
    assert audit[0] == "AUDIT" and audit[2] == 201

    api.calls.clear()
    api.reply = ApiResult(403, {"detail": "Smena ochilmagan"}, {})
    data, is_error = call("api_action", {"method": "POST", "path": "/expenses", "body": {"title": "Suv"}}, who=writer)
    assert is_error and data["status"] == 403 and api.calls[-1][2] == 403  # rad etilgani ham jurnalga


# --------------------------------------------------------------------- HTTP --


def http():
    app = FastAPI()
    app.include_router(mcp_api.router, prefix="/api/v1")
    return TestClient(app)


def test_whole_flow_over_http(monkeypatch):
    """Ro'yxat → rozilik → token → MCP → yangilash → uzish, hammasi HTTP orqali."""
    from contextlib import asynccontextmanager

    from httpx import ASGITransport, AsyncClient

    from app.core.database import get_db

    async def body(session):
        @asynccontextmanager
        async def same_session():
            yield session

        async def db():
            yield session

        app = FastAPI()
        app.include_router(mcp_api.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = db
        monkeypatch.setattr(mcp_api, "_get_session_factory", lambda: same_session)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1") as http:
            made = await http.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT]})
            assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
            cid = made.json()["client_id"]
            redirect, grant = await McpOAuthService(session).approve(staff(), request(cid), False)
            # client_id Basic sarlavhasida, redirect_uri yo'q (OAuth 2.1) — ikkalasi ham qabul qilinadi
            basic = {"Authorization": "Basic " + base64.b64encode(f"{cid}:".encode()).decode()}
            form = {"grant_type": "authorization_code", "code": parse_qs(urlsplit(redirect).query)["code"][0],
                    "code_verifier": VERIFIER}
            bad = await http.post("/oauth/token", data={**form, "code_verifier": "w" * 64}, headers=basic)
            assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
            tokens = (await http.post("/oauth/token", data=form, headers=basic)).json()
            bearer = {"Authorization": "Bearer " + tokens["access_token"]}

            hello = await http.post("/mcp", headers=bearer, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            assert hello.status_code == 200 and hello.json()["result"]["protocolVersion"] == "2025-06-18"
            note = await http.post("/mcp", headers=bearer, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            assert note.status_code == 202 and not note.content
            batch = await http.post("/mcp", headers=bearer, json=[
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "whoami"}}])
            listed, me = batch.json()
            assert [t["name"] for t in listed["result"]["tools"]] == ["whoami", "find_api", "describe_api", "api_get"]
            assert json.loads(me["result"]["content"][0]["text"])["user"] == "Dilnoza Karimova"
            # Yangi MCP protokoli (2026-07-28) yo'q: "method not found" — ilova eski qo'l siqishga o'tadi
            probe = await http.post("/mcp", headers=bearer, json={"jsonrpc": "2.0", "id": 4, "method": "server/discover"})
            assert probe.json()["error"]["code"] == -32601
            assert (await http.post("/mcp", headers=bearer, content=b"{oops")).status_code == 400

            fresh = (await http.post("/oauth/token", data={
                "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})).json()
            assert fresh["refresh_token"] != tokens["refresh_token"]

            (await session.get(Branch, BRANCH)).settings = {}
            off = await http.post("/mcp", headers=bearer, json={"jsonrpc": "2.0", "id": 5, "method": "ping"})
            assert off.status_code == 403 and "www-authenticate" not in off.headers
            (await session.get(Branch, BRANCH)).settings = {"mcp": ON}

            await McpOAuthService(session).revoke(grant.id, staff(), manage=False)
            gone = await http.post("/mcp", headers=bearer, json={"jsonrpc": "2.0", "id": 6, "method": "ping"})
            assert gone.status_code == 401 and 'error="invalid_token"' in gone.headers["www-authenticate"]

    run(body, mcp=ON)


def test_endpoint_tells_clients_where_to_sign_in():
    client = http()
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}):
        res = client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
        assert res.status_code == 401
        challenge = res.headers["www-authenticate"]
        assert challenge.startswith("Bearer ") and "resource_metadata=" in challenge and "error=" not in challenge
    res = client.post("/api/v1/mcp", json={}, headers={"Authorization": "Bearer garbage"})
    assert res.status_code == 401 and 'error="invalid_token"' in res.headers["www-authenticate"]
    assert 'scope="gohotel.read gohotel.write"' in res.headers["www-authenticate"]
    assert client.get("/api/v1/mcp").status_code == 405
    assert client.delete("/api/v1/mcp").status_code == 405
