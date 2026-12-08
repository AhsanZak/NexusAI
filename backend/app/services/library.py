"""Save an upload, retrieve its chunks, and chat through the Ollama GPU server."""

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import structlog

from app.ai.gateway import LLMCallError, complete
from app.authz.client import OpenFGAClient
from app.authz.demo import DOCUMENT_RELATIONS, InvalidGrant, member_subject
from app.core.config import Settings, get_settings
from app.documents import pdf_images
from app.documents.excel_book import read_workbook, select_excel_chunks
from app.documents.excel_chat import (
    MEMORY_TURNS,
    WorkbookAnswer,
    ask_workbook,
    describe_tables,
)
from app.documents.extract import ExtractedDocument, extract_upload
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.documents.pdf_store import (
    STRUCTURE,
    read_sidecar,
    read_upload,
    upload_dir,
    write_sidecar,
)
from app.documents.translate import (
    LANGUAGES,
    TranslationError,
    TranslationUnavailable,
    chat_language,
    translate_passages,
)
from app.documents.vectors import EMBEDDING_KIND, chunk_text, rank_chunks, term_vector
from app.intent import UserIntent, apply_intent, classify_intent
from app.intent.classify import intent_by_name
from app.knowledge import infer_space, require_file
from app.models.access_grant import AccessGrant
from app.models.upload import DocumentChunk, UploadedDocument
from app.models.user import User
from app.repositories.grants import delete_grant, insert_grant, list_grants, list_users_by_id
from app.repositories.uploads import (
    chunks_for,
    count_chunks,
    delete_document,
    get_document,
    insert_chunks,
    insert_document,
    list_documents,
    replace_chunks,
    search_chunks,
)
from app.repositories.users import get_by_id
from app.schemas.library import (
    DocumentAccess,
    ExcelIngestion,
    LibraryAskResponse,
    LibraryDocument,
    LibraryExcerpt,
    LibraryPicture,
)
from app.services import pdf_enrichment, pdf_pipeline
from app.services.access import create_permission, delete_permission, update_permission
from app.services.answer_steps import StepLog
from app.services.chat_context import append_prior
from app.services.excel_notes import NoteSelection, select_notes
from app.services.memory import with_memory
from app.services.memory_review import remember

log = structlog.get_logger(__name__)

ANALYTICS_INTENT = UserIntent(
    "analytics",
    "Structured analytics",
    "Explain the calculated figures. Do not copy excerpt rows or recalculate them.",
    True,
)

_FULL_TEXT_CHARS = 12000
# Pictures taken from one page when the pages come from the closest passages, not from the user.
_PICTURES_PER_PAGE = 2
_IMAGE_BYTES = 8 * 1024 * 1024
_EMBEDDING = EMBEDDING_KIND
_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
}


class DocumentAccessError(Exception):
    """This account is not allowed to read the uploaded document."""


class DocumentNotFound(Exception):
    """No uploaded document has this id."""


class DocumentOwnerError(Exception):
    """Only the account that uploaded the file can delete it."""


def upload_object(document_id: uuid.UUID) -> str:
    return f"document:upload-{document_id}"


def can_view(user: User, document: UploadedDocument, granted_user_ids: set[uuid.UUID]) -> bool:
    """The owner and a super admin can read it. Another member needs an admin grant."""
    if user.role == "super_admin" or user.id == document.owner_id:
        return True
    return user.id in granted_user_ids


def max_upload_bytes() -> int:
    return get_settings().max_upload_mb * 1024 * 1024


async def save_upload(
    owner: User,
    filename: str,
    media_type: str,
    data: bytes,
    client: OpenFGAClient,
    space: str | None = None,
) -> UploadedDocument:
    safe_name = Path(filename).name.strip() or "upload.txt"
    space_id = require_file(space, safe_name).id if space else infer_space(safe_name)
    # Reading a large file takes minutes of CPU. Off the event loop, other requests keep running.
    extracted = await asyncio.to_thread(_extract_for_space, space_id, safe_name, data)
    pieces = chunk_text(extracted.text)
    settings = get_settings()
    vectors = await embed_texts(
        pieces,
        base_url=settings.ollama_base_url,
        model=settings.ollama_embed_model,
    )
    suffix = Path(safe_name).suffix.lower()
    storage_name = f"{uuid.uuid4().hex}{suffix}"
    folder = _upload_dir()
    (folder / storage_name).write_bytes(data)
    document = await insert_document(
        owner.id,
        safe_name,
        media_type or "application/octet-stream",
        storage_name,
        extracted.text,
        extracted.extractor,
        _EMBEDDING,
        space_id,
    )
    try:
        await insert_chunks(
            document.id,
            [
                (index, content, vector)
                for index, (content, vector) in enumerate(zip(pieces, vectors, strict=True))
            ],
            settings.ollama_embed_model,
        )
        if _is_excel(safe_name):
            _write_excel_report(
                storage_name, extracted.report, embedded=len(vectors), stored=len(pieces)
            )
        elif _is_pdf(safe_name) and extracted.report is not None:
            extracted.report["index"] = {
                "status": "ready",
                "chunks": len(pieces),
                "embedded": len(vectors),
                "error": None,
            }
            write_sidecar(storage_name, STRUCTURE, extracted.report)
        if space_id == "excel":
            from app.repositories.excel_knowledge import store_knowledge

            await store_knowledge(document, data)
        _store_intelligence(document, data, extracted.text)
        await create_permission(
            client,
            "member",
            owner.id,
            "viewer",
            upload_object(document.id),
        )
    except Exception:
        await delete_document(document.id)
        _remove_stored_files(storage_name)
        raise
    if _is_pdf(safe_name) and extracted.report is not None:
        process_pdf(document)
    return document


