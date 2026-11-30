"""Save an upload, retrieve its chunks, and chat through the Ollama GPU server."""

import base64
import hashlib
import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import structlog

from app.ai.gateway import LLMCallError, complete
from app.authz.client import OpenFGAClient
from app.authz.demo import DOCUMENT_RELATIONS, InvalidGrant, member_subject
from app.core.config import Settings, get_settings
from app.documents.excel_analysis import (
    AnalysisResult,
    Rule,
    analyse_workbook,
    mapping_failure,
    parse_recovery_plan,
    question_needs_analysis,
    run_recovery_plan,
    workbook_catalog,
)
from app.documents.excel_book import WorkbookData, read_workbook, select_excel_chunks
from app.documents.excel_records import RecordAnswer, prefers_existing_calculation, retrieve_records
from app.documents.extract import ExtractedDocument, extract_upload
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.documents.vectors import chunk_text, rank_by_vector, rank_chunks
from app.intent import UserIntent, apply_intent, classify_intent, resolve_intent
from app.knowledge import infer_space, require_file
from app.models.access_grant import AccessGrant
from app.models.upload import DocumentChunk, UploadedDocument
from app.models.user import User
from app.repositories.grants import delete_grant, insert_grant, list_grants, list_users_by_id
from app.repositories.uploads import (
    chunks_for,
    delete_document,
    get_document,
    insert_chunks,
    insert_document,
    list_documents,
    replace_chunks,
)
from app.repositories.users import get_by_id
from app.schemas.library import (
    DocumentAccess,
    ExcelIngestion,
    LibraryAskResponse,
    LibraryDocument,
    LibraryExcerpt,
)
from app.services.access import create_permission, delete_permission, update_permission
from app.services.chat_context import append_prior

log = structlog.get_logger(__name__)

ANALYTICS_INTENT = UserIntent(
    "analytics",
    "Structured analytics",
    "Explain the calculated figures. Do not copy excerpt rows or recalculate them.",
    True,
)
RECORD_INTENT = UserIntent(
    "record",
    "Record lookup",
    "Quote the original worksheet cells in full. Do not shorten a long note.",
    True,
)

_MAX_BYTES = 20 * 1024 * 1024
_FULL_TEXT_CHARS = 12000
_IMAGE_BYTES = 8 * 1024 * 1024
_EMBEDDING = "bge-m3"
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
    return _MAX_BYTES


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
    extracted = _extract_for_space(space_id, safe_name, data)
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
    await insert_chunks(
        document.id,
        [
            (index, content, vector)
            for index, (content, vector) in enumerate(zip(pieces, vectors, strict=True))
        ],
    )
    _write_excel_report(storage_name, extracted.report, embedded=len(vectors), stored=len(pieces))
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
    return document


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
    if storage_name:
        folder = _upload_dir()
        (folder / Path(storage_name).name).unlink(missing_ok=True)
        (folder / f"{Path(storage_name).name}.excel.json").unlink(missing_ok=True)
        (folder / f"{Path(storage_name).name}.intelligence.json").unlink(missing_ok=True)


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


