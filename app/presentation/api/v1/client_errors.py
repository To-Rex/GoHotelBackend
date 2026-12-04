"""Mijoz xabari: serverdan javob olinmagan so'rovlar.

Brauzer so'rovga javob olmasa (internet uzildi, ulanish kesildi), server
bundan bexabar qoladi. Veb-ilova bunday so'rovlarni eslab qoladi va aloqa
tiklangach shu yerga yuboradi — ular panel so'rovlar jurnalida
«Yetib kelmagan» holati bilan ko'rinadi (app/superadmin/api_log.py).
"""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.presentation.middleware.auth import get_current_user
from app.superadmin import api_log

router = APIRouter()


class ClientFailure(BaseModel):
    #: Mijoz bergan kalit — xabar qayta yuborilsa yozuv takrorlanmasin
    id: str = Field(min_length=1, max_length=64)
    method: str = "GET"
    path: str = ""
    #: Xato yuz berganidan beri o'tgan vaqt (mijoz o'lchagan)
    age_ms: float = Field(default=0, ge=0)
    #: Mijoz javobni qancha kutgan
    duration_ms: float = Field(default=0, ge=0)
    code: str | None = None
    message: str | None = None
    content_type: str | None = None
    size: int | None = Field(default=None, ge=0)
    page: str | None = None
    online: bool | None = None
    network: str | None = None
    count: int = Field(default=1, ge=1)


class ClientFailureReport(BaseModel):
    items: list[ClientFailure] = Field(default_factory=list)


@router.post("")
async def report_client_failures(
    payload: ClientFailureReport,
    request: Request,
    _: dict = Depends(get_current_user),
):
    """Matnlar serverda qirqiladi, ortiqcha yozuvlar tashlab yuboriladi —
    mijoz xabari hech qachon rad etilib, navbatida qolib ketmasin."""
    saved = api_log.record_client_failures(
        [item.model_dump() for item in payload.items], request
    )
    return {"saved": saved}
