"""What the platform has learned about one person, kept apart for each account."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class MemoryEntry(Base):
    """One short note. `kind` is "user" (who the person is) or "memory" (how to help them)."""

    __tablename__ = "memory_entries"
    __table_args__ = (
        Index("ix_app_memory_entries_user", "user_id", "kind", "status"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app.users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # "active" notes are in the memory a new chat starts with. "pending" notes wait for the
    # person to approve them.
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="active")
    # Who wrote it: "user" (typed by the person), "chat" (they asked in a chat to remember it),
    # or "review" (the periodic review of their chats).
    source: Mapped[str] = mapped_column(String(10), nullable=False, default="user")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MemoryState(Base):
    """The person's learning settings and what the last review did."""

    __tablename__ = "memory_state"
    __table_args__ = {"schema": "app"}

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app.users.id", ondelete="CASCADE"), primary_key=True
    )
    auto_learn: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    write_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Messages sent after this moment have not been reviewed yet.
    reviewed_through: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_review_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_review_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