def process_pdf(document: UploadedDocument, *, enrich_only: bool = False) -> bool:
    """Read the unread scanned pages and enrich the document. False when a job is already live."""
    return pdf_pipeline.start(document, _store_intelligence, enrich_only=enrich_only)


def pdf_overview(document: UploadedDocument) -> dict[str, Any] | None:
    return pdf_pipeline.view(document)


async def documents_for(user: User, space: str | None = None) -> list[LibraryDocument]:
    documents = await list_documents()
    grants = await list_grants()
    users = await list_users_by_id()
    client = await _checker_for(user, documents, grants, space)
    if client is not None:
        grants = await _synced_grants(client)
    visible: list[LibraryDocument] = []
    for document in documents:
        if space is not None and document.space != space:
            continue
        if not await _may_read(user, document, grants, client):
            continue
        owner = users.get(document.owner_id)
        shared = user.id != document.owner_id and user.role != "super_admin"
        visible.append(_library_document(document, owner, shared))
    return visible


async def all_documents() -> list[LibraryDocument]:
    documents = await list_documents()
    users = await list_users_by_id()
    return [
        _library_document(document, users.get(document.owner_id), shared=False)
        for document in documents
    ]


async def access_list(document_id: uuid.UUID) -> list[DocumentAccess]:
    document = await get_document(document_id)
    if document is None:
        raise DocumentNotFound(str(document_id))
    users = await list_users_by_id()
    rows: list[DocumentAccess] = []
    owner = users.get(document.owner_id)
    if owner is not None:
        rows.append(
            DocumentAccess(
                user_id=owner.id,
                display_name=owner.display_name,
                email=owner.email,
                owner=True,
                relation="viewer",
            )
        )
    for grant in await list_grants():
        owner_or_other = grant.user_id in {None, document.owner_id}
        if grant.object_id != upload_object(document_id) or owner_or_other:
            continue
        member = users.get(grant.user_id) if grant.user_id else None
        if member is None:
            continue
        rows.append(
            DocumentAccess(
                user_id=member.id,
                display_name=member.display_name,
                email=member.email,
                owner=False,
                relation=grant.relation,
            )
        )
    return rows


async def share_document(
    document_id: uuid.UUID,
    member_id: uuid.UUID,
    client: OpenFGAClient,
    relation: str = "viewer",
) -> None:
    """Write one OpenFGA relation for this member. A later grant replaces it."""
    if relation not in DOCUMENT_RELATIONS:
        raise InvalidGrant("An uploaded document uses viewer, analyst, or auditor")
    document = await get_document(document_id)
    member = await get_by_id(member_id)
    if document is None or member is None:
        raise DocumentNotFound(str(document_id))
    if member.id == document.owner_id:
        return
    target = upload_object(document.id)
    subject = member_subject(member.id)
    existing = [
        grant
        for grant in await list_grants()
        if grant.object_id == target and grant.subject == subject
    ]
    if not existing:
        await create_permission(client, "member", member.id, relation, target)
        return
    if existing[0].relation != relation:
        await update_permission(client, existing[0].id, relation)
    for extra in existing[1:]:
        await delete_permission(client, extra.id)


async def unshare_document(
    document_id: uuid.UUID,
    member_id: uuid.UUID,
    client: OpenFGAClient,
) -> None:
    target = upload_object(document_id)
    subject = member_subject(member_id)
    for grant in await list_grants():
        if grant.object_id == target and grant.subject == subject:
            await delete_permission(client, grant.id)
            return
    raise DocumentNotFound(str(document_id))


async def delete_upload(user: User, document_id: uuid.UUID, client: OpenFGAClient) -> None:
    """Remove an owned file, its grants, and every chat about that file."""
    document = await get_document(document_id)
    if document is None:
        raise DocumentNotFound(str(document_id))
    if document.owner_id != user.id:
        raise DocumentOwnerError(document.filename)
    target = upload_object(document.id)
    grants = [grant for grant in await list_grants() if grant.object_id == target]
    removed = [await delete_grant(grant.id) for grant in grants]
    try:
        await client.prepare()
        await client.delete_tuples(
            [(grant.subject, grant.relation, grant.object_id) for grant in removed]
        )
        storage_name = await delete_document(document.id)
    except Exception:
        for grant in removed:
            await insert_grant(grant.subject, grant.user_id, grant.relation, grant.object_id)
        raise
    pdf_pipeline.cancel(document_id)
    if storage_name:
        _remove_stored_files(storage_name)


async def _excel_unready(document: UploadedDocument) -> str | None:
    """Why this workbook cannot be asked about yet, or None when every passage is stored.

    Upload reads, chunks, embeds and profiles the whole workbook before the file is listed.
    A workbook whose passages were embedded or stored only in part is not opened for chat.
    """
    report = _read_excel_report(document.storage_name)
    if report is None:
        return None
    if report.embedded != report.stored:
        return (
            f"This workbook was only partly prepared: {report.embedded} of {report.stored} "
            "passages were embedded. Upload it again before asking about it."
        )
    stored = await count_chunks(document.id)
    if stored != report.stored:
        return (
            f"This workbook was only partly prepared: {stored} of {report.stored} passages "
            "are stored. Upload it again before asking about it."
        )
    return None


_PROSE_INTENTS = {"summary", "access", "clarify", "translate"}
_WORKBOOK_SECONDS = 600


def _excel_reply(
    document: UploadedDocument,
    conversation_id: uuid.UUID | None,
    intent: UserIntent,
    status: str,
    answer: str,
    error_message: str | None = None,
    steps: list[dict[str, Any]] | None = None,
) -> LibraryAskResponse:
    return LibraryAskResponse(
        conversation_id=conversation_id or document.id,
        document_id=document.id,
        intent=intent.name,
        intent_label=intent.label,
        filename=document.filename,
        status=status,
        answer=answer,
        error_message=error_message,
        excerpts=[],
        steps=steps or [],
    )


