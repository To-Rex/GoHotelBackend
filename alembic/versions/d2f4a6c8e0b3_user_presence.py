"""user_presence — xodimning online oraliqlari

Xodimlar hisoboti ishlagan vaqtni online/offline ga ajratadi: har qator —
xodim dasturda faol bo'lgan oraliq (birinchi va oxirgi signal).

Revision ID: d2f4a6c8e0b3
Revises: c0e2a4b6d8f1
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "d2f4a6c8e0b3"
down_revision: Union[str, None] = "c0e2a4b6d8f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_presence",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("hotel_id", sa.UUID(), nullable=False),
        sa.Column("branch_id", sa.UUID(), nullable=True),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["hotel_id"], ["hotels.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_presence_hotel_id", "user_presence", ["hotel_id"])
    op.create_index("ix_user_presence_branch_id", "user_presence", ["branch_id"])
    op.create_index("ix_user_presence_user_seen", "user_presence", ["user_id", "last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_user_presence_user_seen", table_name="user_presence")
    op.drop_index("ix_user_presence_branch_id", table_name="user_presence")
    op.drop_index("ix_user_presence_hotel_id", table_name="user_presence")
    op.drop_table("user_presence")
