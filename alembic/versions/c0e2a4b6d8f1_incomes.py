"""incomes (boshqa kirimlar) va kirim toifalari

Moliya → Kirim-chiqim sahifasi:

* `incomes` — bron to'lovi va do'kon savdosidan tashqari kirimlar
  (xarajatlar jadvalining ko'zgudagi aksi). `kind = OPENING` — pul
  aylanmasi hisoboti uchun "qoldiqni belgilash" yozuvi.
* `expense_categories.kind` — toifalar ro'yxati turi: "expense" (mavjud
  qatorlar) yoki "income". Nomning yagonaligi endi ro'yxat ichida.

Revision ID: c0e2a4b6d8f1
Revises: b8d0f2a4c6e8
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "c0e2a4b6d8f1"
down_revision: Union[str, None] = "b8d0f2a4c6e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "incomes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("hotel_id", sa.UUID(), nullable=False),
        sa.Column("branch_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.String(length=10), nullable=False, server_default="INCOME"),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("category", sa.String(length=50), nullable=True),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("payment_method", sa.String(length=20), nullable=False, server_default="CASH"),
        sa.Column("income_date", sa.Date(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount >= 0", name="ck_incomes_amount"),
        sa.ForeignKeyConstraint(["hotel_id"], ["hotels.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_incomes_hotel_id", "incomes", ["hotel_id"])
    op.create_index("ix_incomes_branch_id", "incomes", ["branch_id"])
    op.create_index("ix_incomes_hotel_income_date", "incomes", ["hotel_id", "income_date"])
    op.create_index("ix_incomes_created_by_created_at", "incomes", ["created_by", "created_at"])

    op.add_column(
        "expense_categories",
        sa.Column("kind", sa.String(length=10), nullable=False, server_default="expense"),
    )
    op.drop_index("ux_expense_categories_hotel_name", table_name="expense_categories")
    op.create_index(
        "ux_expense_categories_hotel_kind_name",
        "expense_categories",
        ["hotel_id", "kind", sa.text("lower(name)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_expense_categories_hotel_kind_name", table_name="expense_categories")
    # Kirim toifalari eski yagonalik qoidasiga sig'maydi ("Boshqa" ikki marta)
    op.execute("DELETE FROM expense_categories WHERE kind <> 'expense'")
    op.create_index(
        "ux_expense_categories_hotel_name",
        "expense_categories",
        ["hotel_id", sa.text("lower(name)")],
        unique=True,
    )
    op.drop_column("expense_categories", "kind")
    op.drop_index("ix_incomes_created_by_created_at", table_name="incomes")
    op.drop_index("ix_incomes_hotel_income_date", table_name="incomes")
    op.drop_index("ix_incomes_branch_id", table_name="incomes")
    op.drop_index("ix_incomes_hotel_id", table_name="incomes")
    op.drop_table("incomes")