def _notes_detail(selection: NoteSelection) -> str:
    noun = "note" if selection.total == 1 else "notes"
    detail = f"{len(selection.used)} of {selection.total} {noun} sent."
    if selection.unindexed_left_out:
        detail += f" {selection.unindexed_left_out} left out because they are not indexed."
    if selection.unmatched_left_out:
        how = "closest to the question" if selection.ranked else "newest"
        detail += f" The {how} notes were chosen; {selection.unmatched_left_out} did not fit."
    return detail


async def _excel_answer(
    document: UploadedDocument,
    question: str,
    prior: list[dict[str, str]] | None,
    chat: Settings,
    conversation_id: uuid.UUID | None,
    trail: StepLog,
) -> LibraryAskResponse:
    from app.repositories.excel_knowledge import ensure_knowledge, record_execution

    path = _upload_dir() / Path(document.storage_name).name
    try:
        data = path.read_bytes()
        book = read_workbook(document.filename, data)
    except Exception as exc:
        log.warning(
            "excel_chat_unreadable", document_id=str(document.id), error_type=type(exc).__name__
        )
        trail.add("The stored workbook could not be opened", status="failed")
        return _excel_reply(
            document,
            conversation_id,
            ANALYTICS_INTENT,
            "error",
            "I couldn't open the stored copy of this workbook. "
            "Please upload it again and ask me once more.",
            "The stored workbook could not be opened.",
            trail.steps,
        )
    readable = [sheet for sheet in book.sheets if sheet.error is None and not sheet.frame.empty]
    trail.add(
        "Workbook opened",
        f"{len(readable)} of {len(book.sheets)} worksheets read, "
        f"{sum(len(sheet.frame) for sheet in readable):,} rows, from the stored file.",
    )
    space = await ensure_knowledge(document, data)
    rules = [
        f"{item['sheet']}.{item['column_name']}: {item['statement']}"
        for item in (space or {}).get("rules", [])
        if item["confirmation_status"] == "confirmed"
    ]
    selection = await select_notes(document.id, question)
    trail.add(
        "Rules and notes applied",
        f"{len(rules)} confirmed rule{'s' if len(rules) != 1 else ''}. {_notes_detail(selection)}",
    )
    if prior:
        sent = len(prior[-MEMORY_TURNS:])
        trail.add(
            "Earlier turns of this chat",
            f"{sent} earlier message{'s' if sent != 1 else ''} sent.",
        )
    trail.add(
        "Calculation started",
        f"PandasAI writes the code with {chat.ollama_chat_model} on Ollama "
        "and runs it over the worksheets.",
    )
    started = time.monotonic()
    try:
        found = await asyncio.wait_for(
            asyncio.to_thread(
                ask_workbook,
                book,
                question,
                prior,
                base_url=chat.ollama_base_url,
                model=chat.ollama_chat_model,
                timeout=chat.llm_timeout_seconds,
                rules=rules,
                notes=selection.lines(),
                on_step=trail.from_thread,
            ),
            _WORKBOOK_SECONDS,
        )
    except TimeoutError:
        found = WorkbookAnswer(False, error="The calculation took too long.")
    elapsed = int((time.monotonic() - started) * 1000)
    used = {
        sheet: rows
        for sheet, rows in found.sheets.items()
        if re.search(rf"\b{re.escape(found.tables[sheet])}\b", found.code)
    } or found.sheets
    log.info(
        "excel_chat",
        document_id=str(document.id),
        workbook=document.filename,
        engine="pandasai",
        ok=found.ok,
        kind=found.kind,
        sheets=used,
        unread=found.unread,
        result_rows=found.rows,
        error=found.error,
    )
    if space is not None:
        await record_execution(
            document.id,
            conversation_id,
            question,
            {"method": "pandasai", "code": found.code, "tables": found.tables},
            {"sheets": used, "unread": found.unread, "error": found.error, "kind": found.kind},
            "ok" if found.ok else "failed",
        )
    if not found.ok:
        trail.add("Calculation failed", found.error or "", status="failed", duration_ms=elapsed)
        message = (
            "I couldn't calculate this from the workbook. Name the worksheet and the columns "
            "you mean, or rephrase the question, and I will run it again over every row."
        )
        return _excel_reply(
            document, conversation_id, ANALYTICS_INTENT, "error", message, message, trail.steps
        )
    result = (
        f"A table of {found.rows:,} row{'s' if found.rows != 1 else ''}."
        if found.kind == "table"
        else f"{'Text' if found.kind == 'string' else 'The figure'} {found.text}."
    )
    trail.add("Result checked", result, duration_ms=elapsed)
    body = await _excel_text(question, found, chat)
    trail.add(
        "Answer written",
        "Every row of the result is shown."
        if found.kind == "table"
        else "The figure is copied exactly from the result.",
    )
    read = ", ".join(f"{sheet} ({rows:,} rows)" for sheet, rows in used.items())
    footer = f"Read in full: {read}."
    if found.unread:
        footer += f" Could not be read: {', '.join(found.unread)}."
    return _excel_reply(
        document,
        conversation_id,
        ANALYTICS_INTENT,
        "success",
        f"{body}\n\n{footer}",
        steps=trail.steps,
    )


async def _excel_text(question: str, found: WorkbookAnswer, chat: Settings) -> str:
    if found.kind == "table":
        if found.rows == 0:
            return "No row in the workbook matches this question."
        return f"{found.rows:,} row{'s' if found.rows != 1 else ''} match.\n\n{found.table}"
    if found.kind == "string":
        return found.text
    messages = [
        {
            "role": "system",
            "content": (
                "A calculation over the whole workbook is finished. Answer the question in one "
                f"or two plain sentences. The result is {found.text}. Copy that figure exactly, "
                "add no other figure, and do not show reasoning.\n\nThe calculation:\n"
                f"{found.code}"
            ),
        },
        {"role": "user", "content": question},
    ]
    try:
        trace = await complete(messages, source="document-chat", settings=chat, temperature=0)
    except LLMCallError as exc:
        trace = exc.trace
    said = (trace.response_text or "").strip()
    if trace.status == "success" and found.text in said:
        return said
    return f"The result is {found.text}."


