"""MCP ulanishlari uchun OAuth 2.1 avtorizatsiya serveri.

Tashqi AI ilova (Claude, ChatGPT, ...) tizimga xodim NOMIDAN ulanadi:

1. ilova o'zini ro'yxatdan o'tkazadi (`register`, RFC 7591);
2. xodim saytda (o'z sessiyasida) rozilik beradi (`approve`) — ilova bir
   martalik kod oladi;
3. kod tokenlarga almashtiriladi (`exchange_code`, PKCE S256 majburiy):
   1 soatlik kirish tokeni va almashib turadigan yangilash tokeni.

Kirish tokeni oddiy API'da ISHLAMAYDI (`type: "mcp"` — `get_current_user`
faqat `access` turini qabul qiladi). MCP serveri har chaqiruvda xodimni
bazadan qayta o'qiydi va uning HOZIRGI huquqlari bilan ichki, tashqariga
chiqmaydigan token yasaydi (`resolve_access`) — ya'ni ruxsat olib
qo'yilsa, xodim bloklansa yoki ulanish o'chirilsa darhol kuchga kiradi.

Sozlama filial sozlamalarida (`mcp`): yoqilmagan bo'lsa hech kim ulana
olmaydi; yozuvchi amallar alohida yoqiladi.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
from uuid import UUID

from jose import JWTError, jwt
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.ai.executor import Auth
from app.application.services.branch_settings import settings_owner
from app.application.services.hotel_access import assert_hotel_active
from app.core.config import settings
from app.core.exceptions import ForbiddenException, NotFoundException
from app.infrastructure.auth.jwt import create_access_token
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.oauth import OAuthClient, OAuthGrant
from app.infrastructure.database.models.user import User
from app.infrastructure.database.repositories.user_repo import UserRepository

SETTINGS_KEY = "mcp"
SCOPE_READ = "gohotel.read"
SCOPE_WRITE = "gohotel.write"
TOKEN_TYPE = "mcp"

ACCESS_TTL = timedelta(hours=1)
CODE_TTL = timedelta(minutes=5)
#: Ilova shuncha vaqt ishlatilmasa ulanish o'zi tugaydi (har yangilashda uzayadi)
REFRESH_TTL = timedelta(days=90)
#: Almashgan yangilash tokenining oldingisi shuncha vaqt yaroqli
ROTATION_GRACE = timedelta(seconds=60)
#: Ulanishi yo'q ilova yozuvi shuncha turadi (rozilik berilmagan urinishlar)
ORPHAN_CLIENT_TTL = timedelta(days=1)

MCP_PATH = "/api/v1/mcp"
STAFF_TYPES = ("ADMIN", "EMPLOYEE")


class OAuthError(Exception):
    """RFC 6749 xato javobi: {"error", "error_description"}."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error, self.description, self.status = error, description, status


class AccessDenied(Exception):
    """MCP so'rovi o'tmaydi. `reauth` — token yaroqsiz (401, ilova qayta
    ulanadi); aks holda 403 (ulanish bor, lekin hozir ishlamaydi)."""

    def __init__(self, message: str, reauth: bool = False):
        super().__init__(message)
        self.message, self.reauth = message, reauth


@dataclass
class Access:
    """Bitta MCP so'rovi kim nomidan va qanday huquq bilan bajariladi."""

    grant_id: UUID
    client_name: str
    user_id: UUID
    user_name: str
    user_type: str
    permissions: list[str]
    hotel_id: UUID
    hotel_name: str
    branch_id: UUID | None
    branch_name: str | None
    write: bool
    #: Ichki API chaqiruvi uchun token (tashqariga chiqmaydi)
    auth: Auth

    @property
    def ctx(self) -> dict:
        return {"user_type": self.user_type, "permissions": self.permissions}


# ------------------------------------------------------------ manzillar --


def public_url() -> str:
    return settings.PUBLIC_URL.rstrip("/")


def resource_url() -> str:
    return public_url() + MCP_PATH


def resource_metadata_url() -> str:
    return f"{public_url()}/.well-known/oauth-protected-resource{MCP_PATH}"


