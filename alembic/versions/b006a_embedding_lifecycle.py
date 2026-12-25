"""Add nullable embedding attempt and model metadata."""

import sqlalchemy as sa
from alembic import op

revision = "b006a_embedding_lifecycle"
down_revision = "b005a_document_uploads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_uploads", sa.Column("embedding_run_id", sa.UUID(), nullable=True))
    op.add_column("document_uploads", sa.Column("embedding_model", sa.String(100), nullable=True))


def downgrade() -> None:
    op.drop_column("document_uploads", "embedding_model")
    op.drop_column("document_uploads", "embedding_run_id")
