from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class EmployeeCreateRequest(BaseModel):
    hotel_id: UUID
    branch_id: UUID
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=6)
    email: str | None = None
    phone: str | None = None
    hire_date: date | None = None
    # Ish jadvali: kunlik soat (default 8) va vaqt oralig'i "HH:MM"
    work_hours_per_day: int | None = Field(None, ge=1, le=24)
    work_start: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    work_end: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    # Ish vaqtidan tashqari ham ishlay oladi — faqat ADMIN/SUPER_ADMIN
    # qo'ya oladi (endpointda tekshiriladi)
    allow_outside_work_hours: bool | None = None


class EmployeeUpdateRequest(BaseModel):
    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    email: str | None = None
    phone: str | None = None
    branch_id: UUID | None = None
    status: str | None = None
    # Login/parolni faqat ADMIN/SUPER_ADMIN o'zgartira oladi (endpointda tekshiriladi)
    username: str | None = Field(None, min_length=3, max_length=100)
    password: str | None = Field(None, min_length=6)
    work_hours_per_day: int | None = Field(None, ge=1, le=24)
    work_start: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    work_end: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")
    # Ish vaqtidan tashqari ham ishlay oladi — o'zgartirishni faqat
    # ADMIN/SUPER_ADMIN qila oladi (endpointda tekshiriladi)
    allow_outside_work_hours: bool | None = None


class AdminCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=6)
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    email: str | None = None
    phone: str | None = None


class PermissionAssignRequest(BaseModel):
    permission_ids: list[UUID] = Field(..., min_length=1)


class PermissionGrantRequest(BaseModel):
    permission_id: UUID
    expires_at: datetime | None = None


class UserResponse(BaseModel):
    id: UUID
    user_type: str
    hotel_id: UUID | None
    branch_id: UUID | None
    username: str
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: str
    hire_date: date | None
    work_hours_per_day: int = 8
    work_start: str = "09:00"
    work_end: str = "18:00"
    allow_outside_work_hours: bool = False
    termination_date: date | None
    is_deleted: bool
    last_login_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("allow_outside_work_hours", mode="before")
    @classmethod
    def _none_is_false(cls, value):
        # Hali flush qilinmagan obyektda ustun None bo'lishi mumkin
        return bool(value) if value is not None else False


class EmployeeListItem(UserResponse):
    #: Ochiq kirishlar soni (sayt va mobil ilova). None — so'ragan odam xodimni
    #: hisobdan chiqara olmaydi, unga kim tizimga kirgani aytilmaydi.
    active_sessions: int | None = None


class UserPermissionsResponse(BaseModel):
    user_id: UUID
    permissions: list[dict]
