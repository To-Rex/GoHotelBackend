"""Mehmon qidiruvi: telefon formati va JSHSHIR ham topiladi."""
import asyncio
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.infrastructure.database.repositories.guest_repo import GuestRepository


class _Result:
    def scalars(self):
        return SimpleNamespace(all=lambda: [])


class _Session:
    def __init__(self):
        self.stmt = None

    async def execute(self, stmt):
        self.stmt = stmt
        return _Result()


def _sql(query: str) -> str:
    session = _Session()
    asyncio.run(GuestRepository(session).search(None, query))
    return str(
        session.stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def test_phone_is_matched_without_format():
    sql = _sql("+998 99 534 03 13")
    assert "regexp_replace" in sql
    assert "995340313" in sql


def test_id_document_number_is_searchable():
    assert "id_document_number" in _sql("12345678901234")


def test_last_four_digits_of_the_phone_find_the_guest():
    sql = _sql("4433")
    assert "right(regexp_replace" in sql and ", 4) = '4433'" in sql
    # telefon bo'yicha mos kelganlar ro'yxat boshida
    assert "ORDER BY CASE WHEN" in sql


def test_seven_digits_match_the_end_of_the_phone():
    assert ", 7) = '1534433'" in _sql("153-44-33")


def test_short_digits_inside_text_are_not_a_phone():
    sql = _sql("AA4433")
    assert "regexp_replace" not in sql and "CASE" not in sql
    assert "regexp_replace" not in _sql("443")
