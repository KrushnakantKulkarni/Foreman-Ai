"""Widen usage cost precision."""

from alembic import op
import sqlalchemy as sa

revision = "a4c9e72b1d60"
down_revision = "88f720d8bc88"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "usage_logs",
        "cost_usd",
        existing_type=sa.Numeric(10, 4),
        type_=sa.Numeric(12, 6),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "usage_logs",
        "cost_usd",
        existing_type=sa.Numeric(12, 6),
        type_=sa.Numeric(10, 4),
        existing_nullable=False,
    )
