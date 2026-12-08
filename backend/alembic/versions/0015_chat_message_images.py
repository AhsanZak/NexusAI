"""The pictures shown with a saved answer, so a reopened chat still shows them.

Revision ID: 0015_chat_message_images
Revises: 0014_excel_notes_steps
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0015_chat_message_images"
down_revision = "0014_excel_notes_steps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_messages", sa.Column("images", JSONB(), nullable=True), schema="app")


def downgrade() -> None:
    op.drop_column("chat_messages", "images", schema="app")
