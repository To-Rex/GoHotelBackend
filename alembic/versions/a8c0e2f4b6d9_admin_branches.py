"""administratorning filial mas'uliyati

Administrator odatda mehmonxonaning barcha filialini boshqaradi. Sozlovchi
yoki tizim ma'muri uni bir nechta filial bilan cheklashi mumkin:
`users.branch_restricted` + `user_branches` (mas'ul filiallar ro'yxati).
Mavjud administratorlar o'zgarmaydi — hammasi "barcha filial" bo'lib qoladi.

Revision ID: a8c0e2f4b6d9
Revises: f7a9c1e3b5d8
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "a8c0e2f4b6d9"
down_revision: Union[str, None] = "f7a9c1e3b5d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "branch_restricted", sa.Boolean(), nullable=False, server_default="false"
        ),
    )
    op.create_table(
        "user_branches",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("branch_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "branch_id"),
    )
    op.create_index("ix_user_branches_branch_id", "user_branches", ["branch_id"])


def downgrade() -> None:
    op.drop_index("ix_user_branches_branch_id", table_name="user_branches")
    op.drop_table("user_branches")
    op.drop_column("users", "branch_restricted")