def protected_resource_metadata() -> dict:
    return {
        "resource": resource_url(),
        "authorization_servers": [public_url()],
        "scopes_supported": [SCOPE_READ, SCOPE_WRITE],
        "bearer_methods_supported": ["header"],
        "resource_name": "GoHotel",
    }


def authorization_server_metadata() -> dict:
    base = public_url()
    return {
        "issuer": base,
        # Rozilik sahifasi — sayt (xodim u yerda allaqachon tizimga kirgan)
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/api/v1/oauth/token",
        "registration_endpoint": f"{base}/api/v1/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE_READ, SCOPE_WRITE, "offline_access"],
        "authorization_response_iss_parameter_supported": True,
    }


def www_authenticate(error: str | None = None) -> str:
    # Ikkala doira taklif qilinadi: qaysi biri berilishini xodim rozilik sahifasida tanlaydi
    parts = [f'resource_metadata="{resource_metadata_url()}"', f'scope="{SCOPE_READ} {SCOPE_WRITE}"']
    if error:
        parts.insert(0, f'error="{error}"')
    return "Bearer " + ", ".join(parts)


# ------------------------------------------------------------- yordamchi --


def resolve_mcp_settings(owner_settings: dict | None) -> dict:
    raw = (owner_settings or {}).get(SETTINGS_KEY) or {}
    enabled = raw.get("enabled") is True
    return {"enabled": enabled, "write": enabled and raw.get("write") is True}


def valid_redirect_uri(uri: object) -> bool:
    """HTTPS yoki shu kompyuterning o'zi (localhost) — MCP talabi."""
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_pkce(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier or "") <= 128:
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return secrets.compare_digest(digest.decode(), challenge or "")


def with_query(uri: str, **params: str | None) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit(parts._replace(query=urlencode(query)))


def grant_scope(requested: str | None, write: bool) -> str:
    """Beriladigan doira: ilova SO'RAGANIDAN ko'p berilmaydi (so'ramagan
    bo'lsa — cheklovsiz). `offline_access` so'ralsa javobda ham qaytadi —
    yangilash tokeni baribir har doim beriladi."""
    asked = (requested or "").split()
    scopes = [SCOPE_READ]
    if write and (not asked or SCOPE_WRITE in asked):
        scopes.append(SCOPE_WRITE)
    if "offline_access" in asked:
        scopes.append("offline_access")
    return " ".join(scopes)


def _same_resource(value: str | None) -> bool:
    """`resource` (RFC 8707): shu server (ba'zi ilovalar faqat sayt manzilini
    yuboradi). Token baribir faqat MCP manzili uchun beriladi."""
    return not value or value.rstrip("/") in (resource_url(), public_url())


def client_id_from_basic(header: str | None) -> str | None:
    """Ba'zi ilovalar `client_id` ni forma o'rniga Basic sarlavhasida yuboradi."""
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        return unquote(base64.b64decode(value.strip()).decode().split(":", 1)[0]) or None
    except ValueError:
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime | None) -> datetime | None:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def create_mcp_token(grant: OAuthGrant) -> str:
    payload = {
        "type": TOKEN_TYPE,
        "iss": public_url(),
        "aud": resource_url(),
        "sub": str(grant.user_id),
        "gid": str(grant.id),
        "exp": _now() + ACCESS_TTL,
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_mcp_token(token: str) -> dict | None:
    """Faqat shu server uchun berilgan MCP tokeni (boshqa tur yoki boshqa
    manzil uchun berilgan token o'tmaydi)."""
    try:
        payload = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM], audience=resource_url()
        )
    except JWTError:
        return None
    return payload if payload.get("type") == TOKEN_TYPE and payload.get("gid") else None


#: Ulanish → oxirgi "ishlatildi" yozuvi (monotonic); har chaqiruvda yozilmasin
_touched: dict[UUID, float] = {}


