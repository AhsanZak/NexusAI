"""Keep a vector for each chat message so a new question can be matched to this chat.

Revision ID: 0013_chat_message_embeddings
Revises: 0012_excel_knowledge
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013_chat_message_embeddings"
down_revision = "0012_excel_knowledge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_messages",
        sa.Column("embedding", JSONB(), nullable=True),
        schema="app",
    )


def downgrade() -> None:
    op.drop_column("chat_messages", "embedding", schema="app")