def calculation_tables(document: UploadedDocument, settings: Settings) -> dict[str, Any]:
    """The tables the calculation engine reads for this stored workbook."""
    path = _upload_dir() / Path(document.storage_name).name
    book = read_workbook(document.filename, path.read_bytes())
    tables, unread = describe_tables(book)
    return {
        "engine": "PandasAI",
        "model": settings.ollama_chat_model,
        "tables": tables,
        "unread": unread,
    }


def _remove_stored_files(storage_name: str) -> None:
    folder = _upload_dir()
    (folder / Path(storage_name).name).unlink(missing_ok=True)
    (folder / f"{Path(storage_name).name}.excel.json").unlink(missing_ok=True)
    (folder / f"{Path(storage_name).name}.intelligence.json").unlink(missing_ok=True)
    (folder / f"{Path(storage_name).name}.structure.json").unlink(missing_ok=True)
    (folder / f"{Path(storage_name).name}.enrichment.json").unlink(missing_ok=True)


async def ensure_can_view(user: User, document_id: uuid.UUID) -> None:
    document = await get_document(document_id)
    if document is None:
        raise DocumentNotFound(str(document_id))
    if user.role == "super_admin" or user.id == document.owner_id:
        return
    from app.authz.client import get_openfga_client

    client = get_openfga_client()
    grants = await _synced_grants(client)
    if not await allowed_by_openfga(user, document, grants, client):
        raise DocumentAccessError(document.filename)


async def _in_chat_language(
    excerpts: list[LibraryExcerpt], target: str, settings: Settings, trail: StepLog
) -> list[LibraryExcerpt]:
    """The passages as the prompt gets them, translated into the language being chatted in.

    Only the prompt changes. The excerpts the person sees and the stored text stay as extracted.
    """
    model = settings.ollama_translation_model.strip()
    if not model or not excerpts:
        return excerpts
    try:
        results = await translate_passages(
            [item.content for item in excerpts],
            target,
            base_url=settings.ollama_base_url,
            model=model,
            timeout=180,
        )
    except (TranslationError, TranslationUnavailable) as exc:
        trail.add(
            "Translation failed",
            f"{exc} The model was given the passages in their own language.",
            status="failed",
        )
        return excerpts
    changed = sum(result.translated for result in results)
    tables = sum(result.tables for result in results)
    if changed or tables:
        sources = sorted(
            {LANGUAGES.get(code, code) for result in results for code in result.source}
        )
        detail = (
            f"{changed} of {sum(result.paragraphs for result in results)} paragraphs "
            f"translated from {' and '.join(sources) or 'another language'} to "
            f"{LANGUAGES[target]} with {model} in {sum(r.seconds for r in results):.0f} s. "
            "The original text is unchanged."
        )
        if tables:
            detail += f" {tables} table(s) were kept in their own language."
        trail.add("Passages translated", detail)
    return [
        LibraryExcerpt(chunk_index=item.chunk_index, content=result.text)
        for item, result in zip(excerpts, results, strict=True)
    ]


async def ask_document(
    user: User,
    document_id: uuid.UUID,
    question: str,
    chat_settings: Settings | None = None,
    prior: list[dict[str, str]] | None = None,
    conversation_id: uuid.UUID | None = None,
    intent: UserIntent | None = None,
    trail: StepLog | None = None,
    memory: str = "",
) -> LibraryAskResponse:
    # A question is answered first: background enrichment waits for the GPU until it is done.
    async with pdf_enrichment.chat_in_progress():
        return await _answer_document(
            user,
            document_id,
            question,
            chat_settings,
            prior,
            conversation_id,
            intent,
            trail,
            memory,
        )


