"""Per-user memory: curated notes, learning settings, a frozen copy per chat, history search.

Revision ID: 0017_user_memory
Revises: 0016_native_vectors
Create Date: 2026-12-08

Additive only. Nothing existing is changed except one new nullable column on the chats.
"""

import sqlalchemy as sa
from alembic import op

revision = "0017_user_memory"
down_revision = "0016_native_vectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("app.users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="active"),
        sa.Column("source", sa.String(10), nullable=False, server_default="user"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('user', 'memory')", name="ck_memory_entries_kind"),
        sa.CheckConstraint("status IN ('active', 'pending')", name="ck_memory_entries_status"),
        schema="app",
    )
    op.create_index(
        "ix_app_memory_entries_user",
        "memory_entries",
        ["user_id", "kind", "status"],
        schema="app",
    )
    op.create_table(
        "memory_state",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("app.users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("auto_learn", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("write_approval", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reviewed_through", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_review_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_review_status", sa.String(20), nullable=True),
        sa.Column("last_review_detail", sa.Text(), nullable=True),
        schema="app",
    )
    op.add_column(
        "chat_conversations",
        sa.Column("memory_snapshot", sa.Text(), nullable=True),
        schema="app",
    )
    # Searching the whole chat history is plain PostgreSQL full-text search: no model call.
    # The `simple` configuration splits on letters and digits without stemming, so it works for
    # Arabic as well as English.
    op.execute(
        "CREATE INDEX ix_app_chat_messages_fts ON app.chat_messages "
        "USING gin (to_tsvector('simple', content))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS app.ix_app_chat_messages_fts")
    op.drop_column("chat_conversations", "memory_snapshot", schema="app")
    op.drop_table("memory_state", schema="app")
    op.drop_index("ix_app_memory_entries_user", table_name="memory_entries", schema="app")
    op.drop_table("memory_entries", schema="app")
