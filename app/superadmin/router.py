"""Boshqaruv paneli endpointlari — `/api/v1/superadmin`.

Bu marshrutlar mehmonxona endpointlaridan butunlay ajratilgan: ular
`require_active_hotel` ga ham, xodim tokeniga ham bog'liq emas. Yagona
kirish sharti — panel tokeni.
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, Path, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import (
    ForbiddenException,
    UnauthorizedException,
    ValidationException,
)
from app.superadmin import security
from app.application.services.app_store_service import AppStoreService
from app.application.services import app_upload_service
from app.application.services.app_upload_service import AppUploadService
from app.presentation.api.v1.apps import download_headers
from app.superadmin.broadcast_service import BroadcastService
from app.superadmin.enter_service import EnterService
from app.superadmin.estate_service import EstateService
from app.superadmin.system_service import SystemService
from app.superadmin.hotel_purge_service import HotelPurgeService
from app.superadmin.insight_service import InsightService
from app.infrastructure.push import firebase as push_firebase
from app.superadmin.models import PanelUser
from app.superadmin.push_config_service import PushConfigService
from app.superadmin.service import PanelAuthService

from app.superadmin import api_log

router = APIRouter()


# ------------------------------------------------------------ kirish --


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=200)


async def current_panel_user(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_db),
) -> PanelUser:
    """Panel tokenini tekshiradi.

    Xodim tokeni bu yerdan o'tmaydi: uning ichida `aud: superadmin`
    yo'q va `decode_token` uni rad etadi.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedException("Panel tokeni kerak")
    payload = security.decode_token(authorization.split(" ", 1)[1].strip())
    if not payload or not payload.get("sub"):
        raise UnauthorizedException("Token yaroqsiz yoki muddati tugagan")
    try:
        user_id = UUID(str(payload["sub"]))
    except ValueError:
        raise UnauthorizedException("Token yaroqsiz") from None
    return await PanelAuthService(session).current(user_id)


@router.post("/auth/login")
async def login(data: LoginRequest, session: AsyncSession = Depends(get_db)):
    """Panelga kirish. Muvaffaqiyatsiz urinishda sabab aytilmaydi."""
    return await PanelAuthService(session).login(data.email, data.password)


@router.get("/auth/me")
async def me(actor: PanelUser = Depends(current_panel_user)):
    return {
        "id": str(actor.id),
        "email": actor.email,
        "label": actor.label or security.ROOT_LABEL,
        "is_root": bool(actor.is_root),
    }


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=200)


@router.post("/auth/change-password")
async def change_password(
    data: ChangePasswordRequest,
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """O'z parolini almashtirish — eskisini bilish shart."""
    return await PanelAuthService(session).change_own_password(
        actor, data.current_password, data.new_password
    )


# ------------------------------------------- panel foydalanuvchilari --


class PanelUserCreateRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=200)
    label: str = Field(default="", max_length=120)


class PasswordRequest(BaseModel):
    password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=200)


class ActiveRequest(BaseModel):
    is_active: bool


