"""Boshqa kirimlar (Moliya → Kirim-chiqim).

Kirim — bron to'lovi va do'kon savdosidan tashqari kelgan pul. Qoidalar
xarajatnikining ko'zgudagi aksi (expense_service):

* kim kiritgani (`created_by`) va qachon (`created_at`) majburiy saqlanadi —
  naqd kirim shu xodimning o'sha paytdagi smena kassasiga QO'SHILADI
  (shift_service), xuddi naqd xarajat ayirilgani kabi;
* toifa NOM bilan saqlanadi, ro'yxat — kirim toifalari
  (`ExpenseCategoryService(session, kind="income")`).

`kind = OPENING` — "qoldiqni belgilash": pul harakati emas, pul aylanmasi
hisoboti uchun tayanch nuqta ("shu kun boshida shu to'lov turida shuncha
pul bor edi"). Smena kassasiga ta'sir qilmaydi (cash_flow_service).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.expense_category_service import ExpenseCategoryService
from app.core.exceptions import NotFoundException, ValidationException
from app.infrastructure.database.models.income import KIND_INCOME, KIND_OPENING, Income
from app.infrastructure.database.models.user import User
from app.shared.utils import hotel_today

#: Qoldiqni belgilash yozuvining nomi (mijoz ekranda tarjima qiladi)
OPENING_TITLE = "Boshlang'ich qoldiq"


def income_dict(row: Income, creator: User | None) -> dict:
    return {
        "id": str(row.id),
        "hotel_id": str(row.hotel_id),
        "branch_id": str(row.branch_id) if row.branch_id else None,
        "kind": row.kind or KIND_INCOME,
        "title": row.title,
        "category": row.category,
        "amount": float(row.amount),
        "payment_method": row.payment_method,
        "income_date": str(row.income_date),
        "notes": row.notes,
        "created_by": str(row.created_by),
        "created_by_name": (
            f"{creator.first_name} {creator.last_name}".strip() if creator else None
        ),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


class IncomeService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list(
        self,
        hotel_id: UUID | None,
        date_from: date | None = None,
        date_to: date | None = None,
        skip: int = 0,
        limit: int = 500,
    ) -> list[dict]:
        stmt = select(Income, User).join(User, User.id == Income.created_by)
        if hotel_id is not None:
            stmt = stmt.where(Income.hotel_id == hotel_id)
        if date_from:
            stmt = stmt.where(Income.income_date >= date_from)
        if date_to:
            stmt = stmt.where(Income.income_date <= date_to)
        stmt = (
            stmt.order_by(Income.income_date.desc(), Income.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        return [income_dict(row, user) for row, user in (await self.session.execute(stmt)).all()]

    async def create(self, hotel_id: UUID, data: dict, current_user: dict) -> dict:
        kind = data.get("kind") or KIND_INCOME
        amount = round(float(data["amount"]), 2)
        if kind == KIND_OPENING:
            # Qoldiq nol bo'lishi mumkin ("kassa bo'sh edi"), manfiy — yo'q
            if amount < 0:
                raise ValidationException("Qoldiq manfiy bo'lmasligi kerak", "AMOUNT_INVALID")
            title = OPENING_TITLE
            category = None
        else:
            if amount <= 0:
                raise ValidationException("Summa 0 dan katta bo'lishi kerak", "AMOUNT_INVALID")
            title = str(data.get("title") or "").strip()
            if not title:
                raise ValidationException("Kirim nomi bo'sh bo'lmasligi kerak", "TITLE_REQUIRED")
            category = await ExpenseCategoryService(self.session, "income").resolve_name(
                hotel_id, data.get("category")
            )

        row = Income(
            hotel_id=hotel_id,
            branch_id=data.get("branch_id") or current_user.get("branch_id"),
            kind=kind,
            title=title,
            category=category,
            amount=amount,
            payment_method=data.get("payment_method") or "CASH",
            # Sana berilmasa MAHALLIY bugun (server UTC da)
            income_date=data.get("income_date") or hotel_today(),
            notes=(str(data.get("notes") or "").strip() or None),
            created_by=current_user["id"],
        )
        self.session.add(row)
        await self.session.flush()
        creator = await self.session.get(User, current_user["id"])
        return income_dict(row, creator)

    async def delete(self, hotel_id: UUID | None, income_id: UUID) -> None:
        row = await self.session.get(Income, income_id)
        if not row or (hotel_id is not None and row.hotel_id != hotel_id):
            raise NotFoundException("Kirim topilmadi", "INCOME_NOT_FOUND")
        await self.session.delete(row)
        await self.session.flush()


__all__ = ["IncomeService", "income_dict", "OPENING_TITLE"]
