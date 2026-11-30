"""Open a stored workbook for the workspace pages without a second upload path."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from app.ai.gateway import LLMCallError, complete
from app.core.config import get_settings
from app.documents.excel_book import read_workbook
from app.documents.excel_workspace import (
    describe_workbook,
    index_page,
    page_rows,
    validate_workbook,
)
from app.models.upload import UploadedDocument
from app.repositories.excel_knowledge import chunk_inventory, ensure_knowledge
from app.repositories.uploads import get_document
from app.repositories.users import get_by_id
from app.services.library import _upload_dir


class WorkspaceNotFound(Exception):
    """The document is missing or it is not a stored workbook."""


async def load_workbook(document_id: uuid.UUID) -> tuple[UploadedDocument, Any, dict[str, Any]]:
    document = await get_document(document_id)
    if document is None:
        raise WorkspaceNotFound(str(document_id))
    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        raise WorkspaceNotFound(document.filename)
    data = path.read_bytes()
    book = read_workbook(document.filename, data)
    space = await ensure_knowledge(document, data)
    if space is None:
        raise WorkspaceNotFound(document.filename)
    return document, book, space


async def overview(document_id: uuid.UUID) -> dict[str, Any]:
    document, book, space = await load_workbook(document_id)
    path = _upload_dir() / Path(document.storage_name).name
    chunks = await chunk_inventory(document.id)
    report = validate_workbook(book, space["manifest"], chunks)
    owner = await get_by_id(document.owner_id)
    sheets = space["manifest"].get("sheets", [])
    enriched = dict(space)
    enriched.update(
        {
            "file_bytes": path.stat().st_size,
            "uploaded_at": document.created_at.isoformat(),
            "uploaded_by": owner.display_name if owner else "",
            "embedding_model": document.embedding_kind,
            "chunk_count": report["chunks_generated"],
            "embedded_count": report["chunks_embedded"],
            "persisted_count": report["chunks_persisted"],
            "column_count": report["columns_in_file"],
            "processing_status": report["status"],
            "warnings": report["warnings"],
            "sheet_count": len(sheets),
        }
    )
    return enriched


async def sheet_page(document_id: uuid.UUID, sheet: str, **filters: Any) -> dict[str, Any]:
    _document, book, _space = await load_workbook(document_id)
    found = page_rows(book, sheet, **filters)
    if not found:
        raise WorkspaceNotFound(sheet)
    return found


async def analysis(document_id: uuid.UUID, interpret: bool) -> dict[str, Any]:
    _document, book, space = await load_workbook(document_id)
    facts = describe_workbook(book)
    narrative = ""
    if interpret:
        narrative = await _interpret(facts, space["filename"])
    return {
        "version_number": space["version_number"],
        "facts": facts,
        "relationships": space["relationships"],
        "narrative": narrative,
    }


async def vector_index(document_id: uuid.UUID, page: int, page_size: int) -> dict[str, Any]:
    document, book, space = await load_workbook(document_id)
    chunks = await chunk_inventory(document.id)
    report = validate_workbook(book, space["manifest"], chunks)
    body = index_page(chunks, page=page, page_size=page_size)
    body["embedding_model"] = document.embedding_kind or get_settings().ollama_embed_model
    body["version_number"] = space["version_number"]
    body["generated"] = report["chunks_generated"]
    body["persisted"] = report["chunks_persisted"]
    body["embedded"] = report["chunks_embedded"]
    body["pending"] = report["chunks_pending"]
    body["failed"] = report["chunks_failed"]
    body["missing_regions"] = report["missing_regions"]
    body["status"] = report["status"]
    return body


async def validation(document_id: uuid.UUID) -> dict[str, Any]:
    document, book, space = await load_workbook(document_id)
    chunks = await chunk_inventory(document.id)
    report = validate_workbook(book, space["manifest"], chunks)
    report["embedding_model"] = document.embedding_kind
    report["version_number"] = space["version_number"]
    return report


async def _interpret(facts: list[dict[str, Any]], filename: str) -> str:
    lines = [
        f"{item.get('sheet')}.{item.get('column')}: {item.get('kind')} {item.get('detail', '')}".strip()  # noqa: E501
        for item in facts[:80]
    ]
    messages = [
        {
            "role": "system",
            "content": (
                "Interpret these calculated workbook facts. "
                "Use only the numbers and categories in the facts. "
                "Name the worksheet and column for every claim. "
                "Do not invent a business domain that the facts do not show."
            ),
        },
        {"role": "user", "content": f"Workbook {filename}\n" + "\n".join(lines)},
    ]
    try:
        trace = await complete(messages, source="excel-workspace", temperature=0)
    except LLMCallError as exc:
        return exc.trace.error_message or "The workbook facts could not be interpreted."
    return trace.response_text or ""
