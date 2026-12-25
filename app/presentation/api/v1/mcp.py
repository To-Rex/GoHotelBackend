"""MCP — tashqi AI ilovalar (Claude, ChatGPT, ...) uchun ulanish.

* `POST /mcp` — MCP serveri (Streamable HTTP, holatsiz JSON javob);
* `POST /oauth/register`, `POST /oauth/token` — OAuth 2.1 (ochiq, PKCE);
* `/mcp-connect/*` — sayt uchun: rozilik sahifasi, sozlama, ulanishlar.

Hisob va qoidalar: services/mcp_oauth.py, services/mcp_server.py.
"""
import json
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services import mcp_oauth, mcp_server
from app.application.services.audit_service import AuditService
from app.application.services.branch_settings import settings_owner
from app.application.services.configurator_access import (
    actual_user_type,
    assert_can_manage_settings,
    can_manage_settings,
)
from app.application.services.mcp_oauth import AccessDenied, McpOAuthService, OAuthError
from app.core.database import _get_session_factory, get_db
from app.core.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.presentation.middleware.auth import get_current_user

router = APIRouter()

MAX_BODY = 256 * 1024
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


# ------------------------------------------------------------ MCP serveri --


def _rpc_error(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": message}},
        status_code=status,
        headers=headers,
    )


@router.post("/mcp", include_in_schema=False)
async def mcp_endpoint(request: Request) -> Response:
    # Origin tekshirilmaydi: bu ochiq server, har so'rov Bearer token bilan
    # keladi (cookie yo'q) — brauzer orqali begona sahifa hech narsa qila olmaydi.
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return _rpc_error(401, "Authorization required", {"WWW-Authenticate": mcp_oauth.www_authenticate()})
    try:
        # Qisqa, alohida sessiya: ichki API chaqiruvi davomida ulanish band turmaydi
        async with _get_session_factory()() as session:
            access = await McpOAuthService(session).resolve_access(token.strip())
            await session.commit()
    except AccessDenied as exc:
        if exc.reauth:
            return _rpc_error(
                401, exc.message, {"WWW-Authenticate": mcp_oauth.www_authenticate("invalid_token")}
            )
        return _rpc_error(403, exc.message)

    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _rpc_error(413, "Request too large")
    try:
        message = json.loads(raw)
    except ValueError:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400
        )
    if isinstance(message, list) and message:
        # To'plam (2025-03-26 mijozlari): har xabarga alohida javob
        replies = [r for r in [await mcp_server.handle(m, access) for m in message[:50]] if r is not None]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await mcp_server.handle(message, access)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


@router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
async def mcp_no_stream() -> Response:
    """Server o'zi xabar yubormaydi va sessiya saqlamaydi."""
    return Response(status_code=405, headers={"Allow": "POST"})


# ------------------------------------------------------------------ OAuth --


def _oauth_error(exc: OAuthError) -> JSONResponse:
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description}, status_code=exc.status, headers=NO_STORE
    )


@router.post("/oauth/register", include_in_schema=False)
async def oauth_register(request: Request, session: AsyncSession = Depends(get_db)) -> Response:
    try:
        data = json.loads((await request.body())[:MAX_BODY])
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return _oauth_error(OAuthError("invalid_client_metadata", "Body must be a JSON object"))
    try:
        return JSONResponse(await McpOAuthService(session).register(data), status_code=201, headers=NO_STORE)
    except OAuthError as exc:
        return _oauth_error(exc)


@router.post("/oauth/token", include_in_schema=False)
async def oauth_token(request: Request, session: AsyncSession = Depends(get_db)) -> Response:
    form = dict(parse_qsl((await request.body())[:MAX_BODY].decode("utf-8", "replace")))
    if not form.get("client_id"):
        basic = mcp_oauth.client_id_from_basic(request.headers.get("authorization"))
        if basic:
            form["client_id"] = basic
    try:
        tokens = await McpOAuthService(session).token(form)
    except OAuthError as exc:
        return _oauth_error(exc)
    # Javob yuborilishidan OLDIN saqlanadi: aks holda ilova yangi token bilan
    # kelganda u hali bazada bo'lmasligi mumkin
    await session.commit()
    return JSONResponse(tokens, headers=NO_STORE)


# ------------------------------------------------------- sayt: rozilik --