async def _answer_document(
    user: User,
    document_id: uuid.UUID,
    question: str,
    chat_settings: Settings | None,
    prior: list[dict[str, str]] | None,
    conversation_id: uuid.UUID | None,
    intent: UserIntent | None,
    trail: StepLog | None,
    memory: str = "",
) -> LibraryAskResponse:
    trail = trail or StepLog()
    await ensure_can_view(user, document_id)
    document = await get_document(document_id)
    if document is None:
        raise DocumentNotFound(str(document_id))
    retrieval = get_settings()
    intent = intent or classify_intent(question, prior)
    if intent.name == "images" and not _is_pdf(document.filename):
        # Only a PDF has pictures to read. For any other file the question keeps the reading it
        # had before there was a pictures intent.
        older = classify_intent(question, prior, pictures=False)
        intent = older if older.needs_documents else intent_by_name("lookup") or older
    chat = (chat_settings or retrieval).model_copy(update={"llm_timeout_seconds": 180})
    if intent.name == "remember":
        return await _remember_reply(user, document, question, prior, chat, conversation_id, trail)
    engine = (
        "PandasAI calculation over every row"
        if _is_excel(document.filename)
        and intent.needs_documents
        and intent.name not in _PROSE_INTENTS
        else "passage search"
        if intent.needs_documents
        else "a direct answer"
    )
    trail.add("Question understood", f"Treated as: {intent.label}. Answered by {engine}.")
    if _is_excel(document.filename):
        unready = await _excel_unready(document)
        if unready is not None:
            trail.add("The workbook is not fully prepared", unready, status="failed")
            return _excel_reply(
                document, conversation_id, intent, "error", unready, unready, trail.steps
            )
        if intent.needs_documents and intent.name not in _PROSE_INTENTS:
            return await _excel_answer(document, question, prior, chat, conversation_id, trail)
    shown: list[LibraryPicture] = []
    if intent.needs_documents:
        stored = await _current_chunks(document, retrieval)
        excel = _is_excel(document.filename)
        if excel and any(chunk.content.startswith("[[excel]]") for chunk in stored):
            ranked = select_excel_chunks(
                question,
                [chunk.content for chunk in stored],
                prior,
            )
        else:
            ranked = await _rank(question, document, stored, retrieval)
        excerpts = _excerpts_for(document, stored, ranked, excel=excel)
        trail.add(
            "Passages found",
            f"{len(excerpts)} of {len(stored)} stored passages sent to the model.",
        )
        context = _profile_context(document, question)
        answer_language = chat_language(question, prior)
        context += f"\n\nWrite the answer in {LANGUAGES[answer_language]}."
        if not excel and intent.name != "images":
            # A pictures question is answered from the pictures. The passages only say where they
            # are, so they are not worth a translation pass.
            excerpts_for_prompt = await _in_chat_language(
                excerpts, answer_language, retrieval, trail
            )
        else:
            excerpts_for_prompt = excerpts
        if _is_pdf(document.filename):
            context += await _pdf_context(document, question, retrieval, trail)
        if intent.name == "images":
            by_index = {chunk.chunk_index: chunk.content for chunk in stored}
            shown, picture_context = await _picture_context(
                document,
                question,
                [by_index[index] for index in ranked if index in by_index],
                answer_language,
                retrieval,
                trail,
            )
            context += picture_context
        if excel:
            selection = await select_notes(document.id, question)
            if selection.used:
                context += "\n\nNotes from the workbook owner:\n" + "\n".join(selection.lines())
            trail.add("Notes applied", _notes_detail(selection))
        prepared = append_prior(
            _messages(
                document,
                excerpts_for_prompt,
                question,
                context,
            ),
            prior or [],
        )
    else:
        excerpts = []
        prepared = append_prior(
            [
                {
                    "role": "system",
                    "content": (
                        "Answer the user's question directly. "
                        "Do not search the uploaded document and do not say it is missing "
                        "the answer. "
                        "Use earlier turns in this chat when the question refers to them."
                    ),
                },
                {"role": "user", "content": question},
            ],
            prior or [],
        )
    messages = with_memory(apply_intent(prepared, intent), memory)
    if memory:
        trail.add("Memory applied", "Notes saved about this person were added to the prompt.")
    started = time.monotonic()
    try:
        trace = await complete(messages, source="document-chat", settings=chat, temperature=0)
    except LLMCallError as exc:
        trace = exc.trace
    trail.add(
        "Model answered" if trace.status == "success" else "The model call failed",
        f"{chat.ollama_chat_model} on Ollama.",
        status="done" if trace.status == "success" else "failed",
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return LibraryAskResponse(
        conversation_id=conversation_id or document.id,
        document_id=document.id,
        intent=intent.name,
        intent_label=intent.label,
        filename=document.filename,
        status=trace.status,
        answer=trace.response_text,
        error_message=trace.error_message,
        excerpts=excerpts,
        steps=trail.steps,
        images=shown,
    )


async def _remember_reply(
    user: User,
    document: UploadedDocument,
    question: str,
    prior: list[dict[str, str]] | None,
    chat: Settings,
    conversation_id: uuid.UUID | None,
    trail: StepLog,
) -> LibraryAskResponse:
    """Save what the person asked to be remembered. No document is searched."""
    saved = await remember(user.id, question, prior or [], chat)
    kept = sum(1 for item in saved.results if item.ok)
    trail.add(
        "Memory updated" if kept else "Nothing was saved to memory",
        f"{kept} of {len(saved.results)} requested changes were accepted.",
        status="done" if kept else "failed",
    )
    return _excel_reply(
        document,
        conversation_id,
        intent_by_name("remember") or ANALYTICS_INTENT,
        "success",
        saved.reply,
        None,
        trail.steps,
    )


async def _pdf_context(
    document: UploadedDocument, question: str, settings: Settings, trail: StepLog
) -> str:
    """Say which pages are unread, then add the model-written notes closest to the question."""
    structure = read_sidecar(document.storage_name, STRUCTURE)
    if structure is None:
        return ""
    parts: list[str] = []
    unread = [page["page"] for page in structure["pages"] if page["status"] != "ready"]
    if unread:
        listed = ", ".join(str(number) for number in unread)
        waiting = pdf_pipeline.is_running(document.id)
        trail.add(
            "Some pages have no text",
            f"Pages {listed} were not read{' yet' if waiting else ''}, "
            "so the answer may be incomplete.",
            status="failed",
        )
        parts.append(
            f"Pages {listed} of this PDF have no recognised text. If the answer may be on them, "
            "say that those pages were not read. Do not say the document lacks the answer."
        )
    found = await pdf_enrichment.context_for(
        document.storage_name, question, document.extracted_text, settings
    )
    if found.text:
        parts.append(found.text)
        trail.add(
            "Document notes applied",
            f"{found.used} of {found.total} notes sent. Model-written.",
        )
    elif found.note:
        trail.add("Document notes not used", found.note, status="failed")
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


async def _picture_context(
    document: UploadedDocument,
    question: str,
    closest: list[str],
    language: str,
    settings: Settings,
    trail: StepLog,
) -> tuple[list[LibraryPicture], str]:
    """Pick the pictures the question points to, crop and describe them, and say what happened.

    This runs only for a question that asks about pictures. The pages are the ones the question
    names, else the pages of the passages ranked closest to it (`closest`, best first, which are
    the same page-labelled passages the text answer uses), else the whole PDF. Pictures are taken
    page by page in that order, so the closest page comes first and no page fills every place."""
    structure = read_sidecar(document.storage_name, STRUCTURE)
    data = read_upload(document.storage_name)
    if structure is None or data is None:
        detail = "This PDF has no stored structure, so its pictures cannot be found."
        trail.add("Pictures not available", detail, status="failed")
        return [], f"\n\n{detail} Say that the pictures could not be read."
    every = pdf_images.pictures(structure)
    last_page = len(structure["pages"])
    named, missing = pdf_images.pages_asked(question, last_page)
    limit = settings.pdf_pictures_per_answer
    if named:
        pages, basis = named, "named in the question"
        candidates = pdf_images.spread(every, pages, len(every))
    else:
        pages = pdf_images.pages_with_pictures(closest)
        basis = "on the pages closest to the question" if pages else "spread over the whole PDF"
        if not pages:
            pages = sorted({p.page for p in every})
        candidates = pdf_images.spread(every, pages, _PICTURES_PER_PAGE)
    chosen = candidates[:limit]
    where = ", ".join(str(n) for n in sorted({p.page for p in chosen}))
    found = f"{len(chosen)} of {len(candidates)} pictures sent, from page {where or 'none'}"
    found += f" ({basis}; {len(every)} in the PDF)."
    if missing:
        found += (
            f" The PDF has {last_page} pages, so page {', '.join(map(str, missing))} is not in it."
        )
    trail.add("Pictures found", found, status="done" if chosen else "failed")
    if not chosen:
        return [], (
            f"\n\nThe PDF has {len(every)} pictures that are more than decoration"
            f"{' and none are on the pages asked about' if named else ''}. Say so plainly."
        )
    shown: list[LibraryPicture] = []
    lines: list[str] = []
    drawn_failures: list[str] = []
    described = 0
    stopped: str | None = None
    started = time.monotonic()
    model = settings.ollama_image_model.strip()
    for picture in chosen:
        try:
            png = await asyncio.to_thread(pdf_images.render, data, picture)
        except pdf_images.PictureError as exc:
            drawn_failures.append(str(exc))
            continue
        description: str | None = None
        if model and stopped is None:
            try:
                description = await pdf_images.describe(
                    png,
                    picture.nearby,
                    LANGUAGES[language],
                    base_url=settings.ollama_base_url,
                    model=model,
                    timeout=180,
                )
                described += 1
            except pdf_images.PictureDescriptionError as exc:
                stopped = str(exc)
        shown.append(
            LibraryPicture(
                page=picture.page,
                index=picture.index,
                width_px=picture.width_px,
                height_px=picture.height_px,
                description=description,
                nearby=picture.nearby,
            )
        )
        size = f"{picture.width_px}x{picture.height_px} px, " if picture.width_px else ""
        near = f"; printed near it: {picture.nearby}" if picture.nearby else ""
        number = sum(1 for item in shown if item.page == picture.page)
        lines.append(
            f"- Page {picture.page}, picture {number} ({size}shown to the user{near}): "
            f"{description or 'no description is available'}"
        )
    if drawn_failures:
        trail.add("Some pictures could not be drawn", " ".join(drawn_failures), status="failed")
    if not model:
        trail.add(
            "Pictures not described", "No vision model is set, so only the previews are shown."
        )
    elif stopped is not None:
        trail.add(
            "Picture descriptions failed",
            f"{described} of {len(shown)} described. {stopped}",
            status="failed",
        )
    else:
        trail.add(
            "Pictures described",
            f"{described} of {len(shown)} described with {model} in "
            f"{round(time.monotonic() - started)} s. Descriptions are model-written; "
            "the picture itself is shown beside each.",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    if not shown:
        return [], "\n\nThe pictures could not be drawn. Say so."
    header = (
        "Pictures of this PDF. Each description was written by a vision model from the picture "
        "alone, and the user is shown the picture:"
    )
    return shown, "\n\n" + header + "\n" + "\n".join(lines)


async def picture_png(document: UploadedDocument, page: int, index: int) -> bytes:
    """The picture as a PNG cut from the stored PDF. Raises DocumentNotFound when it is not one."""
    structure = read_sidecar(document.storage_name, STRUCTURE)
    data = read_upload(document.storage_name)
    found = next(
        (
            item
            for item in (pdf_images.pictures(structure) if structure else [])
            if item.page == page and item.index == index
        ),
        None,
    )
    if found is None or data is None:
        raise DocumentNotFound(f"{document.filename} page {page} picture {index}")
    return await asyncio.to_thread(pdf_images.render, data, found)


def _messages(
    document: UploadedDocument,
    excerpts: list[LibraryExcerpt],
    question: str,
    profile_context: str = "",
) -> list[dict[str, Any]]:
    body = "\n\n".join(f"Excerpt {item.chunk_index + 1}:\n{item.content}" for item in excerpts)
    system = (
        "The question asks about the uploaded document. "
        "Copy numbers, names, dates, and table cells exactly as written. "
        "When an image is attached, use it to correct text the excerpts missed. "
        "If several rows match, include each row. "
        "If the document does not contain the answer, say that. "
        "Do not invent rows, numbers, or names. "
        "A worksheet listed in the workbook summary is present even when one excerpt omits it.\n\n"
        f"Document: {document.filename}\n\n{body or 'None.'}"
    )
    if profile_context:
        system += f"\n\n{profile_context}"
    image = _image_part(document)
    user: Any = question if image is None else [{"type": "text", "text": question}, image]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def _current_chunks(document: UploadedDocument, settings: Settings) -> list[DocumentChunk]:
    stored = await chunks_for(document.id)
    fresh = chunk_text(document.extracted_text)
    made_by_this_model = all(
        chunk.embedding_model == settings.ollama_embed_model for chunk in stored
    )
    if (
        document.embedding_kind == _EMBEDDING
        and made_by_this_model
        and [chunk.content for chunk in stored] == fresh
    ):
        return stored
    if not fresh:
        return stored
    try:
        vectors = await embed_texts(
            fresh,
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError:
        return stored
    paired = enumerate(zip(fresh, vectors, strict=True))
    await replace_chunks(
        document.id,
        _EMBEDDING,
        [(index, content, vector) for index, (content, vector) in paired],
        settings.ollama_embed_model,
    )
    document.embedding_kind = _EMBEDDING
    return await chunks_for(document.id)


def _excerpts_for(
    document: UploadedDocument,
    stored: list[DocumentChunk],
    ranked: list[int],
    excel: bool = False,
) -> list[LibraryExcerpt]:
    """Short files are sent whole. Longer files send the closest matching chunks."""
    full = document.extracted_text.strip()
    if not excel and full and len(full) <= _FULL_TEXT_CHARS:
        return [LibraryExcerpt(chunk_index=0, content=full)]
    by_index = {chunk.chunk_index: chunk for chunk in stored}
    return [
        LibraryExcerpt(chunk_index=index, content=by_index[index].content)
        for index in ranked
        if index in by_index
    ]


async def _rank(
    question: str,
    document: UploadedDocument,
    stored: list[DocumentChunk],
    settings: Settings,
) -> list[int]:
    if document.embedding_kind != _EMBEDDING:
        # Older documents were indexed with a word-count vector made from the text itself, so
        # it is made again from the text here and the stored vectors are not read.
        rows = [(chunk.chunk_index, chunk.content, term_vector(chunk.content)) for chunk in stored]
        return rank_chunks(question, rows, limit=6)
    try:
        embedded = await embed_texts(
            [question],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError:
        return [chunk.chunk_index for chunk in stored][:6]
    hits = await search_chunks([document.id], embedded[0], settings.ollama_embed_model, limit=6)
    positive = [hit.chunk_index for hit in hits if hit.score > 0]
    if not hits:
        return []
    return positive or [hits[0].chunk_index]


async def allowed_by_openfga(
    user: User,
    document: UploadedDocument,
    grants: Sequence[AccessGrant],
    client: OpenFGAClient,
) -> bool:
    """Owner and super admin may read. Another member needs an allowed relation."""
    if user.role == "super_admin" or user.id == document.owner_id:
        return True
    subject = member_subject(user.id)
    target = upload_object(document.id)
    relations = [
        grant.relation
        for grant in grants
        if grant.object_id == target
        and grant.subject == subject
        and grant.relation in DOCUMENT_RELATIONS
    ]
    for relation in relations:
        if await client.check(subject, relation, target):
            return True
    return False


async def _may_read(
    user: User,
    document: UploadedDocument,
    grants: Sequence[AccessGrant],
    client: OpenFGAClient | None,
) -> bool:
    if user.role == "super_admin" or user.id == document.owner_id:
        return True
    if client is None:
        return False
    return await allowed_by_openfga(user, document, grants, client)


async def _checker_for(
    user: User,
    documents: Sequence[UploadedDocument],
    grants: Sequence[AccessGrant],
    space: str | None,
) -> OpenFGAClient | None:
    if user.role == "super_admin":
        return None
    for document in documents:
        if space is not None and document.space != space:
            continue
        if document.owner_id == user.id:
            continue
        if user.id in _granted_users(grants, document.id):
            from app.authz.client import get_openfga_client

            return get_openfga_client()
    return None


async def _synced_grants(client: OpenFGAClient) -> list[AccessGrant]:
    from app.services.access import sync_grants

    return await sync_grants(client)


def _granted_users(grants: Sequence[AccessGrant], document_id: uuid.UUID) -> set[uuid.UUID]:
    target = upload_object(document_id)
    return {
        grant.user_id for grant in grants if grant.object_id == target and grant.user_id is not None
    }


def _library_document(
    document: UploadedDocument,
    owner: User | None,
    shared: bool,
) -> LibraryDocument:
    excerpt = document.extracted_text.strip().replace("\n", " ")
    if len(excerpt) > 240:
        excerpt = excerpt[:240] + "…"
    return LibraryDocument(
        id=document.id,
        filename=document.filename,
        space=document.space,
        media_type=document.media_type,
        extractor=document.extractor,
        embedding_kind=document.embedding_kind,
        owner_id=document.owner_id,
        owner_name=owner.display_name if owner else "Unknown",
        owner_email=owner.email if owner else "",
        shared=shared,
        excerpt=excerpt,
        created_at=document.created_at,
        ingestion=_read_excel_report(document.storage_name),
        intelligence_status=_intelligence_status(document.storage_name),
    )


def _extract_for_space(space_id: str, filename: str, data: bytes) -> ExtractedDocument:
    if space_id == "video":
        return ExtractedDocument(
            f"Video file {filename}. The frames were not read, so use only this file name.",
            "stored",
        )
    return extract_upload(filename, data)


def _image_part(document: UploadedDocument) -> dict[str, Any] | None:
    media = _IMAGE_TYPES.get(Path(document.filename).suffix.lower())
    if media is None:
        return None
    path = _upload_dir() / document.storage_name
    if not path.is_file() or path.stat().st_size > _IMAGE_BYTES:
        return None
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{encoded}"}}


def _is_excel(filename: str) -> bool:
    return Path(filename).suffix.lower() in {".xlsx", ".xls"}


def _is_pdf(filename: str) -> bool:
    return Path(filename).suffix.lower() == ".pdf"


def _write_excel_report(
    storage_name: str,
    report: dict[str, object] | None,
    embedded: int,
    stored: int,
) -> None:
    if not isinstance(report, dict):
        return
    body = dict(report)
    body["embedded"] = embedded
    body["stored"] = stored
    if embedded != stored:
        body["complete"] = False
    (_upload_dir() / f"{Path(storage_name).name}.excel.json").write_text(
        json.dumps(body),
        encoding="utf-8",
    )


def _read_excel_report(storage_name: str) -> ExcelIngestion | None:
    path = _upload_dir() / f"{Path(storage_name).name}.excel.json"
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return None
        return ExcelIngestion.model_validate(loaded)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


_upload_dir = upload_dir


def _store_intelligence(document: UploadedDocument, data: bytes, extracted_text: str) -> None:
    """Write the profile beside the upload. A failure here does not reject the file."""
    from app.documents.intelligence import (
        apply_corrections,
        build_profile,
        failed_profile,
        write_profile,
    )

    folder = _upload_dir()
    try:
        profile = build_profile(
            document_id=str(document.id),
            filename=document.filename,
            media_type=document.media_type,
            data=data,
            extracted_text=extracted_text,
            uploaded_at=document.created_at.isoformat(),
            structure=read_sidecar(document.storage_name, STRUCTURE)
            if _is_pdf(document.filename)
            else None,
        )
        previous = _read_intelligence(document.storage_name)
        if previous is not None:
            profile["version"] = int(previous.get("version") or 0) + 1
            apply_corrections(profile, list(previous.get("corrections") or []))
        write_profile(folder, document.storage_name, profile)
    except Exception as exc:
        log.warning(
            "document_intelligence_failed",
            document_id=str(document.id),
            error_type=type(exc).__name__,
        )
        try:
            write_profile(
                folder,
                document.storage_name,
                failed_profile(str(document.id), document.filename, exc),
            )
        except OSError:
            return


def _read_intelligence(storage_name: str) -> dict[str, Any] | None:
    path = _upload_dir() / f"{Path(storage_name).name}.intelligence.json"
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _intelligence_status(storage_name: str) -> str:
    stored = _read_intelligence(storage_name)
    if stored is None:
        return "absent"
    status = stored.get("status")
    return status if status in {"ready", "failed"} else "absent"


def _profile_context(document: UploadedDocument, question: str) -> str:
    from app.documents.intelligence import read_profile, select_profile_context

    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        return ""
    profile = read_profile(_upload_dir(), document.storage_name, path.read_bytes())
    if profile is None:
        return ""
    return select_profile_context(profile, question)


def correct_intelligence(
    document: UploadedDocument,
    section: str,
    field: str,
    description: str,
    human_name: str | None,
) -> dict[str, Any]:
    """Record a user description without changing the uploaded file."""
    from app.documents.intelligence import apply_corrections, write_profile

    stored = _read_intelligence(document.storage_name)
    if stored is None or stored.get("status") != "ready":
        raise DocumentNotFound(document.filename)
    path = _upload_dir() / Path(document.storage_name).name
    if (
        not path.is_file()
        or stored.get("file_hash") != hashlib.sha256(path.read_bytes()).hexdigest()
    ):  # noqa: E501
        raise DocumentNotFound(document.filename)
    corrections = list(stored.get("corrections") or [])
    corrections = [
        item
        for item in corrections
        if not (item.get("section") == section and item.get("field") == field)
    ]
    corrections.append(
        {
            "section": section,
            "field": field,
            "description": description,
            "human_name": human_name,
            "provenance": "manually_confirmed",
        }
    )
    apply_corrections(stored, corrections)
    write_profile(_upload_dir(), document.storage_name, stored)
    return stored


def profile_for_view(document: UploadedDocument) -> dict[str, Any]:
    from app.documents.intelligence import read_profile

    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        raise DocumentNotFound(document.filename)
    profile = read_profile(_upload_dir(), document.storage_name, path.read_bytes())
    if profile is None:
        raise DocumentNotFound(document.filename)
    return profile


async def regenerate_intelligence(
    document: UploadedDocument,
    *,
    semantic: bool = False,
) -> dict[str, Any]:
    """Rebuild the profile from the stored file and keep confirmed field descriptions."""
    from app.documents.intelligence import suggestions_from_text, validate_inference, write_profile

    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        raise DocumentNotFound(document.filename)
    _store_intelligence(document, path.read_bytes(), document.extracted_text)
    stored = _read_intelligence(document.storage_name)
    if stored is None or stored.get("status") != "ready":
        raise DocumentNotFound(document.filename)
    if not semantic:
        return stored
    try:
        trace = await complete(
            _inference_messages(stored),
            source="document-intelligence",
            temperature=0,
        )
    except LLMCallError:
        stored["semantic_status"] = "inference_failed"
        write_profile(_upload_dir(), document.storage_name, stored)
        return stored
    if trace.status != "success" or not trace.response_text:
        stored["semantic_status"] = "inference_failed"
    else:
        validate_inference(stored, suggestions_from_text(trace.response_text))
    write_profile(_upload_dir(), document.storage_name, stored)
    return stored


def _inference_messages(profile: dict[str, Any]) -> list[dict[str, str]]:
    pending = []
    for section in profile.get("schema") or []:
        for field in section.get("fields") or []:
            if field.get("provenance") in {"extracted", "manually_confirmed"}:
                continue
            pending.append(
                {
                    "section": section.get("name"),
                    "field": field.get("name"),
                    "data_type": field.get("data_type"),
                    "examples": field.get("examples"),
                }
            )
            if len(pending) == 40:
                break
        if len(pending) == 40:
            break
    return [
        {
            "role": "system",
            "content": (
                "Describe only the listed source fields. Return a JSON array of objects "
                "with section, field, description, and uncertain. "
                "Do not add fields, rules, or totals. If the meaning is not clear from "
                "the name and examples, set uncertain to true."
            ),
        },
        {"role": "user", "content": json.dumps(pending)},
    ]
