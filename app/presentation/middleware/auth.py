from uuid import UUID
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.application.services.configurator_access import (
    CONFIGURATOR_TYPE,
    effective_user_type,
)
from app.application.services import presence_service
from app.application.services.auth_service import forced_logout_error
from app.application.services.work_hours_access import assert_within_work_hours
from app.core.database import get_db
from app.infrastructure.auth.jwt import decode_token
from app.infrastructure.database.models.user_session import force_closed
from app.infrastructure.database.repositories.user_repo import UserRepository, SessionRepository
from app.infrastructure.tenant.branch_scope import (
    MUTATING_METHODS,
    acquire_branch_write_lock,
    set_branch_scope,
)
from sqlalchemy.ext.asyncio import AsyncSession

security = HTTPBearer(auto_error=False)

#: Filial yozuv qulfi olinmaydigan yo'llar (pastdagi izohga qarang)
LOCK_EXEMPT_PREFIXES = (
    "/api/v1/ai/",
    # Tashqi serverga (E-mehmon, E-POS) so'rov yuboradigan yo'llar: javob bir
    # necha soniya kutilishi mumkin — shu vaqt ichida filialdagi boshqa
    # yozuvlar (bron, to'lov) navbatda turib qolmasin. Ular faqat o'z
    # jadvaliga yozadi (yoki umuman yozmaydi).
    "/api/v1/emehmon/gate/",
    "/api/v1/fiscal/relay",
    # Faollik signali faqat o'z jadvaliga yozadi — filial navbatini band qilmasin
    "/api/v1/presence/",
)


