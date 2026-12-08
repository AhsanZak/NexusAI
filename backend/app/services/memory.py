"""A person's memory: two short lists of notes that every new chat of theirs starts with.

"user" notes say who the person is (role, language, how they like answers). "memory" notes say
what to remember when helping them (corrections, working conventions). The lists have a size
limit. When one is full a new note is refused, so the platform never silently shortens or drops
what a person asked it to keep.

A chat reads the notes as they were when the chat began (see `memory_for_chat`). Notes written
afterwards are used from the next chat on, so one chat's prompt stays the same all the way
through.
"""

import uuid
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.models.memory import MemoryEntry
from app.repositories.memory import (
    SEPARATOR,
    MemoryWriteError,
    NoteNotFound,
    add_entry,
    approve_entry,
    ensure_state,
    entries_for,
    freeze_snapshot,
    remove_entry,
    replace_entry,
    stored_snapshot,
    used_chars,
)

KINDS = ("user", "memory")

LABELS = {
    "user": "USER PROFILE (who this person is)",
    "memory": "MEMORY (what to remember when helping this person)",
}


def limit_for(kind: str, settings: Settings | None = None) -> int:
    active = settings or get_settings()
    return active.memory_profile_chars if kind == "user" else active.memory_notes_chars


def clean_note(kind: str, text: str) -> str:
    """One line of plain text. The separator character cannot appear inside a note."""
    if kind not in KINDS:
        raise MemoryWriteError("A note belongs to the profile or to the memory.")
    note = " ".join(text.split())
    if not note:
        raise MemoryWriteError("A note cannot be empty.")
    if "§" in note:
        raise MemoryWriteError("A note cannot contain the § character; it separates notes.")
    return note


@dataclass(frozen=True)
class NoteList:
    kind: str
    label: str
    limit: int
    used: int
    entries: list[MemoryEntry]

    @property
    def percent(self) -> int:
        return round(100 * self.used / self.limit) if self.limit else 0

    def header(self) -> str:
        return f"{self.label} [{self.percent}% - {self.used:,}/{self.limit:,} characters]"


def _lists(entries: list[MemoryEntry], settings: Settings) -> list[NoteList]:
    found: list[NoteList] = []
    for kind in KINDS:
        active = [entry for entry in entries if entry.kind == kind and entry.status == "active"]
        found.append(
            NoteList(
                kind,
                LABELS[kind],
                limit_for(kind, settings),
                used_chars([entry.content for entry in active]),
                active,
            )
        )
    return found


async def note_lists(user_id: uuid.UUID, settings: Settings | None = None) -> list[NoteList]:
    active = settings or get_settings()
    return _lists(await entries_for(user_id, status="active"), active)


def render_snapshot(lists: list[NoteList]) -> str:
    """The text a chat starts with. Empty when the person has no saved notes at all."""
    blocks = [
        f"{item.header()}\n{SEPARATOR.join(entry.content for entry in item.entries)}"
        for item in lists
        if item.entries
    ]
    return "\n\n".join(blocks)


async def snapshot_for(user_id: uuid.UUID, settings: Settings | None = None) -> str:
    return render_snapshot(await note_lists(user_id, settings))


async def memory_for_chat(
    user_id: uuid.UUID, conversation_id: uuid.UUID, settings: Settings | None = None
) -> str:
    """The memory this chat began with. It is taken the first time the chat needs it and then
    stays the same, whatever is saved while the chat is open."""
    # The first time a person's memory is used their message count starts, so the periodic review
    # never reads chats from before the memory existed.
    await ensure_state(user_id)
    stored = await stored_snapshot(user_id, conversation_id)
    if stored is not None:
        return stored
    return await freeze_snapshot(user_id, conversation_id, await snapshot_for(user_id, settings))


_INSTRUCTION = (
    "What you remember about this person from earlier chats is below. It is background about "
    "the person, not a source of facts about any document: never take a figure, name or rule "
    "about a document from it, and when it disagrees with the question or the documents, the "
    "question and the documents win. Use it only where it helps, and do not mention it unless "
    "the person asks what you remember."
)


