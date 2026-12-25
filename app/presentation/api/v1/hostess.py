"""Hostes endpointlari — web va mobil ilova uchun bitta.

Uch amal, har biri o'z ruxsati bilan (administrator — hammasi):

    POST /hostess/reservations/{id}/arrived    hostess.check_in
    POST /hostess/reservations/{id}/departed   hostess.check_out
    POST /hostess/rooms/{id}/cleaned           hostess.room_clean

`GET /hostess/board` — shu amallar uchun ro'yxatlar; ruxsati yo'q bo'lim
bo'sh qaytadi. Javoblarda summa yo'q. Qoidalar: hostess_service.py.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.hostess_service import (
    CHECK_IN_CODE,
    CHECK_OUT_CODE,
    ROOM_CLEAN_CODE,
    HostessService,
    allowed_codes,
)
from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.presentation.api.v1._deps import require_active_hotel
from app.presentation.middleware.auth import get_current_user, require_permission

router = APIRouter(dependencies=[Depends(require_active_hotel)])


def _hotel_id(current_user: dict) -> UUID:
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        raise ForbiddenException("Hotel context required")
    return hotel_id


@router.get("/board")
async def board(
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Kelishi kutilayotganlar, mehmonxonadagilar va tozalanayotgan xonalar."""
    allowed = allowed_codes(current_user)
    if not allowed:
        raise ForbiddenException("Bu bo'lim hostes uchun", "HOSTESS_ONLY")
    return await HostessService(session).board(_hotel_id(current_user), allowed)


@router.post("/reservations/{reservation_id}/arrived")
async def arrived(
    reservation_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(CHECK_IN_CODE)),
):
    """Mijoz kirdi: bron CHECKED_IN, xona band."""
    return await HostessService(session).arrived(
        reservation_id, _hotel_id(current_user), current_user["id"]
    )


@router.post("/reservations/{reservation_id}/departed")
async def departed(
    reservation_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(CHECK_OUT_CODE)),
):
    """Mijoz chiqdi: xona tozalashga o'tadi, farroshga vazifa boradi."""
    return await HostessService(session).departed(
        reservation_id, _hotel_id(current_user), current_user["id"]
    )


@router.post("/rooms/{room_id}/cleaned")
async def cleaned(
    room_id: UUID = Path(),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(ROOM_CLEAN_CODE)),
):
    """Xona tozalandi: tozalash vazifasi yakunlanadi, xona bo'shaydi."""
    return await HostessService(session).cleaned(
        room_id, _hotel_id(current_user), current_user["id"]
    )
