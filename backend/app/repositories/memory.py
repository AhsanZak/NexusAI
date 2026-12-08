"""Each person's memory notes, learning settings and searchable chat history."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal
from app.models.chat import ChatConversation, ChatMessage
from app.models.memory import MemoryEntry, MemoryState

SEPARATOR = "\n§\n"


def used_chars(contents: list[str]) -> int:
    """The length of a list of notes as it is written into a chat."""
    return len(SEPARATOR.join(contents))


class MemoryWriteError(Exception):
    """A note was not written. The message says why, in words the person can act on."""


class NoteTooLong(MemoryWriteError):
    pass


class MemoryFull(MemoryWriteError):
    """The list has no room. Nothing is trimmed: merge or remove a note first."""

    def __init__(self, kind: str, used: int, limit: int, needed: int) -> None:
        self.kind, self.used, self.limit, self.needed = kind, used, limit, needed
        super().__init__(
            f"This list is full ({used:,} of {limit:,} characters used) and the note needs "
            f"{needed:,} more. Merge or remove a note first."
        )


class DuplicateNote(MemoryWriteError):
    pass


class NoteNotFound(MemoryWriteError):
    pass


async def _locked_state(session: AsyncSession, user_id: uuid.UUID) -> MemoryState:
    """Create the person's settings row if needed and lock it, so writes are one at a time."""
    await session.execute(
        insert(MemoryState)
        .values(user_id=user_id)
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    result = await session.execute(
        select(MemoryState).where(MemoryState.user_id == user_id).with_for_update()
    )
    return result.scalar_one()


async def ensure_state(user_id: uuid.UUID) -> MemoryState:
    async with SessionLocal() as session:
        await session.execute(
            insert(MemoryState)
            .values(user_id=user_id)
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        await session.commit()
        result = await session.execute(select(MemoryState).where(MemoryState.user_id == user_id))
        return result.scalar_one()


async def update_state(user_id: uuid.UUID, **fields: Any) -> MemoryState:
    async with SessionLocal() as session:
        state = await _locked_state(session, user_id)
        for name, value in fields.items():
            setattr(state, name, value)
        await session.commit()
        return state


async def entries_for(
    user_id: uuid.UUID, *, kind: str | None = None, status: str | None = None
) -> list[MemoryEntry]:
    async with SessionLocal() as session:
        query = select(MemoryEntry).where(MemoryEntry.user_id == user_id)
        if kind is not None:
            query = query.where(MemoryEntry.kind == kind)
        if status is not None:
            query = query.where(MemoryEntry.status == status)
        result = await session.execute(query.order_by(MemoryEntry.created_at, MemoryEntry.id))
        return list(result.scalars().all())


async def _active(session: AsyncSession, user_id: uuid.UUID, kind: str) -> list[MemoryEntry]:
    result = await session.execute(
        select(MemoryEntry)
        .where(
            MemoryEntry.user_id == user_id,
            MemoryEntry.kind == kind,
            MemoryEntry.status == "active",
        )
        .order_by(MemoryEntry.created_at, MemoryEntry.id)
    )
    return list(result.scalars().all())


async def _same_note_exists(
    session: AsyncSession, user_id: uuid.UUID, kind: str, content: str, *, skip: uuid.UUID | None
) -> bool:
    query = select(MemoryEntry.id).where(
        MemoryEntry.user_id == user_id,
        MemoryEntry.kind == kind,
        func.lower(MemoryEntry.content) == content.lower(),
    )
    if skip is not None:
        query = query.where(MemoryEntry.id != skip)
    return (await session.execute(query.limit(1))).first() is not None


def _check_room(kind: str, others: list[str], content: str, limit: int) -> None:
    if len(content) > limit:
        raise NoteTooLong(f"One note can hold at most {limit:,} characters.")
    used = used_chars(others)
    after = used_chars([*others, content])
    if after > limit:
        raise MemoryFull(kind, used, limit, after - limit)


async def add_entry(
    user_id: uuid.UUID,
    kind: str,
    content: str,
    source: str,
    limit: int,
    *,
    pending: bool = False,
) -> MemoryEntry:
    """Write one note. A note that does not fit is refused, never shortened."""
    async with SessionLocal() as session:
        await _locked_state(session, user_id)
        if await _same_note_exists(session, user_id, kind, content, skip=None):
            raise DuplicateNote("That note is already saved.")
        if not pending:
            active = await _active(session, user_id, kind)
            _check_room(kind, [entry.content for entry in active], content, limit)
        row = MemoryEntry(
            id=uuid.uuid4(),
            user_id=user_id,
            kind=kind,
            content=content,
            status="pending" if pending else "active",
            source=source,
        )
        session.add(row)
        await session.commit()
        return row


async def _entry(session: AsyncSession, user_id: uuid.UUID, entry_id: uuid.UUID) -> MemoryEntry:
    row = await session.get(MemoryEntry, entry_id)
    if row is None or row.user_id != user_id:
        raise NoteNotFound("That note was not found.")
    return row


async def _release_snapshots(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Chats keep the memory they began with. Once a note is removed or reworded, any chat that
    still holds the old text must read the current memory the next time it is used."""
    await session.execute(
        update(ChatConversation)
        .where(ChatConversation.user_id == user_id)
        .values(memory_snapshot=None)
    )


async def replace_entry(
    user_id: uuid.UUID, entry_id: uuid.UUID, content: str, limit: int
) -> MemoryEntry:
    async with SessionLocal() as session:
        await _locked_state(session, user_id)
        row = await _entry(session, user_id, entry_id)
        if await _same_note_exists(session, user_id, row.kind, content, skip=row.id):
            raise DuplicateNote("That note is already saved.")
        if row.status == "active":
            others = [
                entry.content
                for entry in await _active(session, user_id, row.kind)
                if entry.id != row.id
            ]
            _check_room(row.kind, others, content, limit)
        row.content = content
        row.updated_at = datetime.now(UTC)
        await _release_snapshots(session, user_id)
        await session.commit()
        return row


async def remove_entry(user_id: uuid.UUID, entry_id: uuid.UUID) -> MemoryEntry:
    async with SessionLocal() as session:
        await _locked_state(session, user_id)
        row = await _entry(session, user_id, entry_id)
        await session.delete(row)
        await _release_snapshots(session, user_id)
        await session.commit()
        return row


async def approve_entry(user_id: uuid.UUID, entry_id: uuid.UUID, limit: int) -> MemoryEntry:
    async with SessionLocal() as session:
        await _locked_state(session, user_id)
        row = await _entry(session, user_id, entry_id)
        if row.status == "active":
            return row
        others = [entry.content for entry in await _active(session, user_id, row.kind)]
        _check_room(row.kind, others, row.content, limit)
        row.status = "active"
        row.updated_at = datetime.now(UTC)
        await session.commit()
        return row


# --- the memory a chat begins with -----------------------------------------------------------


async def stored_snapshot(user_id: uuid.UUID, conversation_id: uuid.UUID) -> str | None:
    async with SessionLocal() as session:
        row = await session.get(ChatConversation, conversation_id)
        if row is None or row.user_id != user_id:
            return None
        return row.memory_snapshot


async def freeze_snapshot(user_id: uuid.UUID, conversation_id: uuid.UUID, snapshot: str) -> str:
    """Keep the first snapshot taken for a chat. A second writer gets the first one back."""
    async with SessionLocal() as session:
        await session.execute(
            update(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.user_id == user_id,
                ChatConversation.memory_snapshot.is_(None),
            )
            .values(memory_snapshot=snapshot)
        )
        await session.commit()
        row = await session.get(ChatConversation, conversation_id)
        return (row.memory_snapshot if row is not None else None) or ""


# --- review and history ----------------------------------------------------------------------


@dataclass(frozen=True)
class UserMessage:
    id: uuid.UUID
    conversation_id: uuid.UUID
    content: str
    created_at: datetime
    preceding_answer: str | None


async def messages_since(user_id: uuid.UUID, since: datetime, limit: int) -> list[UserMessage]:
    """The person's own messages sent after `since`, oldest first, with the answer each followed."""
    async with SessionLocal() as session:
        result = await session.execute(
            select(ChatMessage)
            .where(
                ChatMessage.user_id == user_id,
                ChatMessage.role == "user",
                ChatMessage.created_at > since,
            )
            .order_by(ChatMessage.created_at)
            .limit(limit)
        )
        messages = list(result.scalars().all())
        found: list[UserMessage] = []
        for message in messages:
            previous = await session.execute(
                select(ChatMessage.content)
                .where(
                    ChatMessage.conversation_id == message.conversation_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.created_at < message.created_at,
                )
                .order_by(ChatMessage.created_at.desc())
                .limit(1)
            )
            found.append(
                UserMessage(
                    message.id,
                    message.conversation_id,
                    message.content,
                    message.created_at,
                    previous.scalar_one_or_none(),
                )
            )
        return found


async def count_messages_since(user_id: uuid.UUID, since: datetime) -> int:
    async with SessionLocal() as session:
        result = await session.execute(
            select(func.count())
            .select_from(ChatMessage)
            .where(
                ChatMessage.user_id == user_id,
                ChatMessage.role == "user",
                ChatMessage.created_at > since,
            )
        )
        return int(result.scalar_one())


@dataclass(frozen=True)
class HistoryHit:
    message_id: uuid.UUID
    conversation_id: uuid.UUID
    document_id: uuid.UUID | None
    space: str | None
    title: str
    role: str
    snippet: str
    created_at: datetime


_HISTORY = text(
    """
    SELECT m.id, m.conversation_id, c.document_id, c.space, c.title, m.role, m.created_at,
           ts_headline('simple', m.content, q.query,
                       'MaxWords=40, MinWords=15, StartSel=«, StopSel=»') AS snippet
    FROM app.chat_messages AS m
    JOIN app.chat_conversations AS c ON c.id = m.conversation_id
    CROSS JOIN websearch_to_tsquery('simple', :query) AS q(query)
    WHERE m.user_id = :user_id
      AND c.user_id = :user_id
      AND to_tsvector('simple', m.content) @@ q.query
    ORDER BY ts_rank(to_tsvector('simple', m.content), q.query) DESC, m.created_at DESC
    LIMIT :limit
    """
)


async def search_history(user_id: uuid.UUID, query: str, limit: int) -> list[HistoryHit]:
    """Full-text search over this person's own chats only. No model is involved."""
    async with SessionLocal() as session:
        result = await session.execute(
            _HISTORY, {"user_id": user_id, "query": query, "limit": limit}
        )
        return [
            HistoryHit(
                row.id,
                row.conversation_id,
                row.document_id,
                row.space,
                row.title,
                row.role,
                row.snippet,
                row.created_at,
            )
            for row in result
        ]
