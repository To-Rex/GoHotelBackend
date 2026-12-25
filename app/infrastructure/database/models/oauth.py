from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.models.base import Base
from app.shared.mixins import UUIDPrimaryKeyMixin


class OAuthClient(UUIDPrimaryKeyMixin, Base):
    """Tashqi AI ilova (Claude, ChatGPT...) — o'zini o'zi ro'yxatdan o'tkazadi
    (RFC 7591). Maxfiy kaliti yo'q: har ulanish PKCE bilan himoyalanadi.

    Nomi ilovaning o'zi aytgan matn — ishonchli emas; rozilik sahifasida
    qaytish manzilining domeni ham ko'rsatiladi."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client_name: Mapped[str] = mapped_column(String(120), nullable=False)
    redirect_uris: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OAuthGrant(UUIDPrimaryKeyMixin, Base):
    """Xodimning bitta AI ilovaga bergan ruxsati ("ulanish").

    Rozilikda bir martalik kod bilan yaratiladi; kod almashtirilgach
    yangilash tokeni saqlanadi (faqat xeshi). Qator o'chirilsa ulanish
    darhol uziladi. Hisob: app/application/services/mcp_oauth.py
    """

    __tablename__ = "oauth_grants"
    __table_args__ = (Index("ix_oauth_grants_hotel_user", "hotel_id", "user_id"),)

    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hotels.id", ondelete="CASCADE"), nullable=False
    )
    #: Rozilik berilgan paytdagi filial — administrator shu filialda ishlaydi
    #: (xodim uchun har doim o'z yozuvidagi filial)
    branch_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("branches.id", ondelete="CASCADE"), nullable=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("oauth_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(200), nullable=False)

    # Bir martalik avtorizatsiya kodi (almashtirilgach tozalanadi)
    code_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True)
    code_challenge: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    redirect_uri: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    code_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Yangilash tokeni: har ishlatilganda almashadi; oldingisi qisqa muddat
    # yaroqli qoladi (javob yo'lda yo'qolsa ulanish uzilib qolmasin)
    refresh_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True)
    prev_refresh_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    rotated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
