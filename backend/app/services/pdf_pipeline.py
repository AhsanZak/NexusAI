"""After a PDF is stored: read its scanned pages, refresh its text and index, then enrich it."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog

from app.core.config import Settings, get_settings
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.documents.pdf_ocr import OcrPage, OcrUnavailable, run_ocr
from app.documents.pdf_store import ENRICHMENT, STRUCTURE, read_sidecar, read_upload, write_sidecar
from app.documents.pdf_structure import (
    apply_ocr_page,
    fail_ocr_page,
    headings,
    pending_pages,
    render_text,
    summarize,
    tables,
)
from app.documents.vectors import EMBEDDING_KIND, chunk_text
from app.models.upload import UploadedDocument
from app.repositories.uploads import get_document, replace_chunks, update_document_text
from app.services.pdf_enrichment import enrich_document, text_hash

log = structlog.get_logger(__name__)

ProfileRefresh = Callable[[UploadedDocument, bytes, str], None]
_jobs: dict[tuple[uuid.UUID, str], asyncio.Task[None]] = {}
_locks: dict[int, asyncio.Lock] = {}
_PREVIEW_ROWS = 6


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _ocr_lock() -> asyncio.Lock:
    return _locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())


def is_running(document_id: uuid.UUID) -> bool:
    return any(key[0] == document_id and not task.done() for key, task in list(_jobs.items()))


def start(
    document: UploadedDocument,
    refresh_profile: ProfileRefresh | None = None,
    settings: Settings | None = None,
    *,
    enrich_only: bool = False,
) -> bool:
    """Run the pipeline in the background. False means a job for this document is already live."""
    if is_running(document.id):
        return False
    active = settings or get_settings()
    kind = "enrichment" if enrich_only else "pipeline"
    task = asyncio.create_task(
        _run(document.id, document.storage_name, active, refresh_profile, enrich_only)
    )
    key = (document.id, kind)
    _jobs[key] = task
    task.add_done_callback(lambda finished: _forget(key, finished))
    return True


def cancel(document_id: uuid.UUID) -> None:
    for key, task in list(_jobs.items()):
        if key[0] == document_id:
            task.cancel()


def _forget(key: tuple[uuid.UUID, str], finished: asyncio.Task[None]) -> None:
    if _jobs.get(key) is finished:
        del _jobs[key]


async def _run(
    document_id: uuid.UUID,
    storage_name: str,
    settings: Settings,
    refresh_profile: ProfileRefresh | None,
    enrich_only: bool,
) -> None:
    try:
        if not enrich_only:
            await process_pages(document_id, storage_name, settings, refresh_profile)
        if settings.pdf_enrichment_enabled or enrich_only:
            await enrich_document(document_id, storage_name, settings)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("pdf_pipeline_failed", document_id=str(document_id))
        structure = read_sidecar(storage_name, STRUCTURE)
        if structure is not None and structure["ocr"]["status"] == "running":
            structure["ocr"].update(
                status="failed", error=f"{type(exc).__name__}: {exc}", finished_at=_now()
            )
            write_sidecar(storage_name, STRUCTURE, structure)


async def process_pages(
    document_id: uuid.UUID,
    storage_name: str,
    settings: Settings,
    refresh_profile: ProfileRefresh | None = None,
) -> None:
    """OCR every pending scanned page, then rebuild the stored text and its chunks."""
    structure = read_sidecar(storage_name, STRUCTURE)
    data = read_upload(storage_name)
    if structure is None or data is None:
        return
    pages = pending_pages(structure)
    if not pages:
        if structure["index"]["status"] == "failed":
            # Every page is read but the embedding step failed. Without this a failed index
            # could never be retried, because there is nothing left to OCR.
            await _reindex(document_id, structure, settings, refresh_profile, data)
            write_sidecar(storage_name, STRUCTURE, structure)
        return
    ocr = structure["ocr"]
    ocr.update(
        engine=settings.pdf_ocr_engine,
        status="running",
        error=None,
        started_at=_now(),
        finished_at=None,
    )
    write_sidecar(storage_name, STRUCTURE, structure)

    async def handle(result: OcrPage) -> None:
        if result.blocks is None:
            fail_ocr_page(structure, result.number, result.error or "OCR failed.")
        else:
            apply_ocr_page(
                structure, result.number, result.blocks, settings.pdf_ocr_engine, result.seconds
            )
            if result.note:
                _page(structure, result.number)["warnings"].append(result.note)
            if not result.blocks:
                _page(structure, result.number)["warnings"].append(
                    "OCR found no text on this scanned page."
                )
        write_sidecar(storage_name, STRUCTURE, structure)

    async with _ocr_lock():
        try:
            await run_ocr(data, pages, settings, handle)
        except OcrUnavailable as exc:
            ocr["error"] = str(exc)
            for number in pages:
                fail_ocr_page(structure, number, str(exc))
    remaining = [page for page in structure["pages"] if page["route"] == "ocr"]
    read = sum(page["status"] == "ready" for page in remaining)
    ocr["status"] = "done" if read == len(remaining) else "partial" if read else "failed"
    ocr["finished_at"] = _now()
    await _reindex(document_id, structure, settings, refresh_profile, data)
    write_sidecar(storage_name, STRUCTURE, structure)


def _page(structure: dict[str, Any], number: int) -> dict[str, Any]:
    return next(page for page in structure["pages"] if page["page"] == number)


async def _reindex(
    document_id: uuid.UUID,
    structure: dict[str, Any],
    settings: Settings,
    refresh_profile: ProfileRefresh | None,
    data: bytes,
) -> None:
    text = render_text(structure)
    engines = sorted(
        {
            page["source"]
            for page in structure["pages"]
            if page["route"] == "ocr" and page["status"] == "ready"
        }
    )
    await update_document_text(document_id, text, "+".join(["pymupdf", *engines]))
    pieces = chunk_text(text)
    try:
        vectors = await embed_texts(
            pieces, base_url=settings.ollama_base_url, model=settings.ollama_embed_model
        )
    except EmbeddingError as exc:
        structure["index"] = {"status": "failed", "chunks": 0, "embedded": 0, "error": str(exc)}
    else:
        await replace_chunks(
            document_id,
            EMBEDDING_KIND,
            [
                (index, piece, vector)
                for index, (piece, vector) in enumerate(zip(pieces, vectors, strict=True))
            ],
            settings.ollama_embed_model,
        )
        structure["index"] = {
            "status": "ready",
            "chunks": len(pieces),
            "embedded": len(vectors),
            "error": None,
        }
    if refresh_profile is not None:
        document = await get_document(document_id)
        if document is not None:
            refresh_profile(document, data, text)


def view(document: UploadedDocument) -> dict[str, Any] | None:
    """What the screen shows for a PDF. The full text stays in the document itself."""
    structure = read_sidecar(document.storage_name, STRUCTURE)
    if structure is None:
        return None
    live = is_running(document.id)
    ocr = dict(structure["ocr"])
    if ocr["status"] == "running" and not live:
        ocr["status"] = "interrupted"
    summary = summarize(structure)
    enrichment = _enrichment_view(document, live)
    index = structure["index"]
    return {
        "document_id": document.id,
        "filename": document.filename,
        "summary": summary,
        "ocr": ocr,
        "index": index,
        "complete": bool(
            summary["complete"] and index["status"] == "ready" and ocr["status"] in {"none", "done"}
        ),
        "running": live,
        "metadata": structure["metadata"],
        "bookmarks": structure["bookmarks"],
        "pages": [_page_view(page) for page in structure["pages"]],
        "headings": headings(structure),
        "tables": [
            {
                "id": item["id"],
                "page": item["page"],
                "source": item["source"],
                "rows": len(item["rows"]),
                "columns": max((len(row) for row in item["rows"]), default=0),
                "preview": item["rows"][:_PREVIEW_ROWS],
            }
            for item in tables(structure)
        ],
        "images": [
            {
                "page": page["page"],
                "id": block["id"],
                **(block["image"] or {}),
                "bbox": block["bbox"],
            }
            for page in structure["pages"]
            for block in page["blocks"]
            if block["type"] == "image"
        ],
        "enrichment": enrichment,
    }


def _page_view(page: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "page",
        "width",
        "height",
        "rotation",
        "kind",
        "route",
        "quality",
        "characters",
        "images",
        "image_dpi",
        "source",
        "status",
        "error",
        "notes",
        "warnings",
    )
    return {key: page.get(key) for key in keys} | {
        "tables": sum(block["type"] == "table" for block in page["blocks"]),
        "blocks": len(page["blocks"]),
    }


def _enrichment_view(document: UploadedDocument, live: bool) -> dict[str, Any] | None:
    state = read_sidecar(document.storage_name, ENRICHMENT)
    if state is None:
        return None
    shown = {key: value for key, value in state.items() if key not in {"items", "text_hash"}}
    if state["status"] == "running" and not live:
        shown["status"] = "interrupted"
    shown["stale"] = state.get("text_hash") != text_hash(document.extracted_text)
    return shown
