"""Add nullable run_id to idempotency_keys."""
from alembic import op
import sqlalchemy as sa

revision = "b004b2_idempotency_run_id"
down_revision = "b004a_execution_outcome"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("idempotency_keys", sa.Column("run_id", sa.UUID(), nullable=True))


def downgrade() -> None:
    op.drop_column("idempotency_keys", "run_id")