async def assert_session_open(session: AsyncSession, payload: dict) -> None:
    """Token sessiyasi hamon ochiqmi — har so'rovda, bitta indeksli so'rov.

    Administrator xodimni hisobdan chiqargan yoki xodim parolini almashtirgan
    bo'lsa (sessiya majburan yopilgan), token muddati tugashini kutmay DARHOL
    401 `FORCED_LOGOUT` / `PASSWORD_CHANGED`.
    Xodim o'zi chiqqan yoki token yangilangan sessiyaning access tokeni
    avvalgidek muddatigacha ishlaydi; sessiya yozuvi bo'lmagan tokenlar
    (MCP ulanishi) ham.

    Sozlovchi istalgan mehmonxonaga kira oladi, shuning uchun uning tokeni
    boshqalarnikidan qat'iyroq tekshiriladi: panelda to'xtatilsa/o'chirilsa
    yoki boshqa mehmonxonaga o'tsa (eski sessiya yopiladi), eski token ham
    darhol ishlamay qoladi.
    """
    live = await SessionRepository(session).get_by_jti(payload.get("jti") or "")
    if force_closed(live):
        raise forced_logout_error(live)
    if payload.get("user_type") == CONFIGURATOR_TYPE and (
        live is None
        or live.revoked_at is not None
        or str(live.user_id) != str(payload.get("sub"))
    ):
        raise HTTPException(status_code=401, detail="Session revoked")


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    session: AsyncSession = Depends(get_db),
) -> dict:
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")

    token = credentials.credentials
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Invalid token type")

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    def _safe_uuid(value):
        try:
            return UUID(value) if value else None
        except (ValueError, TypeError, AttributeError):
            return None

    user_type = payload.get("user_type", "")
    hotel_id = _safe_uuid(payload.get("hotel_id"))

    await assert_session_open(session, payload)

    # --- Qurilma hamon ruxsat etilganmi ---
    #
    # Faqat kirishda tekshirish yetarli emas: administrator qurilmani
    # taqiqlasa yoki o'chirsa, unda allaqachon kirgan xodim token
    # muddatigacha (refresh bilan esa undan uzoq) ishlab yuraverardi.
    #
    # Qurilma tokenning o'zidan olinadi — u imzolangan va o'zgartirib
    # bo'lmaydi. Eski, qurilmasiz tokenlar uchun sarlavhaga tushamiz:
    # ular tabiiy ravishda tugaydi, lekin shu oraliqda ham tekshiruv
    # ishlashi kerak.
    device_id = payload.get("device_id") or request.headers.get("x-device-id")
    if device_id and hotel_id:
        from app.application.services.device_service import DeviceService

        await DeviceService(session).assert_session_allowed(
            hotel_id, device_id, user_type
        )

    # --- Filial: so'rov faqat shu filial ichida ishlaydi ---
    #
    # Xodim — HAR DOIM o'z yozuvidagi filial (administrator uni boshqa
    # filialga o'tkazsa, token yangilanishini kutmay darhol kuchga kiradi).
    # Administrator / sozlovchi — tokendagi tanlov. Bo'lmasa — asosiy filial.
    # Shundan keyin sessiyadagi barcha so'rovlar shu filial bilan
    # cheklanadi (app/infrastructure/tenant/branch_scope.py).
    #
    # Filiallari cheklangan administrator — faqat o'ziga biriktirilganlar
    # ichida: ro'yxat har so'rovda bazadan o'qiladi (sozlovchi o'zgartirsa
    # ochiq sessiya ham darhol yangi ro'yxat bilan ishlaydi), tokendagi
    # tanlov ro'yxatdan tashqarida bo'lsa e'tiborga olinmaydi.
    allowed_branches = None
    if user_type == "ADMIN" and hotel_id:
        from app.application.services.hotel_admins import (
            allowed_branch_ids,
            no_branch_error,
        )

        allowed_branches = await allowed_branch_ids(
            session, _safe_uuid(user_id), hotel_id
        )
        if allowed_branches is not None and not allowed_branches:
            raise no_branch_error()
    branch_id = await resolve_request_branch(
        session,
        _safe_uuid(user_id),
        hotel_id,
        None if user_type == "EMPLOYEE" else _safe_uuid(payload.get("branch_id")),
        allowed=allowed_branches,
    )
    set_branch_scope(session, hotel_id, branch_id)

    # --- Filial yozuv qulfi: bir xil filialdagi yozuvlar to'qnashmaydi ---
    #
    # Bitta filial ichidagi YOZUVCHI so'rovlar bitta tranzaksiya navbatiga
    # turadi (PostgreSQL advisory lock): ikkita bron/to'lov yozuvi qator
    # qulflarini teskari tartibda olib, bir-birini kutishi (deadlock)
    # bo'lmaydi. O'QISH so'rovlari qulflanmaydi — faqat yozuvlar
    # seriallashadi, navbat esa qisqa tranzaksiyalar uchun sezilmaydi.
    # Batafsil: app/infrastructure/tenant/branch_scope.py
    #
    # AI yordamchi yo'llari qulf olmaydi: ular faqat o'z jadvallariga yozadi,
    # biznes amalini esa ICHKI so'rov bilan bajaradi — o'sha so'rov qulfni
    # o'zi oladi. Tashqi so'rov qulfni ushlab tursa, ichkisi uni abadiy
    # kutib qolardi (app/application/services/ai/executor.py).
    path = request.scope.get("path") or request.url.path
    if (
        hotel_id
        and branch_id
        and request.method in MUTATING_METHODS
        and not path.startswith(LOCK_EXEMPT_PREFIXES)
    ):
        await acquire_branch_write_lock(session, hotel_id, branch_id)

    current_user = {
        "id": _safe_uuid(user_id),
        # Mehmonxona tanlagan sozlovchi shu mehmonxonada administrator kabi
        # ishlaydi; haqiqiy turi `actual_user_type` da (configurator_access)
        "user_type": effective_user_type(user_type, hotel_id),
        "actual_user_type": user_type,
        "hotel_id": hotel_id,
        "branch_id": branch_id,
        # None — cheklov yo'q; ro'yxat — administrator mas'ul filiallar
        "allowed_branch_ids": allowed_branches,
        "permissions": payload.get("permissions", []),
        "jti": payload.get("jti", ""),
        "device_id": device_id,
    }

    # So'rovlar jurnaliga kontekst: panel mehmonxona/foydalanuvchi bo'yicha
    # filtrlay olsin. Bu yerga faqat token tekshiruvidan o'tgan so'rov yetadi.
    request.state.api_log_context = {
        "hotel_id": str(hotel_id) if hotel_id else None,
        "branch_id": str(branch_id) if branch_id else None,
        "user_id": str(current_user["id"]) if current_user.get("id") else None,
        "user_type": current_user.get("actual_user_type")
        or current_user.get("user_type"),
    }

    # --- Ish vaqtidan tashqarida xodim ishlamaydi (sozlama yoqilgan bo'lsa) ---
    #
    # Shu yerda, chunki faqat bu nuqta BARCHA autentifikatsiyali so'rovlarni
    # qamraydi. Administrator, ruxsat belgisi bor xodim va ochiq smenadagi
    # qabulxona to'silmaydi; mehmonxona to'xtatilgan bo'lsa HOTEL_* ustun.
    # Batafsil: app/application/services/work_hours_access.py
    #
    # Yo'l `scope["path"]` dan olinadi — marshrutlash aynan shuni solishtiradi.
    # `request.url.path` URL'ni qayta tahlil qiladi: `%3F`/`%23` (dekodlangan
    # `?`/`#`) dan keyingi qismni kesib tashlaydi, shunda
    # `/notifications/register-device%3F/...` kabi so'rov ochiq yo'l bo'lib
    # ko'rinib, to'siqni chetlab o'tardi.
    await assert_within_work_hours(
        session, current_user, request.scope.get("path") or request.url.path
    )

    # Mobil ilova alohida faollik signali yubormaydi — uning har so'rovi
    # signal (veb-panel o'zi yuboradi: POST /presence/ping). presence_service
    if (request.headers.get("user-agent") or "").startswith("Dart/"):
        presence_service.touch_later(current_user)

    return current_user