class AuthorizeParams(BaseModel):
    client_id: str | None = None
    redirect_uri: str | None = None
    response_type: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    state: str | None = None
    scope: str | None = None
    resource: str | None = None


class ApproveRequest(AuthorizeParams):
    write: bool = False


def _bad_request(exc: OAuthError) -> ValidationException:
    return ValidationException(f"Ulanish so'rovi noto'g'ri: {exc.description}", "MCP_BAD_REQUEST")


@router.post("/mcp-connect/preview")
async def consent_preview(
    data: AuthorizeParams,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Rozilik sahifasi uchun: qaysi ilova, qayerga qaytadi, nima mumkin."""
    try:
        return await McpOAuthService(session).consent_info(current_user, data.model_dump())
    except OAuthError as exc:
        raise _bad_request(exc) from exc


@router.post("/mcp-connect/approve")
async def consent_approve(
    data: ApproveRequest,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    try:
        redirect_to, grant = await McpOAuthService(session).approve(
            current_user, data.model_dump(exclude={"write"}), data.write
        )
    except OAuthError as exc:
        raise _bad_request(exc) from exc
    await AuditService(session).log_action(
        hotel_id=current_user["hotel_id"],
        user_id=current_user["id"],
        action="MCP_CONNECT",
        entity_type="mcp",
        entity_id=grant.id,
        new_values={"scope": grant.scope},
    )
    return {"redirect_to": redirect_to}


@router.post("/mcp-connect/deny")
async def consent_deny(
    data: AuthorizeParams,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    try:
        return {"redirect_to": await McpOAuthService(session).deny(data.model_dump())}
    except OAuthError as exc:
        raise _bad_request(exc) from exc


# ------------------------------------------- sayt: sozlama va ulanishlar --


class McpSettingsRequest(BaseModel):
    enabled: bool
    write: bool = False


def _can_see_all(current_user: dict) -> bool:
    """Mehmonxonadagi barcha ulanishlar: administrator va sozlovchi."""
    return can_manage_settings(current_user) or actual_user_type(current_user) == "ADMIN"


def _settings_payload(owner_settings: dict | None, current_user: dict) -> dict:
    return {
        **mcp_oauth.resolve_mcp_settings(owner_settings),
        "url": mcp_oauth.resource_url(),
        "can_manage": can_manage_settings(current_user),
        "can_see_all": _can_see_all(current_user),
    }


@router.get("/mcp-connect/settings")
async def get_mcp_settings(
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    owner = await settings_owner(session, current_user.get("hotel_id"))
    return _settings_payload(owner.settings if owner else None, current_user)


@router.put("/mcp-connect/settings")
async def save_mcp_settings(
    data: McpSettingsRequest,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Saqlash — faqat sozlovchi (boshqa sozlamalar kabi)."""
    assert_can_manage_settings(current_user)
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        raise ForbiddenException("Hotel context required")
    owner = await settings_owner(session, hotel_id)
    if not owner:
        raise NotFoundException("Hotel not found", "HOTEL_NOT_FOUND")
    new_settings = dict(owner.settings or {})
    new_settings[mcp_oauth.SETTINGS_KEY] = {"enabled": data.enabled, "write": data.enabled and data.write}
    owner.settings = new_settings
    await session.flush()
    return _settings_payload(new_settings, current_user)


@router.get("/mcp-connect/connections")
async def list_connections(
    scope: str = "mine",
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """`scope=all` — mehmonxonadagi barcha xodimlarniki (administrator, sozlovchi)."""
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        return []
    everyone = scope == "all" and _can_see_all(current_user)
    return await McpOAuthService(session).connections(hotel_id, None if everyone else current_user["id"])


@router.delete("/mcp-connect/connections/{grant_id}", status_code=204)
async def revoke_connection(
    grant_id: UUID,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
) -> Response:
    grant = await McpOAuthService(session).revoke(grant_id, current_user, _can_see_all(current_user))
    await AuditService(session).log_action(
        hotel_id=grant.hotel_id,
        user_id=current_user["id"],
        action="MCP_REVOKE",
        entity_type="mcp",
        entity_id=grant.id,
        old_values={"user_id": str(grant.user_id), "scope": grant.scope},
    )
    return Response(status_code=204)
