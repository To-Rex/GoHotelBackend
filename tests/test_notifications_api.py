"""Bildirishnomalar ro'yxati va "o'qildi" belgisi (sayt qo'ng'irog'i shu bilan ishlaydi).

Ishga tushirish: pytest tests/test_notifications_api.py
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.infrastructure.database.models  # noqa: F401 — barcha jadvallar
from app.application.services.notification_service import NotificationService
from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.notification import Notification
from app.presentation.api.v1.notifications import _item


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):  # faqat testda: SQLite da JSONB yo'q
    return "JSON"


HOTEL, ME, OTHER, ROOM = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def note(user_id, **fields) -> Notification:
    return Notification(**{
        "id": uuid.uuid4(), "hotel_id": HOTEL, "user_id": user_id, "title": "7-xona tozalandi",
        "body": "Xona bo'sh", "is_read": False, **fields,
    })


def test_list_row_says_what_the_message_is_about_and_keeps_the_mobile_fields():
    row = _item(note(
        ME, entity_type="room_cleaned", entity_id=ROOM,
        created_at=datetime(2026, 12, 28, 9, 30, tzinfo=timezone.utc),
    ))
    assert (row["entity_type"], row["entity_id"]) == ("room_cleaned", str(ROOM))
    # Mobil ilova o'qiydigan maydonlar o'zgarmagan
    assert row["type"] == "system" and row["title"] == "7-xona tozalandi"
    assert row["message"] == "Xona bo'sh" and row["is_read"] is False
    assert row["timestamp"] == "2026-12-28T09:30:00+00:00" and row["task_id"] is None

    task = _item(note(ME, entity_type="task", entity_id=ROOM))
    assert task["type"] == "newTask" and task["task_id"] == str(ROOM) and task["has_actions"]
    assert _item(note(ME))["entity_id"] is None


def test_only_the_owner_can_mark_a_message_read():
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        try:
            async with async_sessionmaker(engine, class_=AsyncSession)() as session:
                mine, theirs = note(ME), note(OTHER)
                session.add_all([mine, theirs])
                await session.flush()
                service = NotificationService(session)

                await service.mark_read(theirs.id, ME)
                await service.mark_read(mine.id, ME)

                for row in (mine, theirs):
                    await session.refresh(row)
                return mine.is_read, theirs.is_read
        finally:
            await engine.dispose()

    assert asyncio.run(main()) == (True, False)
