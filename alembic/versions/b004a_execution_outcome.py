"""Persist latest execution outcome separately from availability."""
from alembic import op
import sqlalchemy as sa

revision = "b004a_execution_outcome"
down_revision = "a4c9e72b1d60"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("threads", sa.Column("execution_outcome", sa.String(50), nullable=True))
    op.add_column("threads", sa.Column("execution_error_code", sa.String(50), nullable=True))


def downgrade():
    op.drop_column("threads", "execution_error_code")
    op.drop_column("threads", "execution_outcome")
