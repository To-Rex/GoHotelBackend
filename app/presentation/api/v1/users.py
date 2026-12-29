from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.infrastructure.database.models.user import User
from app.application.services.auth_service import AuthService
from app.application.services.user_service import UserService
from app.application.services.work_hours_access import (
    ADMIN_TYPES,
    outside_flag_change_error,
)
from app.application.dto.user import (
    EmployeeCreateRequest,
    EmployeeListItem,
    EmployeeUpdateRequest,
    UserResponse,
)
from app.infrastructure.database.repositories.user_repo import SessionRepository
from app.application.dto.common import MessageResponse
from app.presentation.middleware.auth import get_current_user, require_permission
from app.presentation.api.v1._deps import require_active_hotel

router = APIRouter(dependencies=[Depends(require_active_hotel)])


def _get_hotel_id(current_user: dict) -> UUID | None:
    if current_user["user_type"] == "SUPER_ADMIN":
        return current_user.get("hotel_id")
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        raise ForbiddenException("Hotel context required")
    return hotel_id


def _assert_own_branch(current_user: dict, branch_id) -> None:
    """Filial ichidagi xodim (menejer) faqat O'Z filialiga xodim qo'sha
    yoki o'tkaza oladi. Administrator — o'z mehmonxonasining istalgan
    filialiga (filial mehmonxonaniki ekani servisda tekshiriladi);
    filiallari cheklangani — faqat o'ziga biriktirilganlarga."""
    allowed = current_user.get("allowed_branch_ids")
    if branch_id is not None and allowed is not None and branch_id not in allowed:
        raise ForbiddenException("Bu filial sizga biriktirilmagan", "BRANCH_SCOPE")
    if (
        branch_id is None
        or current_user.get("user_type") != "EMPLOYEE"
        or current_user.get("branch_id") is None
    ):
        return
    if str(branch_id) != str(current_user.get("branch_id")):
        raise ForbiddenException(
            "Faqat o'z filialingizga xodim qo'sha olasiz", "BRANCH_SCOPE"
        )


@router.get("/", response_model=list[EmployeeListItem])
async def list_employees(
    status: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = UserService(session)
    employees = await service.get_employees(h_id, skip=skip, limit=limit, status=status)
    # Kim tizimga kirgani faqat xodimni hisobdan chiqara oladiganlarga
    # (`logout_employee` dagi ruxsat) ko'rinadi — tugma shunga qarab yonadi
    counts = None
    if current_user["user_type"] in ADMIN_TYPES or "employee.update" in current_user.get(
        "permissions", []
    ):
        counts = await SessionRepository(session).open_counts([e.id for e in employees])
    return [
        EmployeeListItem.model_validate(e).model_copy(
            update={"active_sessions": None if counts is None else counts.get(e.id, 0)}
        )
        for e in employees
    ]


@router.post("/", response_model=UserResponse)
async def create_employee(
    data: EmployeeCreateRequest,
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("employee.create")),
):
    h_id = _get_hotel_id(current_user)
    if h_id and data.hotel_id != h_id:
        raise ForbiddenException("Cannot create employee for another hotel")
    if not h_id:
        h_id = data.hotel_id
    # «Ish vaqtidan tashqari ham ishlay oladi» — faqat administrator qo'yadi
    flag_error = outside_flag_change_error(
        current_user["user_type"], data.allow_outside_work_hours, current=False
    )
    if flag_error is not None:
        raise flag_error
    _assert_own_branch(current_user, data.branch_id)
    service = UserService(session)
    payload = data.model_dump()
    payload["hotel_id"] = h_id
    return await service.create_employee(payload)


@router.get("/{employee_id}", response_model=UserResponse)
async def get_employee(
    employee_id: UUID = Path(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = UserService(session)
    return await service.get_employee(employee_id, h_id)


@router.put("/{employee_id}", response_model=UserResponse)
async def update_employee(
    employee_id: UUID = Path(),
    data: EmployeeUpdateRequest = ...,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("employee.update")),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            user = await session.get(User, employee_id)
            if not user:
                raise NotFoundException("Employee not found", "EMPLOYEE_NOT_FOUND")
            h_id = user.hotel_id
        else:
            h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    _assert_own_branch(current_user, data.branch_id)
    # Login/parol almashtirish — faqat administrator huquqi
    if (data.username or data.password) and current_user["user_type"] not in (
        "ADMIN",
        "SUPER_ADMIN",
    ):
        raise ForbiddenException(
            "Faqat administrator login va parolni o'zgartira oladi", "FORBIDDEN"
        )
    service = UserService(session)
    # «Ish vaqtidan tashqari ham ishlay oladi» — faqat administrator
    # o'zgartiradi. Menejer belgini o'zgartirmasdan qaytarib yuborsa (tahrir
    # oynasi butun formani yuboradi) — xato emas.
    if data.allow_outside_work_hours is not None and current_user[
        "user_type"
    ] not in ADMIN_TYPES:
        existing = await service.get_employee(employee_id, h_id)
        flag_error = outside_flag_change_error(
            current_user["user_type"],
            data.allow_outside_work_hours,
            current=bool(existing.allow_outside_work_hours),
        )
        if flag_error is not None:
            raise flag_error
    return await service.update_employee(employee_id, h_id, data.model_dump(exclude_none=True))


@router.delete("/{employee_id}", response_model=MessageResponse)
async def delete_employee(
    employee_id: UUID = Path(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("employee.delete")),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            user = await session.get(User, employee_id)
            if not user:
                raise NotFoundException("Employee not found", "EMPLOYEE_NOT_FOUND")
            h_id = user.hotel_id
        else:
            h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    service = UserService(session)
    await service.delete_employee(employee_id, h_id)
    return {"message": "Employee deleted"}


@router.post("/{employee_id}/logout")
async def logout_employee(
    employee_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("employee.update")),
):
    """Xodimni hisobdan chiqarish: barcha qurilmalaridagi (sayt, mobil ilova)
    sessiyalari yopiladi va keyingi so'rovidayoq kirish sahifasiga chiqadi.

    Xodimni tahrirlay oladigan har kim (administrator, menejer) — o'z
    mehmonxonasi va filiali ichida. Xodim paroli bilan qayta kira oladi.
    """
    if employee_id == current_user["id"]:
        raise ValidationException(
            "O'zingizni chiqarish uchun «Chiqish» tugmasidan foydalaning", "SELF_LOGOUT"
        )
    h_id = current_user.get("hotel_id")
    if not h_id and current_user["user_type"] == "SUPER_ADMIN":
        target = await session.get(User, employee_id)
        h_id = target.hotel_id if target else None
    if not h_id:
        raise ForbiddenException("Hotel context required")
    employee = await UserService(session).get_employee(employee_id, h_id)
    closed = await AuthService(session).force_logout(employee, current_user["id"])
    return {"sessions": closed}
