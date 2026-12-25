"""Mehmonxona administratorlari — sozlovchi va tizim ma'muri uchun.

Tanlangan mehmonxonaga administrator qo'shish va uni bir nechta filialga
mas'ul qilish. Administratorning o'zi bu yerga kira olmaydi: na o'z
hisobini, na boshqa administratornikini, na filial ro'yxatini o'zgartiradi
(app/application/services/hotel_admins.py).
"""
from uuid import UUID

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.audit_service import AuditService
from app.application.services.configurator_access import assert_can_manage_settings
from app.application.services.hotel_admins import HotelAdminService
from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.presentation.middleware.auth import get_current_user

router = APIRouter()


class AdminCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=100)
    password: str = Field(min_length=6, max_length=200)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(default="", max_length=100)
    phone: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=255)
    # True — barcha filial (keyin ochilganlari ham); False — faqat `branch_ids`
    all_branches: bool = True
    branch_ids: list[UUID] = Field(default_factory=list)


class AdminUpdateRequest(BaseModel):
    username: str | None = Field(default=None, min_length=3, max_length=100)
    password: str | None = Field(default=None, min_length=6, max_length=200)
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=50)
    email: str | None = Field(default=None, max_length=255)
    status: str | None = Field(default=None, max_length=20)
    all_branches: bool | None = None
    branch_ids: list[UUID] | None = None


def _hotel_id(current_user: dict) -> UUID:
    """Faqat sozlovchi / tizim ma'muri va faqat TANLANGAN mehmonxonada."""
    assert_can_manage_settings(current_user)
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        raise ForbiddenException("Hotel context required")
    return hotel_id


def _audit_values(data: dict) -> dict:
    """Jurnalga parol yozilmaydi — faqat almashtirilgani."""
    values = {k: v for k, v in data.items() if k != "password"}
    if data.get("password"):
        values["password_changed"] = True
    if values.get("branch_ids") is not None:
        values["branch_ids"] = [str(b) for b in values["branch_ids"]]
    return values


@router.get("/")
async def list_admins(
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return await HotelAdminService(session).list(_hotel_id(current_user))


@router.post("/")
async def create_admin(
    data: AdminCreateRequest,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    hotel_id = _hotel_id(current_user)
    payload = data.model_dump()
    admin = await HotelAdminService(session).create(hotel_id, payload)
    await AuditService(session).log_action(
        hotel_id,
        current_user["id"],
        "ADMIN_CREATE",
        "user",
        UUID(admin["id"]),
        new_values=_audit_values(payload),
    )
    return admin


@router.put("/{admin_id}")
async def update_admin(
    data: AdminUpdateRequest,
    admin_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    hotel_id = _hotel_id(current_user)
    payload = data.model_dump(exclude_unset=True)
    admin = await HotelAdminService(session).update(hotel_id, admin_id, payload)
    await AuditService(session).log_action(
        hotel_id,
        current_user["id"],
        "ADMIN_UPDATE",
        "user",
        admin_id,
        new_values=_audit_values(payload),
    )
    return admin