class McpOAuthService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ------------------------------------------------- ro'yxatdan o'tish --

    async def register(self, data: dict) -> dict:
        uris = data.get("redirect_uris")
        if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or not all(map(valid_redirect_uri, uris)):
            raise OAuthError(
                "invalid_redirect_uri", "redirect_uris must be 1-10 https (or localhost http) URLs without fragments"
            )
        name = data.get("client_name")
        client = OAuthClient(
            client_id="mcp_" + secrets.token_urlsafe(24),
            client_name=(name.strip()[:120] if isinstance(name, str) and name.strip() else "MCP client"),
            redirect_uris=list(dict.fromkeys(uris)),
        )
        # shortcut: ochiq ro'yxatdan o'tishda chegara yo'q, faqat egasiz eski
        # yozuvlar tozalanadi; suiiste'mol kuzatilsa IP bo'yicha limit kerak
        used = select(OAuthGrant.client_id)
        await self.session.execute(
            delete(OAuthClient).where(
                OAuthClient.created_at < _now() - ORPHAN_CLIENT_TTL, OAuthClient.id.not_in(used)
            )
        )
        self.session.add(client)
        await self.session.flush()
        return {
            "client_id": client.client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    async def _client(self, client_id: str | None) -> OAuthClient | None:
        if not client_id:
            return None
        return (
            await self.session.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
        ).scalars().first()

    # ------------------------------------------------------------ rozilik --

    async def check_request(self, params: dict) -> OAuthClient:
        """Avtorizatsiya so'rovini tekshiradi. Xato bo'lsa ilovaga
        QAYTARILMAYDI (manzil ishonchli emas) — sahifada ko'rsatiladi."""
        client = await self._client(params.get("client_id"))
        if client is None:
            raise OAuthError("invalid_client", "Unknown client_id")
        if params.get("redirect_uri") not in client.redirect_uris:
            raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
        if params.get("response_type") != "code":
            raise OAuthError("unsupported_response_type", "response_type must be code")
        challenge = params.get("code_challenge") or ""
        if params.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
            raise OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required")
        if not _same_resource(params.get("resource")):
            raise OAuthError("invalid_target", "resource must be " + resource_url())
        return client

    async def consent_info(self, current_user: dict, params: dict) -> dict:
        client = await self.check_request(params)
        owner = await settings_owner(self.session, current_user.get("hotel_id"), current_user.get("branch_id"))
        mcp = resolve_mcp_settings(owner.settings if owner else None)
        return {
            "client_name": client.client_name,
            "redirect_host": urlsplit(params["redirect_uri"]).hostname,
            "staff": current_user.get("actual_user_type") in STAFF_TYPES and bool(current_user.get("hotel_id")),
            "enabled": mcp["enabled"],
            # Yozish: filial ruxsat bergan VA ilova so'ragan bo'lsa
            "write": SCOPE_WRITE in grant_scope(params.get("scope"), mcp["write"]).split(),
        }

    async def approve(self, current_user: dict, params: dict, write: bool) -> tuple[str, OAuthGrant]:
        """Xodim rozilik berdi: ulanish yaratiladi, ilovaga qaytish manzili
        (bir martalik kod bilan) qaytadi."""
        client = await self.check_request(params)
        info = await self.consent_info(current_user, params)
        if not info["staff"]:
            raise ForbiddenException("AI ilovani faqat mehmonxona xodimi ulay oladi", "MCP_STAFF_ONLY")
        if not info["enabled"]:
            raise ForbiddenException("Bu filialda AI ilovalarni ulash yoqilmagan", "MCP_DISABLED")
        # Almashtirilmay qolgan eski kodlar va muddati o'tgan ulanishlar
        await self.session.execute(
            delete(OAuthGrant).where(
                or_(
                    and_(OAuthGrant.refresh_hash.is_(None), OAuthGrant.code_expires_at < _now()),
                    OAuthGrant.expires_at < _now(),
                )
            )
        )
        code = secrets.token_urlsafe(32)
        grant = OAuthGrant(
            hotel_id=current_user["hotel_id"],
            branch_id=current_user.get("branch_id"),
            user_id=current_user["id"],
            client_id=client.id,
            scope=grant_scope(params.get("scope"), write and info["write"]),
            code_hash=_hash(code),
            code_challenge=params["code_challenge"],
            redirect_uri=params["redirect_uri"],
            code_expires_at=_now() + CODE_TTL,
        )
        self.session.add(grant)
        await self.session.flush()
        redirect = with_query(params["redirect_uri"], code=code, state=params.get("state"), iss=public_url())
        return redirect, grant

    async def deny(self, params: dict) -> str:
        await self.check_request(params)
        return with_query(
            params["redirect_uri"], error="access_denied", state=params.get("state"), iss=public_url()
        )

    # ------------------------------------------------------------ tokenlar --

    def _tokens(self, grant: OAuthGrant) -> dict:
        refresh = secrets.token_urlsafe(40)
        grant.prev_refresh_hash, grant.rotated_at = grant.refresh_hash, _now()
        grant.refresh_hash = _hash(refresh)
        grant.expires_at = _now() + REFRESH_TTL
        return {
            "access_token": create_mcp_token(grant),
            "token_type": "Bearer",
            "expires_in": int(ACCESS_TTL.total_seconds()),
            "refresh_token": refresh,
            "scope": grant.scope,
        }

    async def token(self, form: dict) -> dict:
        kind = form.get("grant_type")
        if kind == "authorization_code":
            return await self.exchange_code(form)
        if kind == "refresh_token":
            return await self.refresh(form)
        raise OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")

    async def exchange_code(self, form: dict) -> dict:
        grant = (
            await self.session.execute(
                select(OAuthGrant).where(OAuthGrant.code_hash == _hash(form.get("code") or "")).with_for_update()
            )
        ).scalars().first()
        client = await self._client(form.get("client_id"))
        if (
            grant is None
            or client is None
            or grant.client_id != client.id
            or _aware(grant.code_expires_at) < _now()
            # OAuth 2.1 da bu maydon majburiy emas (kodni PKCE bog'laydi); berilsa — mos bo'lishi shart
            or form.get("redirect_uri") not in (None, grant.redirect_uri)
            or not verify_pkce(form.get("code_verifier") or "", grant.code_challenge or "")
        ):
            raise OAuthError("invalid_grant", "Authorization code is invalid, expired or already used")
        if not _same_resource(form.get("resource")):
            raise OAuthError("invalid_target", "resource must be " + resource_url())
        grant.code_hash = grant.code_challenge = grant.redirect_uri = grant.code_expires_at = None
        tokens = self._tokens(grant)
        grant.prev_refresh_hash = None
        await self.session.flush()
        return tokens

    async def refresh(self, form: dict) -> dict:
        hashed = _hash(form.get("refresh_token") or "")
        grant = (
            await self.session.execute(
                select(OAuthGrant)
                .where(or_(OAuthGrant.refresh_hash == hashed, OAuthGrant.prev_refresh_hash == hashed))
                .with_for_update()
            )
        ).scalars().first()
        client = await self._client(form.get("client_id"))
        if grant is not None and grant.refresh_hash != hashed:
            # Oldingi token: faqat almashgandan keyingi qisqa oyna ichida
            if _aware(grant.rotated_at) is None or _now() - _aware(grant.rotated_at) > ROTATION_GRACE:
                grant = None
        if (
            grant is None
            or (client is not None and grant.client_id != client.id)
            or (form.get("client_id") and client is None)
            or _aware(grant.expires_at) is None
            or _aware(grant.expires_at) < _now()
        ):
            raise OAuthError("invalid_grant", "Refresh token is invalid, expired or revoked")
        tokens = self._tokens(grant)
        await self.session.flush()
        return tokens

    # ---------------------------------------------------------- ulanishlar --

    async def connections(self, hotel_id: UUID, user_id: UUID | None = None) -> list[dict]:
        """Faol ulanishlar: `user_id` berilsa faqat shu xodimniki."""
        stmt = (
            select(OAuthGrant, OAuthClient.client_name, User.first_name, User.last_name)
            .join(OAuthClient, OAuthClient.id == OAuthGrant.client_id)
            .join(User, User.id == OAuthGrant.user_id)
            .where(
                OAuthGrant.hotel_id == hotel_id,
                OAuthGrant.refresh_hash.is_not(None),
                OAuthGrant.expires_at > _now(),
            )
            .order_by(OAuthGrant.created_at.desc())
        )
        if user_id is not None:
            stmt = stmt.where(OAuthGrant.user_id == user_id)
        return [
            {
                "id": str(grant.id),
                "client_name": client_name,
                "user_id": str(grant.user_id),
                "user_name": f"{first or ''} {last or ''}".strip() or None,
                "write": SCOPE_WRITE in grant.scope.split(),
                "created_at": grant.created_at.isoformat() if grant.created_at else None,
                "last_used_at": grant.last_used_at.isoformat() if grant.last_used_at else None,
            }
            for grant, client_name, first, last in (await self.session.execute(stmt)).all()
        ]

    async def revoke(self, grant_id: UUID, current_user: dict, manage: bool) -> OAuthGrant:
        """Ulanishni uzadi: xodim — o'zinikini, boshqaruvchi — mehmonxonadagi istalganini."""
        grant = await self.session.get(OAuthGrant, grant_id)
        if (
            grant is None
            or str(grant.hotel_id) != str(current_user.get("hotel_id"))
            or (not manage and str(grant.user_id) != str(current_user.get("id")))
        ):
            raise NotFoundException("Ulanish topilmadi", "MCP_CONNECTION_NOT_FOUND")
        await self.session.delete(grant)
        await self.session.flush()
        return grant

    # ------------------------------------------------------- MCP so'rovi --

    async def resolve_access(self, token: str) -> Access:
        payload = decode_mcp_token(token)
        try:
            grant_id = UUID(str((payload or {}).get("gid")))
        except ValueError:
            grant_id = None
        grant = await self.session.get(OAuthGrant, grant_id) if grant_id else None
        if grant is None or grant.refresh_hash is None:
            raise AccessDenied("Token is invalid, expired or the connection was removed", reauth=True)
        user = await self.session.get(User, grant.user_id)
        if (
            user is None
            or user.is_deleted
            or user.status != "ACTIVE"
            or user.user_type not in STAFF_TYPES
            or str(user.hotel_id) != str(grant.hotel_id)
        ):
            raise AccessDenied("This GoHotel account is not active")
        try:
            await assert_hotel_active(self.session, grant.hotel_id, user.user_type)
        except ForbiddenException as exc:
            raise AccessDenied(str(exc.detail if hasattr(exc, "detail") else exc)) from exc
        # Xodim — har doim o'z filialida; administrator — rozilik bergan filialida
        branch_id = user.branch_id if user.user_type == "EMPLOYEE" else grant.branch_id
        owner = await settings_owner(self.session, grant.hotel_id, branch_id)
        mcp = resolve_mcp_settings(owner.settings if owner else None)
        if not mcp["enabled"]:
            raise AccessDenied("AI connections (MCP) are turned off for this hotel branch")
        if isinstance(owner, Branch):
            branch_id = owner.id
        if user.user_type == "ADMIN":
            # Filiallari cheklangan administrator: ulanish ochilgan filial
            # endi unga biriktirilmagan bo'lsa — qayta ulanish kerak
            from app.application.services.hotel_admins import allowed_branch_ids

            allowed = await allowed_branch_ids(self.session, user.id, grant.hotel_id)
            if allowed is not None and branch_id not in allowed:
                raise AccessDenied(
                    "This connection was made for a hotel branch you no longer manage",
                    reauth=True,
                )
        permissions: list[str] = []
        if user.user_type == "EMPLOYEE":
            permissions = [p["code"] for p in await UserRepository(self.session).get_user_permissions(user.id)]
        hotel = await self.session.get(Hotel, grant.hotel_id)
        client = await self.session.get(OAuthClient, grant.client_id)

        now = time.monotonic()
        if now - _touched.get(grant.id, float("-inf")) > 60:
            _touched[grant.id] = now
            grant.last_used_at = _now()

        internal = create_access_token(
            {
                "sub": str(user.id),
                "user_type": user.user_type,
                "hotel_id": str(grant.hotel_id),
                "branch_id": str(branch_id) if branch_id else None,
                "permissions": permissions,
                "jti": f"mcp:{grant.id}",
                "device_id": None,
            }
        )
        return Access(
            grant_id=grant.id,
            client_name=client.client_name if client else "MCP client",
            user_id=user.id,
            user_name=f"{user.first_name or ''} {user.last_name or ''}".strip() or user.username,
            user_type=user.user_type,
            permissions=permissions,
            hotel_id=grant.hotel_id,
            hotel_name=hotel.name if hotel else "",
            branch_id=branch_id,
            branch_name=owner.name if isinstance(owner, Branch) else None,
            write=mcp["write"] and SCOPE_WRITE in grant.scope.split(),
            auth=Auth(token=internal),
        )
