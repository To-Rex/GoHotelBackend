"""Xodim faolligi (online/offline): signal yozish va oraliqlar hisobi.

Hisobotdagi ajratish — tests/test_finance_by_staff.py.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from app.application.services import presence_service
from app.application.services.presence_service import IDLE, due, merge, overlap, touch
from app.infrastructure.database.models.presence import UserPresence

T = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
HOTEL, BRANCH, USER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class Result:
    def __init__(self, rowcount):
        self.rowcount = rowcount


class FakeSession:
    def __init__(self, rowcount):
        self.rowcount, self.sql, self.added = rowcount, [], []

    async def execute(self, stmt):
        self.sql.append(str(stmt))
        return Result(self.rowcount)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass


def staff(**kw):
    return {"id": uuid.uuid4(), "hotel_id": HOTEL, "actual_user_type": "EMPLOYEE", **kw}


def test_only_hotel_staff_are_tracked():
    assert due(staff()) and due(staff(actual_user_type="ADMIN"))
    # Sozlovchi mehmonxonada administrator bo'lib ishlaydi, lekin xodim emas
    assert not due(staff(actual_user_type="CONFIGURATOR", user_type="ADMIN"))
    assert not due(staff(actual_user_type="SUPER_ADMIN", hotel_id=None))
    assert not due(staff(id=None))


def test_signals_are_throttled_per_user(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(presence_service.time, "monotonic", lambda: clock[0])
    user, other = staff(), staff()
    assert due(user) and not due(user)
    assert due(other)  # boshqa xodimga ta'sir qilmaydi
    clock[0] += presence_service.THROTTLE_SECONDS
    assert due(user)


def test_touch_extends_a_live_interval_or_opens_a_new_one():
    live = FakeSession(rowcount=1)
    asyncio.run(touch(live, HOTEL, BRANCH, USER, T))
    assert not live.added
    assert "UPDATE user_presence SET last_seen_at" in live.sql[0]
    # Faqat shu xodimning shu filialdagi hali "tirik" oralig'i uzayadi
    assert "user_presence.user_id =" in live.sql[0] and "user_presence.branch_id =" in live.sql[0]
    assert "user_presence.last_seen_at >=" in live.sql[0]

    stale = FakeSession(rowcount=0)
    asyncio.run(touch(stale, HOTEL, None, USER, T))
    (row,) = stale.added
    assert isinstance(row, UserPresence)
    assert (row.hotel_id, row.branch_id, row.user_id) == (HOTEL, None, USER)
    assert row.started_at == row.last_seen_at == T
    assert "user_presence.branch_id IS NULL" in stale.sql[0]


def test_merge_and_overlap():
    merged = merge([
        (T + 60 * M, T + 90 * M),
        (T, T + 30 * M),
        (T + 20 * M, T + 40 * M),  # kesishadi
        (T + 40 * M, T + 45 * M),  # tutash
        (T + 50 * M, T + 50 * M),  # bo'sh
    ])
    assert merged == [(T, T + 45 * M), (T + 60 * M, T + 90 * M)]
    assert overlap(T + 30 * M, T + 75 * M, merged) == (15 + 15) * 60
    assert overlap(T + 100 * M, T + 200 * M, merged) == 0
    assert IDLE == 5 * M
