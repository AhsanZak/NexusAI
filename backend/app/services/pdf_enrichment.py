"""Ollama enrichment of a stored PDF. Every item is model-written and checked against the text."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog

from app.ai.gateway import LLMCallError, complete
from app.core.config import Settings, get_settings
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.documents.pdf_store import ENRICHMENT, STRUCTURE, read_sidecar, write_sidecar
from app.documents.pdf_structure import headings, tables
from app.documents.vectors import chunk_text, cosine
from app.repositories.uploads import get_document

log = structlog.get_logger(__name__)

ENRICHMENT_FORMAT = 1
PART_CHARS = 6000
TABLE_ROWS = 30
CONTEXT_ITEMS = 6
_NUMBER = re.compile(r"\d[\d,.]*\d|\d")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_locks: dict[int, asyncio.Lock] = {}
_CHAT_POLL_SECONDS = 0.5
_chats_open = 0

_CLASSIFY = (
    "You describe one document. Reply with a single JSON object and nothing else, with the keys "
    "title, document_type, language, domain, purpose, reporting_period. Use only the text given. "
    "Use null for anything the text does not state."
)
_SECTION = (
    "You read one part of a document. Reply with a single JSON object and nothing else, with the "
    'keys "summary" (two to four sentences), "glossary" (a list of {"term","definition"} for '
    'terms the text defines or uses in a special way), "key_facts" (a list of {"fact","page"} '
    'for dates, amounts, names, obligations and other concrete facts), and "relationships" '
    '(a list of {"subject","relation","object","page"}). Use only the text given. Copy numbers '
    "exactly. The page of an item is the number in the nearest 'Page N' label above it."
)
_TABLE = (
    "You explain one table from a document. Reply with a single JSON object and nothing else, "
    'with the key "explanation": two to four sentences on what the table shows and what its '
    "columns mean. Use only the table given. Copy numbers exactly."
)


class EnrichmentError(Exception):
    """One enrichment call failed or returned something that is not usable."""


@dataclass(frozen=True)
class EnrichmentContext:
    text: str
    used: int
    total: int
    note: str | None


def _lock() -> asyncio.Lock:
    return _locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())


def _now() -> str:
    return datetime.now(UTC).isoformat()


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def enrich_document(
    document_id: uuid.UUID,
    storage_name: str,
    settings: Settings | None = None,
) -> None:
    """Classify the document, then read it part by part. Progress is saved after every call."""
    active = (settings or get_settings()).model_copy(update={"llm_timeout_seconds": 180})
    structure = read_sidecar(storage_name, STRUCTURE)
    document = await get_document(document_id)
    if structure is None or document is None:
        return
    text = document.extracted_text
    plan = _plan(structure)
    state = _fresh(active, text, structure, len(plan["parts"]) + len(plan["tables"]) + 1)
    write_sidecar(storage_name, ENRICHMENT, state)
    try:
        async with _lock():
            await _classify(state, document.filename, structure, text, active)
            write_sidecar(storage_name, ENRICHMENT, state)
            for section in plan["sections"]:
                await _read_section(state, section, plan["parts"], active, storage_name)
            for table in plan["tables"]:
                await _explain_table(state, table, active)
                write_sidecar(storage_name, ENRICHMENT, state)
        await _index(state, active)
        state["status"] = "partial" if state["errors"] else "ready"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("pdf_enrichment_failed", document_id=str(document_id))
        state["status"] = "failed"
        state["errors"].append({"item": "enrichment", "error": f"{type(exc).__name__}: {exc}"})
    state["finished_at"] = _now()
    state["progress"]["stage"] = "done"
    write_sidecar(storage_name, ENRICHMENT, state)


def _fresh(settings: Settings, text: str, structure: dict[str, Any], total: int) -> dict[str, Any]:
    pages = structure["pages"]
    return {
        "format": ENRICHMENT_FORMAT,
        "status": "running",
        "model": settings.chat_model,
        "provenance": "llm_inferred",
        "started_at": _now(),
        "finished_at": None,
        "text_hash": text_hash(text),
        "source_complete": all(page["status"] == "ready" for page in pages),
        "progress": {"done": 0, "total": total, "stage": "classification"},
        "classification": None,
        "sections": [],
        "glossary": [],
        "key_facts": [],
        "relationships": [],
        "tables": [],
        "errors": [],
        "dropped": {"glossary": 0, "key_facts": 0, "relationships": 0},
        "index": {"status": "pending", "items": 0, "error": None},
        "items": [],
    }


def _step(state: dict[str, Any], stage: str) -> None:
    state["progress"]["done"] += 1
    state["progress"]["stage"] = stage


def _plan(structure: dict[str, Any]) -> dict[str, Any]:
    from app.documents.extract import markdown_table

    units: list[dict[str, Any]] = []
    for page in structure["pages"]:
        for block in page["blocks"]:
            kind = block["type"]
            if kind == "heading":
                units.append({"page": page["page"], "heading": block, "text": block["text"]})
            elif kind == "table":
                units.append({"page": page["page"], "text": markdown_table(block["table"]["rows"])})
            elif kind in {"paragraph", "caption", "formula", "footnote"} and block["text"].strip():
                units.append({"page": page["page"], "text": block["text"]})
    level = _split_level(headings(structure))
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    if level is None:
        groups = [("Document", units)] if units else []
    else:
        for unit in units:
            heading = unit.get("heading")
            if heading is not None and heading["level"] <= level:
                groups.append((heading["text"], []))
            elif not groups:
                groups.append(("Opening", []))
            groups[-1][1].append(unit)
    sections: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for index, (title, members) in enumerate(groups, start=1):
        identifier = f"s{index}"
        pieces = _parts(members)
        sections.append(
            {
                "id": identifier,
                "title": title,
                "parts": [len(parts) + n for n in range(len(pieces))],
            }
        )
        parts.extend({"section": identifier, "title": title, **piece} for piece in pieces)
    table_items = [
        {**table, "markdown": markdown_table(table["rows"][: TABLE_ROWS + 1])}
        for table in tables(structure)
        if table["rows"]
    ]
    return {"sections": sections, "parts": parts, "tables": table_items}


def _split_level(found: list[dict[str, Any]]) -> int | None:
    for level in range(1, 5):
        if sum(1 for item in found if item["level"] == level) >= 2:
            return level
    return None


def _parts(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    size = 0
    pieces: list[dict[str, Any]] = []
    for unit in units:
        if len(unit["text"]) > PART_CHARS:
            pieces.extend(
                {"page": unit["page"], "text": piece}
                for piece in chunk_text(unit["text"], size=PART_CHARS, table_limit=PART_CHARS)
            )
        else:
            pieces.append(unit)
    for unit in pieces:
        if current and size + len(unit["text"]) > PART_CHARS:
            parts.append(_part(current))
            current, size = [], 0
        current.append(unit)
        size += len(unit["text"]) + 2
    if current:
        parts.append(_part(current))
    return parts


def _part(units: list[dict[str, Any]]) -> dict[str, Any]:
    lines: list[str] = []
    page = None
    for unit in units:
        if unit["page"] != page:
            page = unit["page"]
            lines.append(f"## Page {page}")
        lines.append(unit["text"])
    pages = [unit["page"] for unit in units]
    return {"pages": [min(pages), max(pages)], "text": "\n\n".join(lines)}


async def _classify(
    state: dict[str, Any],
    filename: str,
    structure: dict[str, Any],
    text: str,
    settings: Settings,
) -> None:
    outline = [item["title"] for item in structure["bookmarks"]] or [
        item["text"] for item in headings(structure)
    ]
    body = (
        f"File name: {filename}\n"
        f"PDF properties: {json.dumps(structure['metadata'], ensure_ascii=False)}\n"
        f"Outline: {json.dumps(outline[:60], ensure_ascii=False)}\n\n"
        f"Start of the document:\n{text[:3000]}"
    )
    try:
        reply = await _ask(_CLASSIFY, body, settings)
        state["classification"] = {
            key: _short(reply.get(key), 300)
            for key in (
                "title",
                "document_type",
                "language",
                "domain",
                "purpose",
                "reporting_period",
            )
        }
    except EnrichmentError as exc:
        state["errors"].append({"item": "classification", "error": str(exc)})
    _step(state, "sections")


async def _read_section(
    state: dict[str, Any],
    section: dict[str, Any],
    parts: list[dict[str, Any]],
    settings: Settings,
    storage_name: str,
) -> None:
    record: dict[str, Any] = {"id": section["id"], "title": section["title"], "parts": []}
    state["sections"].append(record)
    for index in section["parts"]:
        part = parts[index]
        entry: dict[str, Any] = {
            "pages": part["pages"],
            "summary": None,
            "status": "ready",
            "error": None,
        }
        try:
            reply = await _ask(
                _SECTION,
                f"Section: {part['title']}\n\n{part['text']}",
                settings,
            )
            entry["summary"] = _required(reply.get("summary"), "summary")
            _collect(state, reply, part)
        except EnrichmentError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            label = f"section {section['id']} pages {part['pages'][0]}-{part['pages'][1]}"
            state["errors"].append({"item": label, "error": str(exc)})
        record["parts"].append(entry)
        _step(state, "sections")
        write_sidecar(storage_name, ENRICHMENT, state)


def _collect(state: dict[str, Any], reply: dict[str, Any], part: dict[str, Any]) -> None:
    source = part["text"].lower()
    known = _numbers(part["text"])
    low, high = part["pages"]
    for item in _items(reply.get("glossary")):
        term, meaning = _short(item.get("term"), 120), _short(item.get("definition"), 500)
        if term and meaning and term.lower() in source:
            state["glossary"].append({"term": term, "definition": meaning, "page": low})
        else:
            state["dropped"]["glossary"] += 1
    for item in _items(reply.get("key_facts")):
        fact, page = _short(item.get("fact"), 400), _page(item.get("page"), low, high)
        if fact and page is not None:
            state["key_facts"].append(
                {"fact": fact, "page": page, "grounded": _numbers(fact) <= known}
            )
        else:
            state["dropped"]["key_facts"] += 1
    for item in _items(reply.get("relationships")):
        subject, relation = _short(item.get("subject"), 160), _short(item.get("relation"), 160)
        target, page = _short(item.get("object"), 160), _page(item.get("page"), low, high)
        if (
            subject
            and relation
            and target
            and page is not None
            and subject.lower() in source
            and target.lower() in source
        ):
            state["relationships"].append(
                {"subject": subject, "relation": relation, "object": target, "page": page}
            )
        else:
            state["dropped"]["relationships"] += 1


async def _explain_table(state: dict[str, Any], table: dict[str, Any], settings: Settings) -> None:
    total = len(table["rows"])
    shown = min(total, TABLE_ROWS + 1)
    entry: dict[str, Any] = {
        "id": table["id"],
        "page": table["page"],
        "explanation": None,
        "rows_total": total,
        "rows_shown": shown,
        "grounded": False,
    }
    try:
        reply = await _ask(
            _TABLE,
            f"Table on page {table['page']} ({shown} of {total} rows shown):\n{table['markdown']}",
            settings,
        )
        entry["explanation"] = _required(reply.get("explanation"), "explanation")
        entry["grounded"] = _numbers(entry["explanation"]) <= _numbers(table["markdown"])
    except EnrichmentError as exc:
        state["errors"].append({"item": f"table {table['id']}", "error": str(exc)})
    state["tables"].append(entry)
    _step(state, "tables")


@contextlib.asynccontextmanager
async def chat_in_progress() -> AsyncIterator[None]:
    """Mark a question as being answered. Enrichment waits instead of sharing the GPU with it."""
    global _chats_open
    _chats_open += 1
    try:
        yield
    finally:
        _chats_open -= 1


async def _wait_for_chat() -> None:
    while _chats_open:
        await asyncio.sleep(_CHAT_POLL_SECONDS)


async def _ask(system: str, body: str, settings: Settings) -> dict[str, Any]:
    await _wait_for_chat()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": body}]
    try:
        trace = await complete(messages, source="pdf-enrichment", settings=settings, temperature=0)
    except LLMCallError as exc:
        raise EnrichmentError(f"The model call failed: {exc}") from exc
    if trace.status != "success" or not trace.response_text:
        raise EnrichmentError(trace.error_message or "The model returned no text.")
    return _json_object(trace.response_text)


def _json_object(text: str) -> dict[str, Any]:
    cleaned = _THINK.sub("", text)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise EnrichmentError("The model reply did not contain a JSON object.")
    try:
        loaded = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise EnrichmentError("The model reply was not valid JSON.") from exc
    if not isinstance(loaded, dict):
        raise EnrichmentError("The model reply was not a JSON object.")
    return loaded


def _short(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:limit] or None


def _required(value: Any, name: str) -> str:
    cleaned = _short(value, 1200)
    if cleaned is None:
        raise EnrichmentError(f"The model reply had no {name}.")
    return cleaned


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _page(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if low <= number <= high else None


def _numbers(text: str) -> set[str]:
    return {token.replace(",", "").rstrip(".") for token in _NUMBER.findall(text)}


async def _index(state: dict[str, Any], settings: Settings) -> None:
    """Embed the notes that passed the checks so chat can find them by meaning."""
    items = _searchable(state)
    state["items"] = items
    if not items:
        state["index"] = {"status": "ready", "items": 0, "error": None}
        return
    try:
        vectors = await embed_texts(
            [item["text"] for item in items],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError as exc:
        state["items"] = []
        state["index"] = {"status": "failed", "items": 0, "error": str(exc)}
        state["errors"].append({"item": "index", "error": str(exc)})
        return
    for item, vector in zip(items, vectors, strict=True):
        item["vector"] = vector
    state["index"] = {"status": "ready", "items": len(items), "error": None}


def _searchable(state: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    def add(kind: str, page: int | None, text: str) -> None:
        items.append({"id": f"{kind}-{len(items) + 1}", "kind": kind, "page": page, "text": text})

    for section in state["sections"]:
        for part in section["parts"]:
            if part["summary"]:
                low, high = part["pages"]
                span = f"page {low}" if low == high else f"pages {low}-{high}"
                add("summary", low, f"Summary of {section['title']} ({span}): {part['summary']}")
    for entry in state["glossary"]:
        add("glossary", entry["page"], f"{entry['term']}: {entry['definition']}")
    for fact in state["key_facts"]:
        if fact["grounded"]:
            add("fact", fact["page"], f"{fact['fact']} (page {fact['page']})")
    for link in state["relationships"]:
        add(
            "relationship",
            link["page"],
            f"{link['subject']} {link['relation']} {link['object']} (page {link['page']})",
        )
    for table in state["tables"]:
        if table["explanation"] and table["grounded"]:
            add("table", table["page"], f"Table on page {table['page']}: {table['explanation']}")
    return items


async def context_for(
    storage_name: str,
    question: str,
    current_text: str,
    settings: Settings,
) -> EnrichmentContext:
    """Notes to send with a question. They are marked as model-written."""
    state = read_sidecar(storage_name, ENRICHMENT)
    if state is None or state.get("status") not in {"ready", "partial"}:
        return EnrichmentContext("", 0, 0, None)
    if state.get("text_hash") != text_hash(current_text):
        return EnrichmentContext("", 0, 0, "The enrichment is out of date, so it was not used.")
    items = state.get("items") or []
    lines = [
        "Notes about this document, written by a language model from its text. "
        "Check them against the excerpts and trust the excerpts when they differ."
    ]
    described = _describe(state.get("classification"))
    if described:
        lines.append(f"Document: {described}")
    note: str | None = None
    used = 0
    if items:
        try:
            query = (
                await embed_texts(
                    [question],
                    base_url=settings.ollama_base_url,
                    model=settings.ollama_embed_model,
                )
            )[0]
        except EmbeddingError as exc:
            note = f"The notes could not be searched ({exc})."
        else:
            scored = sorted(
                ((cosine(query, item["vector"]), item) for item in items), key=lambda pair: -pair[0]
            )
            chosen = [item for score, item in scored[:CONTEXT_ITEMS] if score > 0]
            lines.extend(f"- ({item['kind']}) {item['text']}" for item in chosen)
            used = len(chosen)
    if not described and used == 0:
        return EnrichmentContext("", 0, len(items), note)
    return EnrichmentContext("\n".join(lines), used, len(items), note)


def _describe(classification: dict[str, Any] | None) -> str:
    if not classification:
        return ""
    parts = [
        str(classification[key])
        for key in ("title", "document_type", "domain", "reporting_period")
        if classification.get(key)
    ]
    if classification.get("purpose"):
        parts.append(f"purpose: {classification['purpose']}")
    return "; ".join(parts)
