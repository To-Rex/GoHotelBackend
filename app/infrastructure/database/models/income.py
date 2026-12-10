from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.models.base import Base
from app.shared.mixins import BranchScoped, FullMixin

#: Oddiy kirim — pul haqiqatda keldi (kassaga ham qo'shiladi)
KIND_INCOME = "INCOME"
#: Qoldiqni belgilash — pul harakati EMAS: "shu kun boshida shu to'lov turida
#: shuncha pul bor edi". Pul aylanmasi hisoboti qoldiqni shu yozuvdan
#: boshlab sanaydi; smena kassasiga ta'sir qilmaydi.
KIND_OPENING = "OPENING"
KINDS = (KIND_INCOME, KIND_OPENING)


class Income(BranchScoped, FullMixin, Base):
    """Boshqa kirim — bron to'lovi va do'kon savdosidan tashqari kelgan pul
    (ijara, qo'shimcha xizmat, kassaga pul kiritish...). Moliya →
    Kirim-chiqim sahifasidan kiritiladi.

    Xarajatning (`Expense`) ko'zgudagi aksi: kim kiritgani majburiy
    saqlanadi, naqd qismi kirituvchining smena kassasiga QO'SHILADI
    (xarajat ayirilgani kabi — shift_service).
    """

    __tablename__ = "incomes"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_incomes_amount"),
        # Pul aylanmasi hisoboti: hotel + kun
        Index("ix_incomes_hotel_income_date", "hotel_id", "income_date"),
        # Smena kassasi: xodim + vaqt oynasi
        Index("ix_incomes_created_by_created_at", "created_by", "created_at"),
    )

    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hotels.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    branch_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(
        String(10), nullable=False, default=KIND_INCOME, server_default=KIND_INCOME
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    amount: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False)
    payment_method: Mapped[str] = mapped_column(
        String(20), nullable=False, default="CASH", server_default="CASH"
    )
    income_date: Mapped[date] = mapped_column(Date, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )

    created_by_user: Mapped["User"] = relationship("User", foreign_keys=[created_by])
