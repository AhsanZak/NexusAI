"""Notes the workbook owner wrote, indexed with the embedding model and chosen for each question.

A note holds a calculation, a definition or background that the worksheets do not state. Every
note is embedded when it is saved. All notes go to the calculation engine while they fit in the
prompt budget. A larger set is ranked by closeness to the question, and the answer's steps say
how many notes were left out and why.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.core.config import get_settings
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.repositories.excel_knowledge import (
    add_note,
    change_note,
    knowledge_for,
    notes_for,
    save_note_vectors,
)
from app.services.chat_memory import cosine

log = structlog.get_logger(__name__)

NOTE_CHARS = 6000
MAX_NOTES = 200
KIND_LABELS = {
    "formula": "Calculation",
    "definition": "Definition",
    "context": "Context",
    "metadata": "Metadata",
}


class UnknownSheet(Exception):
    """The note names a worksheet that is not in this workbook."""


class TooManyNotes(Exception):
    """The workbook already holds the most notes it can index."""


@dataclass
class NoteSelection:
    used: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    unindexed_left_out: int = 0
    unmatched_left_out: int = 0
    ranked: bool = False

    @property
    def left_out(self) -> int:
        return self.unindexed_left_out + self.unmatched_left_out

    def lines(self) -> list[str]:
        return [note_line(note) for note in self.used]


def note_line(note: dict[str, Any]) -> str:
    scope = f" (worksheet {note['sheet']})" if note.get("sheet") else ""
    label = KIND_LABELS.get(note["kind"], note["kind"])
    return f"[{label}] {note['title']}{scope}: {note['body']}"


def _index_text(title: str, body: str, sheet: str, kind: str) -> str:
    scope = f"Worksheet: {sheet}\n" if sheet else ""
    return f"{KIND_LABELS.get(kind, kind)}: {title}\n{scope}{body}"


async def embed_note(
    title: str, body: str, sheet: str, kind: str
) -> tuple[list[float] | None, str | None]:
    """The note's vector and the model that made it, or None when the server cannot be reached."""
    settings = get_settings()
    try:
        vectors = await embed_texts(
            [_index_text(title, body, sheet, kind)],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError as exc:
        log.warning("excel_note_not_indexed", error=str(exc))
        return None, None
    return vectors[0], settings.ollama_embed_model


async def check_sheet(document_id: uuid.UUID, sheet: str) -> None:
    if not sheet:
        return
    space = await knowledge_for(document_id)
    names = {item["name"] for item in (space or {}).get("manifest", {}).get("sheets", [])}
    if sheet not in names:
        raise UnknownSheet(sheet)


async def check_capacity(document_id: uuid.UUID) -> None:
    if len(await notes_for(document_id) or []) >= MAX_NOTES:
        raise TooManyNotes(str(MAX_NOTES))


async def create_note(
    document_id: uuid.UUID, kind: str, title: str, body: str, sheet: str, actor: str
) -> dict[str, Any] | None:
    await check_sheet(document_id, sheet)
    await check_capacity(document_id)
    vector, model = await embed_note(title, body, sheet, kind)
    return await add_note(document_id, kind, title, body, sheet, actor, vector, model)


async def update_note(
    document_id: uuid.UUID, note_id: uuid.UUID, changes: dict[str, str | None]
) -> dict[str, Any] | None:
    """Apply the changes, and index the note again because its text may have changed."""
    notes = await notes_for(document_id) or []
    current = next((note for note in notes if note["id"] == str(note_id)), None)
    if current is None:
        return None
    merged = {name: current[name] for name in ("kind", "title", "body", "sheet")}
    merged.update({name: value for name, value in changes.items() if value is not None})
    if merged["sheet"] != current["sheet"]:
        await check_sheet(document_id, merged["sheet"])
    vector, model = await embed_note(
        merged["title"], merged["body"], merged["sheet"], merged["kind"]
    )
    return await change_note(document_id, note_id, merged, vector, model)


async def reindex(document_id: uuid.UUID) -> dict[str, int]:
    """Embed every note that has no vector. Returns how many were indexed and how many failed."""
    settings = get_settings()
    notes = await notes_for(document_id) or []
    pending = [note for note in notes if not note["indexed"]]
    if not pending:
        return {"indexed": 0, "failed": 0}
    try:
        vectors = await embed_texts(
            [_index_text(n["title"], n["body"], n["sheet"], n["kind"]) for n in pending],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError as exc:
        log.warning("excel_note_reindex_failed", error=str(exc))
        return {"indexed": 0, "failed": len(pending)}
    await save_note_vectors(
        document_id,
        {uuid.UUID(note["id"]): vector for note, vector in zip(pending, vectors, strict=True)},
        settings.ollama_embed_model,
    )
    return {"indexed": len(pending), "failed": 0}


async def select_notes(document_id: uuid.UUID, question: str) -> NoteSelection:
    """Every note that fits the budget, or the closest ones to the question when too many."""
    notes = await notes_for(document_id, vectors=True) or []
    selection = NoteSelection(total=len(notes))
    if sum(len(note_line(note)) for note in notes) <= NOTE_CHARS:
        selection.used = notes
        return selection
    settings = get_settings()
    selection.ranked = True
    indexed = [note for note in notes if note.get("embedding")]
    selection.unindexed_left_out = len(notes) - len(indexed)
    try:
        query = (
            await embed_texts(
                [question],
                base_url=settings.ollama_base_url,
                model=settings.ollama_embed_model,
            )
        )[0]
        ordered = sorted(indexed, key=lambda note: cosine(query, note["embedding"]), reverse=True)
    except EmbeddingError as exc:
        log.warning("excel_note_ranking_unavailable", error=str(exc))
        selection.ranked = False
        ordered = sorted(indexed, key=lambda note: note["updated_at"], reverse=True)
    spent = 0
    for note in ordered:
        size = len(note_line(note))
        if spent + size > NOTE_CHARS:
            continue
        selection.used.append(note)
        spent += size
    selection.unmatched_left_out = len(indexed) - len(selection.used)
    return selection