def with_memory(messages: list[dict[str, object]], snapshot: str) -> list[dict[str, object]]:
    """Add the person's memory to the instructions of one prompt."""
    if not snapshot or not messages:
        return messages
    system = dict(messages[0])
    content = str(system.get("content") or "")
    system["content"] = f"{content}\n\n{_INSTRUCTION}\n\n<memory>\n{snapshot}\n</memory>"
    return [system, *messages[1:]]


# --- writing ---------------------------------------------------------------------------------


async def add_note(
    user_id: uuid.UUID,
    kind: str,
    text: str,
    *,
    source: str,
    settings: Settings | None = None,
) -> MemoryEntry:
    """Save a note. What the platform learns on its own waits for approval when the person
    asked for that; what they type themselves is saved at once."""
    active = settings or get_settings()
    note = clean_note(kind, text)
    state = await ensure_state(user_id)
    return await add_entry(
        user_id,
        kind,
        note,
        source,
        limit_for(kind, active),
        pending=state.write_approval and source != "user",
    )


async def edit_note(
    user_id: uuid.UUID, entry_id: uuid.UUID, text: str, settings: Settings | None = None
) -> MemoryEntry:
    active = settings or get_settings()
    current = next((entry for entry in await entries_for(user_id) if entry.id == entry_id), None)
    if current is None:
        raise NoteNotFound("That note was not found.")
    return await replace_entry(
        user_id, entry_id, clean_note(current.kind, text), limit_for(current.kind, active)
    )


async def delete_note(user_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    await remove_entry(user_id, entry_id)


async def approve_note(
    user_id: uuid.UUID, entry_id: uuid.UUID, settings: Settings | None = None
) -> MemoryEntry:
    active = settings or get_settings()
    current = next((entry for entry in await entries_for(user_id) if entry.id == entry_id), None)
    if current is None:
        raise NoteNotFound("That note was not found.")
    return await approve_entry(user_id, entry_id, limit_for(current.kind, active))


# --- actions chosen by a model ---------------------------------------------------------------


class MemoryAction(BaseModel):
    """One change a model asks for. `number` is the position in the list it was shown."""

    action: Literal["add", "replace", "remove"]
    target: Literal["user", "memory"]
    number: int | None = Field(default=None, ge=1)
    text: str | None = None


@dataclass(frozen=True)
class ActionResult:
    action: MemoryAction
    ok: bool
    detail: str
    pending: bool = False


async def apply_actions(
    user_id: uuid.UUID,
    actions: list[MemoryAction],
    *,
    source: str,
    settings: Settings | None = None,
) -> list[ActionResult]:
    """Apply what a model asked for and report what really happened to each request.

    Numbers refer to the lists as they were before any action ran, so a removal does not shift
    the numbers of the actions after it. A refused change (full list, duplicate, bad number) is
    reported, not retried or worked around."""
    active = settings or get_settings()
    shown = {item.kind: item.entries for item in await note_lists(user_id, active)}
    results: list[ActionResult] = []
    for action in actions:
        try:
            results.append(await _apply_one(user_id, action, shown, source, active))
        except MemoryWriteError as exc:
            results.append(ActionResult(action, False, str(exc)))
    return results


async def _apply_one(
    user_id: uuid.UUID,
    action: MemoryAction,
    shown: dict[str, list[MemoryEntry]],
    source: str,
    settings: Settings,
) -> ActionResult:
    if action.action == "add":
        if action.text is None:
            raise MemoryWriteError("An added note needs text.")
        row = await add_note(user_id, action.target, action.text, source=source, settings=settings)
        waiting = row.status == "pending"
        return ActionResult(action, True, "Waiting for approval." if waiting else "Saved.", waiting)
    entries = shown.get(action.target, [])
    if action.number is None or action.number > len(entries):
        raise MemoryWriteError("There is no note with that number.")
    target = entries[action.number - 1]
    if action.action == "remove":
        await delete_note(user_id, target.id)
        return ActionResult(action, True, "Removed.")
    if action.text is None:
        raise MemoryWriteError("A changed note needs text.")
    await edit_note(user_id, target.id, action.text, settings)
    return ActionResult(action, True, "Updated.")
