"""hostess permissions

Hostes lavozimi uchun uchta tor ruxsat: mijoz kirganini, chiqqanini va xona
tozalanganini tasdiqlash. Deploy'da faqat `alembic upgrade head` ishlaydi
(seed skripti emas), shuning uchun kodlar shu yerda qo'shiladi —
idempotent: mavjud bo'lsa tashlab ketiladi.

Revision ID: f7a9c1e3b5d8
Revises: e3a5c7d9f1b4
"""
from typing import Sequence, Union
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "f7a9c1e3b5d8"
down_revision: Union[str, None] = "e3a5c7d9f1b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# scripts/seed_permissions.py dagi bilan bir xil
PERMISSIONS = (
    ("hostess.check_in", "Confirm Guest Arrival", "Confirm that a guest has arrived (check-in)"),
    ("hostess.check_out", "Confirm Guest Departure", "Confirm that a guest has left (starts check-out)"),
    ("hostess.room_clean", "Confirm Room Cleaned", "Confirm that a room has been cleaned"),
)


def upgrade() -> None:
    for code, name, description in PERMISSIONS:
        op.execute(
            sa.text(
                "INSERT INTO permissions "
                "(id, name, code, description, module, is_active, created_at) "
                "SELECT CAST(:id AS uuid), :name, :code, :description, "
                "'hostess', true, now() "
                "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE code = :code)"
            ).bindparams(
                id=str(uuid4()), name=name, code=code, description=description
            )
        )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM user_permissions WHERE permission_id IN "
            "(SELECT id FROM permissions WHERE module = 'hostess')"
        )
    )
    op.execute(sa.text("DELETE FROM permissions WHERE module = 'hostess'"))
