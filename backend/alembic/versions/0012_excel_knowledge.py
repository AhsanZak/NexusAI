"""Store a workbook knowledge space beside each uploaded spreadsheet.

Revision ID: 0012_excel_knowledge
Revises: 0011_knowledge_spaces
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_excel_knowledge"
down_revision = "0011_knowledge_spaces"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "excel_workbooks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("app.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(300), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        schema="app",
    )
    op.create_table(
        "excel_workbook_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workbook_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("app.uploaded_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(300), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column("changes", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("document_id", name="uq_app_excel_version_document"),
        sa.UniqueConstraint("workbook_id", "version_number", name="uq_app_excel_version_number"),
        schema="app",
    )
    op.create_table(
        "excel_relationships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "version_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbook_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_sheet", sa.String(200), nullable=False),
        sa.Column("source_column", sa.String(200), nullable=False),
        sa.Column("target_sheet", sa.String(200), nullable=False),
        sa.Column("target_column", sa.String(200), nullable=False),
        sa.Column("relationship_type", sa.String(20), nullable=False),
        sa.Column("source_unique", sa.Boolean(), nullable=False),
        sa.Column("target_unique", sa.Boolean(), nullable=False),
        sa.Column("matched_count", sa.Integer(), nullable=False),
        sa.Column("unmatched_source", sa.Integer(), nullable=False),
        sa.Column("unmatched_target", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("validation_status", sa.String(20), nullable=False),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("history", postgresql.JSONB(), nullable=False),
        schema="app",
    )
    op.create_table(
        "excel_business_rules",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workbook_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "version_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbook_versions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("sheet", sa.String(200), nullable=False),
        sa.Column("column_name", sa.String(200), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("confirmation_status", sa.String(20), nullable=False),
        sa.Column("history", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        schema="app",
    )
    op.create_table(
        "excel_executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "version_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbook_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("app.uploaded_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=False),
        sa.Column("audit", postgresql.JSONB(), nullable=False),
        sa.Column("validation_status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        schema="app",
    )


def downgrade() -> None:
    op.drop_table("excel_executions", schema="app")
    op.drop_table("excel_business_rules", schema="app")
    op.drop_table("excel_relationships", schema="app")
    op.drop_table("excel_workbook_versions", schema="app")
    op.drop_table("excel_workbooks", schema="app")