async def ask_document(
    user: User,
    document_id: uuid.UUID,
    question: str,
    chat_settings: Settings | None = None,
    prior: list[dict[str, str]] | None = None,
    conversation_id: uuid.UUID | None = None,
    intent: UserIntent | None = None,
) -> LibraryAskResponse:
    await ensure_can_view(user, document_id)
    document = await get_document(document_id)
    if document is None:
        raise DocumentNotFound(str(document_id))
    retrieval = get_settings()
    intent = intent or classify_intent(question, prior)
    chat = (chat_settings or retrieval).model_copy(update={"llm_timeout_seconds": 180})
    if _is_excel(document.filename) and not prefers_existing_calculation(question):
        record = _record_answer(document, question)
        if record is not None:
            return await _record_response(document, question, record, chat, conversation_id)
    if _is_excel(document.filename) and question_needs_analysis(question):
        intent = ANALYTICS_INTENT
        version_note, confirmed, prior = await _excel_context(document, question, prior)
        findings = _excel_result(document, question, prior, confirmed)
        if findings is not None and findings.failed:
            path = _upload_dir() / Path(document.storage_name).name
            if path.is_file():
                findings = await retry_failed_analysis(
                    read_workbook(document.filename, path.read_bytes()),
                    question,
                    prior,
                    findings,
                    chat,
                )
        if findings is not None and version_note:
            findings.text = version_note + findings.text
            await _remember_execution(document, conversation_id, question, findings, version_note)
        if findings is None or findings.failed or not findings.analytical:
            report = (
                findings.text
                if findings is not None
                else "Analytical execution failed. The stored workbook could not be opened."
            )
            log.info(
                "excel_analysis_source",
                path="structured_analytics",
                document_id=str(document.id),
                workbook=document.filename,
                source="complete_worksheet",
                execution_status="failed",
                vector_rows_used_for_calculation=False,
            )
            return LibraryAskResponse(
                conversation_id=conversation_id or document.id,
                document_id=document.id,
                intent=intent.name,
                intent_label=intent.label,
                filename=document.filename,
                status="error",
                answer=report,
                error_message=report,
                excerpts=[],
            )
        log.info(
            "excel_analysis_source",
            path="structured_analytics",
            document_id=str(document.id),
            workbook=document.filename,
            source="complete_worksheet",
            sheets=findings.sheets,
            rows_read=findings.metrics.get("rows_read"),
            rows_kept=findings.metrics.get("rows_kept"),
            rows_excluded=findings.metrics.get("rows_excluded"),
            groups=findings.metrics.get("groups"),
            finance_rows=findings.metrics.get("finance_rows"),
            branch_filter=next(
                (note for note in findings.assumptions if note.startswith("Limited Branch")),
                "none",
            ),
            reconciliation=findings.reconciliation,
            execution_status="ok",
            vector_rows_used_for_calculation=False,
        )
        if findings.verbatim:
            return LibraryAskResponse(
                conversation_id=conversation_id or document.id,
                document_id=document.id,
                intent=intent.name,
                intent_label=intent.label,
                filename=document.filename,
                status="success",
                answer=findings.text,
                error_message=None,
                excerpts=[],
            )
        messages = explanation_messages(question, findings.text, _profile_context(document, question))  # noqa: E501
        try:
            trace = await complete(messages, source="document-chat", settings=chat, temperature=0)
        except LLMCallError as exc:
            trace = exc.trace
        return LibraryAskResponse(
            conversation_id=conversation_id or document.id,
            document_id=document.id,
            intent=intent.name,
            intent_label=intent.label,
            filename=document.filename,
            status=trace.status,
            answer=trace.response_text,
            error_message=trace.error_message,
            excerpts=[],
        )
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
        prepared = append_prior(
            _messages(
                document,
                excerpts,
                question,
                _excel_findings(document, question, prior),
                _profile_context(document, question),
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
    messages = apply_intent(prepared, intent)
    try:
        trace = await complete(messages, source="document-chat", settings=chat, temperature=0)
    except LLMCallError as exc:
        trace = exc.trace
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
    )


def _messages(
    document: UploadedDocument,
    excerpts: list[LibraryExcerpt],
    question: str,
    findings: str = "",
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
    if findings:
        system += (
            "\n\nThe analytical engine calculated these figures from every row of the stored workbook. "  # noqa: E501
            "Retrieved excerpts are examples for context. "
            "Do not limit a total, count, average, or group total to the rows in the excerpts. "
            "Explain the figures and name the worksheets, columns, filters, rows read, and rows excluded.\n"  # noqa: E501
            f"{findings}"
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
    if document.embedding_kind == _EMBEDDING and [chunk.content for chunk in stored] == fresh:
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
    rows = [(chunk.chunk_index, chunk.content, list(chunk.embedding)) for chunk in stored]
    if document.embedding_kind != _EMBEDDING:
        return rank_chunks(question, rows, limit=6)
    try:
        embedded = await embed_texts(
            [question],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError:
        return [index for index, _content, _vector in rows][:6]
    return rank_by_vector(embedded[0], rows, limit=6)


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
        grant.user_id
        for grant in grants
        if grant.object_id == target and grant.user_id is not None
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


def record_messages(question: str, findings: str) -> list[dict[str, Any]]:
    """The model may present these original rows. It does not receive excerpts."""
    return [
        {
            "role": "system",
            "content": (
                "These rows were read from the stored workbook. "
                "Quote every cell you use, including the full text of long notes. "
                "Do not split measurements that belong to the same cell. "
                "Name the worksheet and the original row number.\n\n"
                f"{findings}"
            ),
        },
        {"role": "user", "content": question},
    ]


def explanation_messages(
    question: str,
    findings: str,
    profile_context: str = "",
) -> list[dict[str, Any]]:
    """The model may explain these figures. It does not receive retrieved rows."""
    content = (
        "Explain this completed Excel calculation in clear language. "
        "The figures below were calculated from the complete stored worksheet. "
        "Copy every number, branch, department, count, percentage, "
        "purchase order identifier, and supplier name exactly. "
        "The worksheet rows were already read; do not ask for them again. "
        "Outstanding value is the unreceived quantity times unit cost. "
        "Do not replace it with the sum of full purchase-order values. "
        "Currency totals already include two decimal places and thousands separators. "
        "Do not round them to the nearest thousand or shorten them. "
        "Do not recompute them and do not replace them with values from memory or "
        "from any other rows. Every result row is listed unless the calculation says "
        "the listed rows are the highest and lowest only. In that case the totals "
        "still include every filtered source row, and the sample is not the full "
        "set of combinations. Do not add a row that is not listed, and do not fill "
        "a missing row by subtracting other rows from a total. When the calculation "
        "lists worksheets or relationships, copy every worksheet and every relationship. "
        "Do not leave one out.\n\n"
        f"{findings}"
    )
    if profile_context:
        content += f"\n\n{profile_context}"
    return [
        {"role": "system", "content": content},
        {"role": "user", "content": question},
    ]


def uses_model(result: AnalysisResult) -> bool:
    """A failed calculation is returned as written. A successful one may be explained."""
    return not (result.analytical and result.failed)


def _record_answer(document: UploadedDocument, question: str) -> RecordAnswer | None:
    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        return None
    try:
        book = read_workbook(document.filename, path.read_bytes())
    except Exception as exc:
        log.warning(
            "excel_record_failed",
            document_id=str(document.id),
            error_type=type(exc).__name__,
        )
        return RecordAnswer("The stored workbook could not be opened.", failed=True)
    return retrieve_records(book, question)


async def _record_response(
    document: UploadedDocument,
    question: str,
    record: RecordAnswer,
    chat: Settings,
    conversation_id: uuid.UUID | None,
) -> LibraryAskResponse:
    log.info(
        "excel_record_lookup",
        document_id=str(document.id),
        workbook=document.filename,
        sheets=record.sheets,
        rows_read=record.rows_read,
        rows_kept=record.rows_kept,
        execution_status="failed" if record.failed else "ok",
        vector_rows_used_for_calculation=False,
    )
    if record.failed:
        return LibraryAskResponse(
            conversation_id=conversation_id or document.id,
            document_id=document.id,
            intent=RECORD_INTENT.name,
            intent_label=RECORD_INTENT.label,
            filename=document.filename,
            status="error",
            answer=record.text,
            error_message=record.text,
            excerpts=[],
        )
    try:
        trace = await complete(
            record_messages(question, record.text),
            source="document-chat",
            settings=chat,
            temperature=0,
        )
    except LLMCallError as exc:
        trace = exc.trace
    return LibraryAskResponse(
        conversation_id=conversation_id or document.id,
        document_id=document.id,
        intent=RECORD_INTENT.name,
        intent_label=RECORD_INTENT.label,
        filename=document.filename,
        status=trace.status,
        answer=trace.response_text,
        error_message=trace.error_message,
        excerpts=[],
    )


async def _excel_context(
    document: UploadedDocument,
    question: str,
    prior: list[dict[str, str]] | None,
) -> tuple[str, list[Rule], list[dict[str, str]] | None]:
    """Load this version and its confirmed rules. A follow-up keeps that version's last plan."""
    from app.repositories.excel_knowledge import ensure_knowledge, latest_execution

    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        return "", [], prior
    space = await ensure_knowledge(document, path.read_bytes())
    if space is None:
        return "", [], prior
    note = (
        f"Workbook version {space['version_number']} (sha256 {space['file_hash'][:12]}).\n"
    )
    rules = [
        Rule(item["sheet"], item["column_name"], item["statement"])
        for item in space["rules"]
        if item["confirmation_status"] == "confirmed"
    ]
    if _follow_up(question):
        previous = await latest_execution(document.id)
        if previous and str(previous.get("version_id")) == space["version_id"]:
            prior = [
                *(prior or []),
                {
                    "role": "assistant",
                    "content": (
                        "Previous analysis on this same workbook version: "
                        f"{previous.get('plan')}"
                    ),
                },
            ]
    return note, rules, prior


async def _remember_execution(
    document: UploadedDocument,
    conversation_id: uuid.UUID | None,
    question: str,
    findings: AnalysisResult,
    version_note: str,
) -> None:
    from app.repositories.excel_knowledge import record_execution

    audit = dict(findings.audit)
    audit["version_note"] = version_note.strip()
    await record_execution(
        document.id,
        conversation_id,
        question,
        {
            "method": findings.method,
            "sheets": findings.sheets,
            "columns": findings.columns,
            "assumptions": findings.assumptions,
        },
        audit,
        "failed" if findings.failed else findings.reconciliation,
    )


def _follow_up(question: str) -> bool:
    lowered = question.lower()
    return any(phrase in lowered for phrase in ("there", "that branch", "that warehouse", "those reps"))  # noqa: E501


_RECOVERY_ATTEMPTS = 3


async def retry_failed_analysis(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None,
    findings: AnalysisResult,
    chat: Settings,
) -> AnalysisResult:
    """Give the failed result back to intent analysis, then map it onto stored columns."""
    catalog = workbook_catalog(book)
    failure = findings
    for attempt in range(1, _RECOVERY_ATTEMPTS + 1):
        if not failure.failed:
            return failure
        history = [*(prior or []), {"role": "assistant", "content": failure.text[:1500]}]
        try:
            retried = await resolve_intent(question, history)
        except Exception as exc:
            log.warning("intent_retry_failed", error_type=type(exc).__name__, attempt=attempt)
            retried = None
        else:
            log.info(
                "intent_retry",
                attempt=attempt,
                intent=None if retried is None else retried.name,
                needs_documents=None if retried is None else retried.needs_documents,
            )
        if retried is not None and not retried.needs_documents and not question_needs_analysis(question):  # noqa: E501
            return failure
        try:
            trace = await complete(
                _recovery_messages(question, failure.text, catalog),
                source="excel-recovery",
                settings=chat,
                temperature=0,
            )
        except LLMCallError as exc:
            trace = exc.trace
        plan = parse_recovery_plan(trace.response_text or "") if trace.status == "success" else None
        mapped = (
            run_recovery_plan(book, plan)
            if plan is not None
            else mapping_failure(
                book,
                "The retry did not return a worksheet and columns from the stored workbook.",
            )
        )
        if not mapped.failed:
            mapped.text = (
                f"Attempt {attempt} of {_RECOVERY_ATTEMPTS} read the failed result and "
                "mapped the question onto stored columns. "
                + mapped.text
            )
            return mapped
        failure = mapped
    return failure


def _recovery_messages(question: str, failure: str, catalog: str) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "A worksheet calculation failed. Read that failed result before answering. "
                "Use only worksheet names, column names, and values from the catalog. "
                "When the question names one of those stored values, filter to that value. "
                "The words entire dataset mean every remaining row, not the name of a worksheet. "
                "Return one JSON object with keys sheet, filters, sum_columns, count, and margin. "
                "filters is a list of objects with column and value. "
                "margin is an object with profit and revenue, or null. "
                "Do not calculate and do not include a total, count, or percentage."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Question:\n{question[:2000]}\n\n"
                f"Failed result:\n{failure[:2000]}\n\n"
                f"Catalog:\n{catalog[:6000]}"
            ),
        },
    ]


def _excel_result(
    document: UploadedDocument,
    question: str,
    prior: list[dict[str, str]] | None,
    confirmed: list[Rule] | None = None,
) -> AnalysisResult | None:
    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        return None
    try:
        return analyse_workbook(document.filename, path.read_bytes(), question, prior, confirmed)
    except Exception as exc:
        log.warning(
            "excel_analysis_failed",
            document_id=str(document.id),
            error_type=type(exc).__name__,
        )
        return None


def _excel_findings(
    document: UploadedDocument,
    question: str,
    prior: list[dict[str, str]] | None,
) -> str:
    if not _is_excel(document.filename):
        return ""
    path = _upload_dir() / Path(document.storage_name).name
    if not path.is_file():
        return ""
    try:
        result = analyse_workbook(document.filename, path.read_bytes(), question, prior)
    except Exception as exc:
        log.warning(
            "excel_analysis_failed",
            document_id=str(document.id),
            error_type=type(exc).__name__,
        )
        return ""
    log.info(
        "excel_analysis_source",
        document_id=str(document.id),
        workbook=document.filename,
        source="stored_workbook",
        vector_rows_used_for_calculation=False,
        rows_read=result.metrics.get("rows_read"),
        rows_kept=result.metrics.get("rows_kept"),
        rows_excluded=result.metrics.get("rows_excluded"),
    )
    return result.text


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


def _upload_dir() -> Path:
    folder = Path(__file__).resolve().parents[3] / "data" / "documents" / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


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
    if not path.is_file() or stored.get("file_hash") != hashlib.sha256(path.read_bytes()).hexdigest():  # noqa: E501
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
