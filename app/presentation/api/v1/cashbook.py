"""Kirim-chiqim va kassa pul aylanmasi (Moliya → Kirim-chiqim sahifasi).

* `/cashbook/incomes` — boshqa kirimlar: bron to'lovi va do'kon savdosidan
  tashqari kelgan pul. Naqd kirim kirituvchining smena kassasiga
  qo'shiladi (income_service, shift_service). Chiqimlar — mavjud
  xarajatlarning o'zi (`/expenses`), bu yerda takrorlanmaydi.
* `/cashbook/flow` — pul aylanmasi hisoboti: dastlabki qoldiq, kirim,
  chiqim, oxirgi qoldiq (cash_flow_service).

Ruxsat: sahifa Moliya bo'limida, shuning uchun `finance.view`
(ADMIN/SUPER_ADMIN avtomatik). O'chirish — xarajatdagi kabi
`expense.delete`. Kirim toifalari: `/expenses/categories?kind=income`.
"""
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.cash_flow_service import MAX_DAYS, CashFlowService
from app.application.services.income_service import IncomeService
from app.core.database import get_db
from app.core.exceptions import ForbiddenException, ValidationException
from app.presentation.api.v1._deps import require_active_hotel, require_open_shift
from app.presentation.middleware.auth import require_permission

router = APIRouter(dependencies=[Depends(require_active_hotel)])

#: Sahifani ko'rish va kirim kiritish
VIEW_PERMISSION = "finance.view"
#: Kirimni o'chirish — xarajatni o'chirish bilan bir xil huquq
DELETE_PERMISSION = "expense.delete"


def _hotel_id(current_user: dict, hotel_id: UUID | None, required: bool = False) -> UUID | None:
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = current_user.get("hotel_id")
        if not h_id:
            raise ForbiddenException("Hotel context required")
    if required and not h_id:
        raise ForbiddenException("Hotel context required")
    return h_id


class IncomeCreateRequest(BaseModel):
    #: INCOME — kirim; OPENING — qoldiqni belgilash (nom va toifa kerak emas)
    kind: Literal["INCOME", "OPENING"] = "INCOME"
    title: str | None = Field(default=None, max_length=255)
    amount: float = Field(..., ge=0)
    category: str | None = Field(default=None, max_length=50)
    payment_method: Literal["CASH", "CARD", "ONLINE", "BANK_TRANSFER"] = "CASH"
    income_date: date | None = None
    notes: str | None = Field(default=None, max_length=2000)
    branch_id: UUID | None = None


@router.get("/incomes")
async def list_incomes(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=1000),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(VIEW_PERMISSION)),
):
    """Kirimlar (va qoldiq belgilari) — sana bo'yicha, yangisi birinchi."""
    return await IncomeService(session).list(
        _hotel_id(current_user, hotel_id), date_from, date_to, skip, limit
    )


@router.post("/incomes")
async def create_income(
    data: IncomeCreateRequest,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(VIEW_PERMISSION)),
    _shift: None = Depends(require_open_shift),
):
    """Kirim yozadi. Naqd kirim shu xodimning ochiq smena kassasiga qo'shiladi."""
    h_id = _hotel_id(current_user, hotel_id, required=True)
    return await IncomeService(session).create(h_id, data.model_dump(), current_user)


@router.delete("/incomes/{income_id}")
async def delete_income(
    income_id: UUID = Path(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(DELETE_PERMISSION)),
):
    await IncomeService(session).delete(_hotel_id(current_user, hotel_id), income_id)
    return {"message": "Income deleted"}


@router.get("/flow")
async def cash_flow(
    date_from: date = Query(),
    date_to: date = Query(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission(VIEW_PERMISSION)),
):
    """Pul aylanmasi: to'lov turlari va kunlar bo'yicha dastlabki qoldiq,
    kirim, chiqim va oxirgi qoldiq; kirim manbalari va chiqim toifalari.
    Davr ko'pi bilan bir yil."""
    if date_from > date_to:
        raise ValidationException(
            "Boshlanish sanasi tugash sanasidan keyin bo'lmasin", "INVALID_RANGE"
        )
    if (date_to - date_from).days + 1 > MAX_DAYS:
        raise ValidationException("Davr bir yildan oshmasligi kerak", "RANGE_TOO_LONG")
    return await CashFlowService(session).build(
        _hotel_id(current_user, hotel_id), date_from, date_to
    )
