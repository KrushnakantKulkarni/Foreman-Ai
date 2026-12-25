"""Add document_uploads parent table and nullable chunk link columns."""
from alembic import op
import sqlalchemy as sa

revision = "b005a_document_uploads"
down_revision = "b004b2_idempotency_run_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_uploads",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default=sa.text("'parsed'"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("size_bytes >= 0", name="ck_document_uploads_size_bytes_non_negative"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "user_id", name="uq_document_uploads_id_user"),
    )
    op.create_index(
        "ix_document_uploads_user_created_id",
        "document_uploads",
        ["user_id", "created_at", "id"],
        unique=False,
    )

    op.add_column("documents", sa.Column("upload_id", sa.UUID(), nullable=True))
    op.add_column("documents", sa.Column("page_number", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_documents_upload_user",
        "documents",
        "document_uploads",
        ["upload_id", "user_id"],
        ["id", "user_id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_documents_upload_chunk_index",
        "documents",
        ["upload_id", "chunk_index"],
    )
    op.create_check_constraint(
        "ck_documents_page_number_positive",
        "documents",
        "page_number IS NULL OR page_number >= 1",
    )


def downgrade() -> None:
    op.drop_constraint("ck_documents_page_number_positive", "documents", type_="check")
    op.drop_constraint("uq_documents_upload_chunk_index", "documents", type_="unique")
    op.drop_constraint("fk_documents_upload_user", "documents", type_="foreignkey")
    op.drop_column("documents", "page_number")
    op.drop_column("documents", "upload_id")
    op.drop_index("ix_document_uploads_user_created_id", table_name="document_uploads")
    op.drop_table("document_uploads")
