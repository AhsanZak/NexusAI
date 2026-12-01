"""Workbook notes written by the owner, and the steps behind each saved answer.

Revision ID: 0014_excel_notes_steps
Revises: 0013_chat_message_embeddings
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014_excel_notes_steps"
down_revision = "0013_chat_message_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "excel_notes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workbook_id",
            sa.Uuid(),
            sa.ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sheet", sa.String(200), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column("embedding", JSONB(), nullable=True),
        sa.Column("embedding_model", sa.String(80), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        schema="app",
    )
    op.create_index(
        "ix_app_excel_notes_workbook", "excel_notes", ["workbook_id"], schema="app"
    )
    op.add_column("chat_messages", sa.Column("steps", JSONB(), nullable=True), schema="app")


def downgrade() -> None:
    op.drop_column("chat_messages", "steps", schema="app")
    op.drop_index("ix_app_excel_notes_workbook", table_name="excel_notes", schema="app")
    op.drop_table("excel_notes", schema="app")