async def resolve_request_branch(
    session: AsyncSession,
    user_id: UUID | None,
    hotel_id: UUID | None,
    token_branch_id: UUID | None,
    allowed: list[UUID] | None = None,
) -> UUID | None:
    """So'rov filiali: tokendagi (shu mehmonxonaniki bo'lsa), aks holda
    xodim yozuvidagi, u ham bo'lmasa — mehmonxonaning asosiy filiali.

    `allowed` — filiallari cheklangan administratorning ro'yxati (asosiysi
    birinchi): filial faqat shu ro'yxatdan tanlanadi, mos kelmasa —
    ro'yxatning birinchisi. Hech qachon ro'yxatdan tashqariga chiqmaydi.

    Filial yozuvi sessiyaga (identity map) yuklanadi — keyin shu so'rovdagi
    sozlama o'qishlari (branch_settings) bazaga qayta bormaydi.
    """
    if hotel_id is None:
        return None
    from sqlalchemy import select

    from app.infrastructure.database.models.branch import Branch
    from app.infrastructure.database.models.user import User

    if allowed is not None:
        from app.application.services.hotel_admins import pick_branch

        chosen = pick_branch(allowed, token_branch_id)
        if chosen is not None:
            await session.get(Branch, chosen)
        return chosen
    if token_branch_id is not None:
        branch = await session.get(Branch, token_branch_id)
        if branch is not None and str(branch.hotel_id) == str(hotel_id):
            return branch.id
    if user_id is not None:
        own = (
            await session.execute(
                select(Branch)
                .join(User, User.branch_id == Branch.id)
                .where(User.id == user_id, Branch.hotel_id == hotel_id)
            )
        ).scalars().first()
        if own is not None:
            return own.id
    main = (
        await session.execute(
            select(Branch)
            .where(Branch.hotel_id == hotel_id)
            .order_by(Branch.is_main_branch.desc(), Branch.created_at, Branch.id)
            .limit(1)
        )
    ).scalars().first()
    return main.id if main is not None else None


def require_permission(permission_code: str):
    async def permission_checker(
        current_user: dict = Depends(get_current_user),
    ) -> dict:
        user_type = current_user.get("user_type", "")
        if user_type == "SUPER_ADMIN":
            return current_user
        if user_type == "ADMIN":
            return current_user
        permissions = current_user.get("permissions", [])
        if permission_code not in permissions:
            raise HTTPException(
                status_code=403,
                detail=f"Missing required permission: {permission_code}",
            )
        return current_user

    return permission_checker


def require_any_permission(*permission_codes: str):
    """Ro'yxatdagi ruxsatlardan kamida bittasi bo'lsa o'tadi; administrator
    va tizim ma'muri — `require_permission` dagidek — har doim."""

    async def permission_checker(
        current_user: dict = Depends(get_current_user),
    ) -> dict:
        if current_user.get("user_type", "") in ("SUPER_ADMIN", "ADMIN"):
            return current_user
        permissions = current_user.get("permissions", [])
        if not any(code in permissions for code in permission_codes):
            raise HTTPException(
                status_code=403,
                detail=f"Missing required permission: {' | '.join(permission_codes)}",
            )
        return current_user

    return permission_checker
