"""Mehmon yuzini tanish — butun tizim uchun bitta indeks (bazasiz).

Grand'da biriktirilgan yuz Anna Hostel filialidagi kameradan kelganda ham
tanilishi kerak: indeks mehmonxona/filialga bo'linmaydi, so'rovda
`hotel_id` sharti yo'q, o'chirish hamma joydan.
"""
from __future__ import annotations

import asyncio
import uuid

import numpy as np
import pytest

import app.infrastructure.database.models  # noqa: F401
from app.application.services import guest_face_service as gfs


def vec(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return gfs.l2_normalize(rng.normal(size=gfs.EMBEDDING_DIM).astype(np.float32))


class FakeResult:
    def __init__(self, rows, first=None):
        self.rows = rows
        self._first = first

    def all(self):
        return list(self.rows)

    def first(self):
        return self._first


class FakeSession:
    """`execute` indeks qatorlarini qaytaradi va indeks so'rovlarini eslab
    qoladi (holat belgisi va begonalar namunasi so'rovlari alohida)."""

    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.signature_checks = 0

    async def execute(self, stmt):
        head = str(stmt).split("FROM")[0]
        if "count(" in head:
            self.signature_checks += 1
            return FakeResult([], first=(len(self.rows), None))
        if "face_sightings.embedding" in head:
            return FakeResult([])
        self.statements.append(stmt)
        return FakeResult(self.rows)


@pytest.fixture(autouse=True)
def fresh_index():
    gfs.invalidate_index()
    yield
    gfs.invalidate_index()


GRAND_GUEST = uuid.uuid4()
ANNA_GUEST = uuid.uuid4()
# Ikki mehmonxonada biriktirilgan ikki mehmon — indeks ikkalasini ham oladi
GRAND, ANNA = uuid.uuid4(), uuid.uuid4()
ROWS = [
    (uuid.uuid4(), GRAND_GUEST, gfs.pack_embedding(vec(1)), GRAND, "manual"),
    (uuid.uuid4(), ANNA_GUEST, gfs.pack_embedding(vec(2)), ANNA, "manual"),
]


def test_index_statement_has_no_hotel_or_branch_filter():
    sql = str(gfs.index_statement().compile(compile_kwargs={"literal_binds": True}))
    where = sql.split("WHERE", 1)[1]
    assert "hotel_id" not in where and "branch_id" not in where
    assert "is_deleted" in where  # o'chirilgan mehmon indeksga kirmaydi


def test_guest_enrolled_at_one_hotel_is_recognized_anywhere():
    session = FakeSession(ROWS)
    # Anna Hostel kamerasi Grand mehmonini ko'rdi — mehmonxona so'ralmaydi
    result = asyncio.run(gfs.identify(session, vec(1)))
    assert result.status == "recognized" and result.guest_id == GRAND_GUEST
    assert result.candidates == 2

    result = asyncio.run(gfs.identify(session, vec(2)))
    assert result.guest_id == ANNA_GUEST

    # Begona yuz — hech kim
    assert asyncio.run(gfs.identify(session, vec(99))).status == "unknown"


def test_index_is_cached_until_invalidated():
    session = FakeSession(ROWS)
    asyncio.run(gfs.identify(session, vec(1)))
    asyncio.run(gfs.identify(session, vec(2)))
    assert len(session.statements) == 1  # ikkinchi qidiruv keshdan

    stats = gfs.index_stats()
    assert stats["loaded"] is True and stats["profiles"] == 2 and stats["stale"] is False

    gfs.invalidate_index()
    assert gfs.index_stats()["stale"] is True
    asyncio.run(gfs.identify(session, vec(1)))
    assert len(session.statements) == 2  # qayta qurildi


def test_index_notices_changes_made_by_another_process(monkeypatch):
    """Bu jarayon bilmagan o'zgarish (boshqa worker, o'tkazib yuborilgan
    signal): davriy tekshiruv bazadagi holat belgisini solishtiradi."""
    session = FakeSession(list(ROWS))
    asyncio.run(gfs.identify(session, vec(1)))
    assert len(session.statements) == 1

    # Muddat o'tdi, baza o'zgarmagan — bitta arzon so'rov, qayta qurish yo'q
    monkeypatch.setattr(gfs, "INDEX_RECHECK_SECONDS", 0)
    checks = session.signature_checks
    asyncio.run(gfs.identify(session, vec(1)))
    assert session.signature_checks == checks + 1 and len(session.statements) == 1

    # Boshqa jarayon shablon qo'shdi — indeks o'zi yangilanadi
    newcomer = uuid.uuid4()
    session.rows.append((uuid.uuid4(), newcomer, gfs.pack_embedding(vec(3)), GRAND, "manual"))
    result = asyncio.run(gfs.identify(session, vec(3)))
    assert len(session.statements) == 2 and result.guest_id == newcomer


def test_stranger_sample_is_refreshed_without_rebuilding_the_index(monkeypatch):
    """Ko'rinishlar bazada muddati bilan o'chadi — xotiradagi namuna ham
    yangilanib turadi, shablonlar esa qayta o'qilmaydi."""
    session = FakeSession(list(ROWS))
    index = asyncio.run(gfs.get_index(session))
    index.cohort = np.vstack([vec(50)])
    monkeypatch.setattr(gfs, "INDEX_RECHECK_SECONDS", 0)
    asyncio.run(gfs.get_index(session))
    assert index.cohort.shape[0] == 1  # hali erta

    monkeypatch.setattr(gfs, "COHORT_REFRESH_SECONDS", 0)
    assert asyncio.run(gfs.get_index(session)) is index
    assert index.cohort.shape[0] == 0 and len(session.statements) == 1


def test_corrupt_profile_is_skipped_not_fatal():
    session = FakeSession([*ROWS, (uuid.uuid4(), uuid.uuid4(), b"broken", GRAND, "manual")])
    result = asyncio.run(gfs.identify(session, vec(1)))
    assert result.guest_id == GRAND_GUEST and result.candidates == 2


def test_index_remembers_where_and_how_each_template_was_enrolled():
    learned = 0.9 * vec(1) + 0.1 * vec(4)  # Grand mehmonining yangi ko'rinishi
    session = FakeSession([*ROWS, (uuid.uuid4(), GRAND_GUEST, gfs.pack_embedding(learned), ANNA, "vision")])
    index = asyncio.run(gfs.get_index(session))
    assert list(index.hotel_ids) == [GRAND, ANNA, ANNA]
    assert list(index.anchors) == [True, True, False]


def test_forget_guest_removes_everywhere_without_hotel():
    """Signaturada `hotel_id` yo'q — o'chirish mehmonxonaga bog'lanmaydi."""
    import inspect

    params = inspect.signature(gfs.forget_guest).parameters
    assert "hotel_id" not in params and "guest_id" in params
    assert "hotel_id" not in inspect.signature(gfs.identify).parameters
