"""Xodim faolligi signali — online/offline hisobi uchun.

Veb-panel xodim dasturda harakat qilganda shu yerga murojaat qiladi
(daqiqada ko'pi bilan bir marta). Batafsil: presence_service.
"""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services import presence_service
from app.core.database import get_db
from app.presentation.middleware.auth import get_current_user

router = APIRouter()


@router.post("/ping", status_code=204)
async def presence_ping(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    if presence_service.due(current_user):
        await presence_service.touch(
            db, current_user["hotel_id"], current_user.get("branch_id"), current_user["id"]
        )
    return Response(status_code=204)
