"""Add the financial admission ledger. Production downgrade requires exposure recovery."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "b007a_budget_reservations"
down_revision = "b006a_embedding_lifecycle"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "budget_reservations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("operation_kind", sa.String(32), nullable=False),
        sa.Column("operation_index", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("budget_date", sa.Date(), nullable=False),
        sa.Column("reserved_microusd", sa.BigInteger(), nullable=False),
        sa.Column("settled_microusd", sa.Numeric(40, 0)),
        sa.Column("pricing_snapshot", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "operation_id", "operation_kind", "operation_index"),
        sa.CheckConstraint("reserved_microusd >= 0 AND operation_index >= 0"),
        sa.CheckConstraint(
            "(status IN ('reserved','uncertain') AND settled_microusd IS NULL AND settled_at IS NULL) OR "
            "(settled_microusd IS NOT NULL AND settled_at IS NOT NULL AND "
            "((status = 'settled' AND settled_microusd BETWEEN 0 AND reserved_microusd) OR "
            "(status = 'overrun' AND settled_microusd > reserved_microusd)))"
        ),
    )
    op.create_index("ix_budget_user_day", "budget_reservations", ["user_id", "budget_date"])
    op.create_index("ix_budget_day", "budget_reservations", ["budget_date"])


def downgrade():
    op.drop_table("budget_reservations")
