from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.models.base import Base
from app.shared.mixins import BranchScoped, UUIDPrimaryKeyMixin


class UserPresence(BranchScoped, UUIDPrimaryKeyMixin, Base):
    """Xodimning ONLINE oralig'i: birinchi va oxirgi faollik signali.

    Signallar orasi 5 daqiqadan oshmasa bitta oraliq uzayadi, oshsa yangi
    qator ochiladi (app/application/services/presence_service.py). Xodimlar
    hisoboti ishlagan vaqtni shu oraliqlar bo'yicha online/offline ga
    ajratadi. Hech narsa o'chirilmaydi — bu davomat tarixi.
    """

    __tablename__ = "user_presence"
    __table_args__ = (
        # Signal: xodimning oxirgi oralig'i; hisobot: davrga tushgan oraliqlar
        Index("ix_user_presence_user_seen", "user_id", "last_seen_at"),
    )

    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hotels.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Xodim shu paytda ishlagan filial (smena sessiyalari bilan bir xil chegara)
    branch_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("branches.id", ondelete="CASCADE"), nullable=True, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
