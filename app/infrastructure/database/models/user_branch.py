from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.models.base import Base


class UserBranch(Base):
    """Administrator mas'ul bo'lgan filial.

    Faqat `users.branch_restricted = true` bo'lgan administratorda amal
    qiladi (app/application/services/hotel_admins.py). Filial yoki hisob
    o'chirilsa qator ham o'chadi — cheklangan administrator filialsiz qolsa
    tizimga kira olmaydi, "hamma filial"ga o'tib qolmaydi.
    """

    __tablename__ = "user_branches"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    branch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("branches.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
