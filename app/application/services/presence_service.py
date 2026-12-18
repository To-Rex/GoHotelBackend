"""Xodim faolligi: online / offline.

ONLINE — xodim so'nggi 5 daqiqa (`IDLE`) ichida dasturda harakat qilgan.
Signal ikki yo'ldan keladi:

* veb-panel — xodim sichqoncha/klaviaturaga tekkanda `POST /presence/ping`
  (daqiqada ko'pi bilan bir marta). Ochiq qolgan tabning fon so'rovlari
  signal EMAS;
* mobil ilova alohida signal yubormaydi — uning har bir so'rovi signal
  (`get_current_user`): ilova ekranda ochiq turgan vaqt.

Signallar orasi `IDLE` dan oshmasa bitta oraliq (`user_presence` qatori)
uzayadi, oshsa yangisi ochiladi. Hisobotda har oraliq oxiriga `IDLE`
qo'shiladi ("oxirgi harakatdan keyin 5 daqiqa online") va smena vaqti bilan
kesishtiriladi: finance_summary_service.by_staff.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database.models.presence import UserPresence

logger = logging.getLogger(__name__)

#: Shuncha vaqt harakat bo'lmasa xodim offline
IDLE = timedelta(minutes=5)
#: Bitta xodimdan bazaga yozish oralig'i (har so'rovda yozilmasin)
THROTTLE_SECONDS = 30.0

#: Xodim → oxirgi yozilgan signal (monotonic). Server bitta jarayon (Procfile).
_last: dict[UUID, float] = {}
_tasks: set[asyncio.Task] = set()


def due(current_user: dict) -> bool:
    """Signal yozilsinmi: mehmonxona xodimi va oxirgisidan beri vaqt o'tgan.

    Tizim ma'muri va sozlovchi (mehmonxonaga administrator bo'lib kirgan)
    xodim emas — ular hisobotga tushmaydi.
    """
    user_id = current_user.get("id")
    if (
        not user_id
        or not current_user.get("hotel_id")
        or current_user.get("actual_user_type") not in ("ADMIN", "EMPLOYEE")
    ):
        return False
    now = time.monotonic()
    if now - _last.get(user_id, float("-inf")) < THROTTLE_SECONDS:
        return False
    _last[user_id] = now
    return True


async def touch(
    session: AsyncSession,
    hotel_id: UUID,
    branch_id: UUID | None,
    user_id: UUID,
    now: datetime | None = None,
) -> None:
    """Signalni yozadi: oxirgi oraliq hali "tirik" bo'lsa uzaytiradi, aks
    holda yangisini ochadi. Commit chaqiruvchida."""
    now = now or datetime.now(timezone.utc)
    result = await session.execute(
        update(UserPresence)
        .where(
            UserPresence.user_id == user_id,
            UserPresence.branch_id == branch_id,
            UserPresence.last_seen_at >= now - IDLE,
        )
        .values(last_seen_at=now)
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        session.add(
            UserPresence(
                hotel_id=hotel_id,
                branch_id=branch_id,
                user_id=user_id,
                started_at=now,
                last_seen_at=now,
            )
        )
        await session.flush()


def touch_later(current_user: dict) -> None:
    """Signalni FONDA, o'z sessiyasida yozadi — so'rovni kutdirmaydi, uning
    tranzaksiyasiga qulf qo'shmaydi va hech qachon yiqitmaydi."""
    if not due(current_user):
        return
    task = asyncio.get_running_loop().create_task(
        _touch_quietly(current_user["hotel_id"], current_user.get("branch_id"), current_user["id"])
    )
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _touch_quietly(hotel_id: UUID, branch_id: UUID | None, user_id: UUID) -> None:
    try:
        from app.core.database import _get_session_factory

        async with _get_session_factory()() as session:
            await touch(session, hotel_id, branch_id, user_id)
            await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Xodim faolligini yozib bo'lmadi", exc_info=True)


# ------------------------------------------------------- hisobot hisobi --


def merge(intervals) -> list[tuple[datetime, datetime]]:
    """Kesishgan oraliqlarni birlashtiradi (bir vaqtda ikki qurilma, yoki
    oxiriga qo'shilgan `IDLE` keyingi oraliqqa yetib borgan)."""
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def overlap(start: datetime, end: datetime, merged) -> float:
    """[start, end) ning birlashtirilgan oraliqlar bilan kesishgan soniyalari."""
    return sum(
        max(0.0, (min(end, hi) - max(start, lo)).total_seconds()) for lo, hi in merged
    )