@router.get("/users")
async def list_panel_users(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await PanelAuthService(session).list_users()


@router.post("/users")
async def create_panel_user(
    data: PanelUserCreateRequest,
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """Panelga yangi odam qo'shish — faqat tizim egasi."""
    return await PanelAuthService(session).create_user(
        actor, data.email, data.password, data.label
    )


@router.patch("/users/{user_id}/active")
async def set_panel_user_active(
    data: ActiveRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    return await PanelAuthService(session).set_active(actor, user_id, data.is_active)


@router.post("/users/{user_id}/password")
async def reset_panel_user_password(
    data: PasswordRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    return await PanelAuthService(session).reset_password(
        actor, user_id, data.password
    )


@router.delete("/users/{user_id}")
async def delete_panel_user(
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    await PanelAuthService(session).delete_user(actor, user_id)
    return {"message": "O'chirildi"}


# ------------------------------------------- mehmonxonalar va filiallar --


class HotelRequest(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    code: str | None = Field(default=None, max_length=10)
    description: str | None = None
    stars: int | None = Field(default=None, ge=1, le=7)
    phone: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=255)
    address_line1: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    status: str | None = Field(default=None, max_length=20)


class BranchRequest(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    code: str | None = Field(default=None, max_length=20)
    phone: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=255)
    address_line1: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    is_main_branch: bool | None = None


class UserStatusRequest(BaseModel):
    status: str = Field(max_length=20)


@router.get("/overview")
async def overview(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Tizim bo'yicha yig'ma raqamlar."""
    return await EstateService(session).overview()


@router.get("/hotels")
async def list_hotels(
    search: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).list_hotels(search)


@router.post("/hotels")
async def create_hotel(
    data: HotelRequest,
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).create_hotel(data.model_dump(exclude_none=True))


@router.get("/hotels/{hotel_id}")
async def get_hotel(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).get_hotel(hotel_id)


@router.put("/hotels/{hotel_id}")
async def update_hotel(
    data: HotelRequest,
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).update_hotel(
        hotel_id, data.model_dump(exclude_unset=True)
    )


@router.delete("/hotels/{hotel_id}")
async def deactivate_hotel(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Mehmonxonani to'xtatadi (yozuv o'chirilmaydi — tarix saqlanadi)."""
    return await EstateService(session).delete_hotel(hotel_id)


class HotelPurgeRequest(BaseModel):
    confirm_code: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=200)


def check_purge_gates(actor: PanelUser, hotel_code: str, data: HotelPurgeRequest) -> None:
    """Butunlay o'chirishdan oldingi to'siqlar: tizim egasi, parol, kod.

    Mehmonxona to'xtatilganini va boshqa mehmonxona yozuvlari bog'lanmaganini
    xizmatning o'zi tekshiradi.
    """
    if not actor.is_root:
        raise ForbiddenException(
            "Mehmonxonani butunlay o'chirishni faqat tizim egasi bajaradi", "ROOT_ONLY"
        )
    # 401 emas — u panel sessiyasini yopardi; bu yerda faqat parol noto'g'ri
    if not security.verify_password(data.password, actor.password_hash or ""):
        raise ForbiddenException("Parol noto'g'ri", "WRONG_PASSWORD")
    typed = data.confirm_code.strip()
    if not typed or typed != (hotel_code or ""):
        raise ValidationException(
            "Tasdiqlash uchun mehmonxona kodini aniq yozing", "CONFIRM_CODE_MISMATCH"
        )


@router.get("/hotels/{hotel_id}/purge-preview")
async def hotel_purge_preview(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Butunlay o'chirilsa nima o'chishini ko'rsatadi — hech narsa o'zgarmaydi."""
    return await HotelPurgeService(session).preview(hotel_id)


@router.post("/hotels/{hotel_id}/purge")
async def purge_hotel(
    data: HotelPurgeRequest,
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """Mehmonxonani va unga tegishli HAMMA ma'lumotni butunlay o'chiradi.

    Boshqa mehmonxonalar ma'lumotiga tegilmaydi; qaytarib bo'lmaydi.
    """
    hotel = await EstateService(session).get_hotel(hotel_id)
    check_purge_gates(actor, hotel.get("code") or "", data)
    who = f"{actor.label or security.ROOT_LABEL} ({actor.id})"
    return await HotelPurgeService(session).purge(hotel_id, actor=who)


class EnterRequest(BaseModel):
    branch_id: UUID | None = None


@router.post("/hotels/{hotel_id}/enter")
async def enter_hotel(
    data: EnterRequest,
    request: Request,
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """Asosiy tizimni shu mehmonxona/filialda sozlovchi huquqida ochish uchun
    token juftligi (enter_service). Filial berilmasa — asosiysi."""
    return await EnterService(session).enter(
        actor,
        hotel_id,
        data.branch_id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


@router.get("/hotels/{hotel_id}/branches")
async def list_branches(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).list_branches(hotel_id)


@router.post("/hotels/{hotel_id}/branches")
async def create_branch(
    data: BranchRequest,
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).create_branch(
        hotel_id, data.model_dump(exclude_none=True)
    )


@router.put("/branches/{branch_id}")
async def update_branch(
    data: BranchRequest,
    branch_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).update_branch(
        branch_id, data.model_dump(exclude_unset=True)
    )


@router.delete("/branches/{branch_id}")
async def delete_branch(
    branch_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    await EstateService(session).delete_branch(branch_id)
    return {"message": "O'chirildi"}


@router.get("/hotels/{hotel_id}/users")
async def list_hotel_users(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).list_users(hotel_id)


@router.patch("/staff/{user_id}/status")
async def set_staff_status(
    data: UserStatusRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).set_user_status(user_id, data.status)


class StaffBranchRequest(BaseModel):
    branch_id: UUID


@router.patch("/staff/{user_id}/branch")
async def move_staff_branch(
    data: StaffBranchRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Xodimni o'z mehmonxonasining boshqa filialiga o'tkazish."""
    return await EstateService(session).move_staff_to_branch(user_id, data.branch_id)


class AdminBranchesRequest(BaseModel):
    # True — barcha filial (cheklovsiz); False — faqat `branch_ids`
    all_branches: bool = False
    branch_ids: list[UUID] = Field(default_factory=list)


@router.put("/staff/{user_id}/branches")
async def set_admin_branches(
    data: AdminBranchesRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Administratorni bir nechta filialga mas'ul qilish (yoki barchasiga)."""
    return await EstateService(session).set_admin_branches(
        user_id, None if data.all_branches else data.branch_ids
    )


@router.post("/staff/{user_id}/password")
async def reset_staff_password(
    data: PasswordRequest,
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Mehmonxona xodimining parolini tiklash."""
    return await EstateService(session).reset_user_password(user_id, data.password)


# --------------------------------------------------------- sozlovchilar --


class ConfiguratorCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=6, max_length=200)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(default="", max_length=100)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=50)


@router.get("/configurators")
async def list_configurators(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Sozlovchilar — istalgan mehmonxonaga o'tib sozlay oladigan hisoblar.
    Holati va paroli: `/staff/{id}/status`, `/staff/{id}/password`."""
    return await EstateService(session).list_configurators()


@router.post("/configurators")
async def create_configurator(
    data: ConfiguratorCreateRequest,
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).create_configurator(
        data.model_dump(exclude_none=True)
    )


@router.delete("/configurators/{user_id}")
async def delete_configurator(
    user_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await EstateService(session).delete_configurator(user_id)


# ------------------------------------------- nazorat: bron, pul, tarix --


class StaffCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=6, max_length=200)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(default="", max_length=100)
    user_type: str = Field(default="EMPLOYEE", max_length=20)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=50)
    branch_id: UUID | None = None
    # Faqat administrator uchun: bo'sh — barcha filial, aks holda faqat shular
    branch_ids: list[UUID] = Field(default_factory=list)


@router.post("/hotels/{hotel_id}/users")
async def create_hotel_staff(
    data: StaffCreateRequest,
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Mehmonxonaga xodim qo'shish — yangi obyektning birinchi admini uchun."""
    return await EstateService(session).create_staff(
        hotel_id, data.model_dump(exclude_none=True)
    )


@router.get("/hotels/{hotel_id}/rooms")
async def list_hotel_rooms(
    hotel_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    return await InsightService(session).rooms(hotel_id)


@router.get("/reservations")
async def list_reservations(
    hotel_id: UUID | None = Query(default=None),
    status: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Barcha mehmonxonalardagi bronlar."""
    return await InsightService(session).reservations(
        hotel_id=hotel_id,
        status=status,
        date_from=date_from,
        date_to=date_to,
        search=search,
        skip=skip,
        limit=limit,
    )


@router.get("/finance")
async def finance(
    date_from: date = Query(...),
    date_to: date = Query(...),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Mehmonxonalar kesimida tushum va xarajat."""
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    return await InsightService(session).finance(date_from, date_to, hotel_id)


@router.get("/audit")
async def audit(
    hotel_id: UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Kim nima o'zgartirgani — oxirgi yozuvlar."""
    return await InsightService(session).audit(
        hotel_id=hotel_id, action=action, limit=limit
    )


@router.get("/guests")
async def guests(
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Mehmonlar bazasi — barcha mehmonxonalar uchun umumiy."""
    return await InsightService(session).guests(search=search, limit=limit)


# ------------------------------------------------------ tizim holati --


@router.get("/system")
async def system_status(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Baza, MinIO, push, rejalashtiruvchi, versiya — bir qarashda."""
    return await SystemService(session).snapshot()


# ------------------------------------------------------------- e'lon --


class BroadcastRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    body: str | None = Field(default=None, max_length=2000)
    audience: str = Field(default="admins", max_length=20)
    hotel_id: UUID | None = None
    branch_id: UUID | None = None
    send_push: bool = True


@router.post("/broadcast")
async def broadcast(
    data: BroadcastRequest,
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """E'lon: barcha mehmonxonalarga yoki tanlangan mehmonxona/filialga."""
    return await BroadcastService(session).send(
        title=data.title,
        body=data.body,
        audience=data.audience,
        hotel_id=data.hotel_id,
        branch_id=data.branch_id,
        send_push=data.send_push,
        actor=f"{actor.label or security.ROOT_LABEL} ({actor.id})",
    )


# -------------------------------------------------- dasturlar do'koni --


@router.get("/apps")
async def list_app_releases(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Do'kondagi barcha fayllar — yuklab olishlar soni bilan."""
    return await AppStoreService(session).list()


@router.post("/apps")
async def upload_app_release(
    platform: str = Form(),
    name: str = Form(),
    version: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    file: UploadFile = File(),
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """Yangi dastur faylini do'konga qo'shadi.

    Fayl MinIO'ga yoziladi; mehmonxona administratorlari uni o'z
    tizimidagi "Ilovalar" sahifasidan yuklab oladi.
    """
    content = await file.read()
    return await AppStoreService(session).create(
        platform=platform,
        name=name,
        version=version,
        notes=notes,
        filename=file.filename or "app.bin",
        content=content,
        content_type=file.content_type,
        uploaded_by=actor.id,
    )


# --- Bo'laklab yuklash (app_upload_service): proksi vaqt chegarasidan
# qat'i nazar, istalgan hajmdagi fayl — har bo'lak alohida qisqa so'rov ---


class AppUploadStartRequest(BaseModel):
    platform: str = Field(max_length=20)
    name: str = Field(min_length=1, max_length=120)
    version: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    content_type: str | None = Field(default=None, max_length=120)


@router.post("/apps/uploads")
async def start_app_upload(
    data: AppUploadStartRequest,
    actor: PanelUser = Depends(current_panel_user),
):
    """Yuklash sessiyasi: bo'lak hajmi va soni qaytadi."""
    return AppUploadService().start(
        platform=data.platform,
        name=data.name,
        version=data.version,
        notes=data.notes,
        filename=data.filename,
        size=data.size,
        content_type=data.content_type,
        uploaded_by=actor.id,
    )


@router.put("/apps/uploads/{upload_id}/chunks/{index}")
async def put_app_upload_chunk(
    request: Request,
    upload_id: str = Path(max_length=32),
    index: int = Path(ge=0),
    _: PanelUser = Depends(current_panel_user),
):
    """Bitta bo'lak — xom baytlar (application/octet-stream)."""
    # Tanani o'qimasdan oldin rad etish — katta bo'lak xotirani egallamasin
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > app_upload_service.MAX_CHUNK_BYTES:
        raise ValidationException("Bo'lak juda katta", "CHUNK_TOO_LARGE")
    return AppUploadService().write_chunk(upload_id, index, await request.body())


@router.get("/apps/uploads/{upload_id}")
async def app_upload_status(
    upload_id: str = Path(max_length=32),
    _: PanelUser = Depends(current_panel_user),
):
    """Qaysi bo'laklar yetib kelgani — uzilgan yuklashni davom ettirish uchun."""
    return AppUploadService().status(upload_id)


@router.post("/apps/uploads/{upload_id}/complete")
async def complete_app_upload(
    upload_id: str = Path(max_length=32),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Bo'laklar yig'ilib MinIO'ga yoziladi, do'kon yozuvi yaratiladi."""
    return await AppUploadService().complete(session, upload_id)


@router.delete("/apps/uploads/{upload_id}")
async def abort_app_upload(
    upload_id: str = Path(max_length=32),
    _: PanelUser = Depends(current_panel_user),
):
    AppUploadService().abort(upload_id)
    return {"aborted": True}


@router.delete("/apps/{app_id}")
async def delete_app_release(
    app_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Fayl MinIO'dan ham, ro'yxatdan ham olib tashlanadi."""
    await AppStoreService(session).delete(app_id)
    return {"deleted": True}


@router.get("/apps/{app_id}/download")
async def download_app_release(
    app_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Tekshirish uchun paneldan ham yuklab olish mumkin.

    Panelning yuklashi hisobga QO'SHILMAYDI — hisob mehmonxonalarga
    qancha tarqalganini ko'rsatishi kerak.
    """
    meta, chunks = await AppStoreService(session).stream(app_id)
    return StreamingResponse(
        chunks, media_type=meta["mime_type"], headers=download_headers(meta)
    )


# ------------------------------------------------- push (Firebase) --


class PushCredentialsRequest(BaseModel):
    """Service-account kaliti — xom JSON yoki base64."""

    credentials: str = Field(min_length=20, max_length=20000)


class PushTestRequest(BaseModel):
    fcm_token: str = Field(min_length=10, max_length=4096)


@router.get("/push")
async def push_status(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Push holati: kalit manbai, sozlanganmi, oxirgi xato."""
    return await PushConfigService(session).status()


@router.post("/push/credentials")
async def save_push_credentials(
    data: PushCredentialsRequest,
    session: AsyncSession = Depends(get_db),
    actor: PanelUser = Depends(current_panel_user),
):
    """Firebase kalitini saqlaydi va push'ni RESTARTSIZ qayta ishga tushiradi.

    Kalit bazada shifrlangan holda yotadi va server qayta ko'tarilganda
    ham qo'llanadi. Env/fayl kalitidan ustun turadi.
    """
    return await PushConfigService(session).save(data.credentials, actor.id)


@router.delete("/push/credentials")
async def delete_push_credentials(
    session: AsyncSession = Depends(get_db),
    _: PanelUser = Depends(current_panel_user),
):
    """Panel kalitini o'chiradi — tizim env/fayl kalitiga qaytadi."""
    return await PushConfigService(session).delete()


@router.post("/push/test")
async def send_test_push(
    data: PushTestRequest,
    _: PanelUser = Depends(current_panel_user),
):
    """Berilgan FCM tokenga sinov push yuboradi — kalit ishlayotganini
    darhol tekshirish uchun."""
    sent = await push_firebase.send_push(
        data.fcm_token,
        "GoHotel — sinov",
        "Push sozlamasi ishlayapti",
        data={"kind": "panel_test"},
    )
    return {"sent": sent}



# --- So'rovlar jurnali (oxirgi 500 ta xotirada + xatolar bazada 3 kun) ---


@router.get("/api-logs")
async def list_api_logs(
    limit: int = Query(
        default=api_log.MAX_ENTRIES, ge=1,
        le=api_log.MAX_ENTRIES + api_log.STORED_MAX_ROWS,
    ),
    method: str | None = Query(default=None, description="GET yoki bir nechtasi: GET,POST"),
    status: str | None = Query(
        default=None,
        description=(
            "Holat ifodasi, vergul bilan: aniq kod (404), sinf (4xx), oraliq "
            "(500-504); oldida ! — chiqarib tashlash. Masalan: 400,401,422 yoki !200,!304"
        ),
    ),
    q: str | None = Query(default=None, description="URL bo'yicha qidiruv"),
    hotel_id: str | None = Query(default=None, description="Mehmonxona (kompaniya) ID"),
    since_minutes: int | None = Query(
        default=None, ge=1, le=60 * 24 * 31, description="Faqat oxirgi N daqiqa"
    ),
    sort: str = Query(default="ts", description="ts | duration_ms | status | method | path"),
    order: str = Query(default="desc", description="asc | desc"),
    _: PanelUser = Depends(current_panel_user),
):
    """Backendga kelgan so'rovlar — url, tana, javob, holat, davomiylik,
    mehmonxona/foydalanuvchi konteksti bilan.

    Jonli jurnal xotirada: server qayta ko'tarilsa bo'shaydi, 500 tadan
    eskisi chiqib ketadi. Xatolar (4xx/5xx) esa bazada
    `API_ERROR_LOG_RETENTION_DAYS` kun saqlanadi va shu yerda jonli
    yozuvlar bilan birga (`stored: true`) qaytadi — baza yotgan bo'lsa
    faqat jonli jurnal. Sir maydonlar niqoblangan.

    `status_counts` — holatdan boshqa filtrlarga mos yozuvlar soni kod
    bo'yicha (panelda kodlarni sonlari bilan tanlash uchun).
    """
    base = {"method": method, "q": q, "hotel_id": hotel_id, "since_minutes": since_minutes}
    stored = await api_log.load_stored_errors(status=status, **base)
    stored_counts = await api_log.load_stored_status_counts(
        exclude_ids=api_log.live_error_ids(), **base
    )
    return api_log.snapshot(
        limit=limit, status=status, sort=sort, order=order,
        extra=stored, extra_counts=stored_counts, **base,
    )


@router.delete("/api-logs")
async def clear_api_logs(_: PanelUser = Depends(current_panel_user)):
    """Jonli jurnalni tozalash — faqat xotiradagi yozuvlar o'chadi; bazada
    saqlangan xatolar muddati bilan o'zi o'chadi."""
    api_log.clear()
    return {"ok": True}
