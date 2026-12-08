"""Upload a document, chat with it locally, and let an admin grant access."""

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Annotated, Literal, NoReturn

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response, StreamingResponse

from app.api.auth import current_user, require_super_admin
from app.api.chat import ConversationNotFound, choice_settings, open_conversation
from app.authz.client import OpenFGAError, get_openfga_client
from app.authz.demo import InvalidGrant
from app.core.config import Settings, get_settings
from app.documents.extract import EmptyDocument, UnsupportedFile
from app.documents.ollama_embed import EmbeddingError
from app.intent import UserIntent, resolve_intent
from app.knowledge import UnknownSpace, WrongSpaceFile, space_by_id
from app.models.user import User
from app.repositories.chat import add_exchange
from app.repositories.grants import DuplicateGrantError
from app.schemas.library import (
    CalculationTables,
    DocumentAccess,
    ExcelKnowledge,
    ExcelRelationshipUpdate,
    ExcelRuleRequest,
    ExcelRuleStatusRequest,
    IntelligenceCorrection,
    LibraryAskRequest,
    LibraryAskResponse,
    LibraryDocument,
    ShareRequest,
    WorkbookNote,
    WorkbookNoteChange,
    WorkbookNoteList,
    WorkbookNoteRequest,
)
from app.services.answer_steps import StepLog
from app.services.chat_memory import exchange_vectors
from app.services.excel_notes import (
    MAX_NOTES,
    TooManyNotes,
    UnknownSheet,
    create_note,
    update_note,
)
from app.services.excel_notes import reindex as reindex_notes
from app.services.library import (
    DocumentAccessError,
    DocumentNotFound,
    access_list,
    all_documents,
    ask_document,
    calculation_tables,
    correct_intelligence,
    documents_for,
    max_upload_bytes,
    pdf_overview,
    picture_png,
    process_pdf,
    save_upload,
    share_document,
    unshare_document,
)
from app.services.memory import memory_for_chat
from app.services.memory_review import schedule_review

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["library"])


def _unavailable(exc: OpenFGAError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


def _fail(code: int, detail: str, exc: Exception) -> NoReturn:
    raise HTTPException(status_code=code, detail=detail) from exc


@router.get("/library", response_model=list[LibraryDocument])
async def my_library(
    user: Annotated[User, Depends(current_user)],
    space: Annotated[str | None, Query()] = None,
) -> list[LibraryDocument]:
    if space is not None:
        try:
            space_by_id(space)
        except UnknownSpace as exc:
            _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, "That knowledge space does not exist", exc)
    try:
        return await documents_for(user, space)
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc


@router.post("/library", response_model=LibraryDocument, status_code=status.HTTP_201_CREATED)
async def upload_library_document(
    user: Annotated[User, Depends(current_user)],
    file: Annotated[UploadFile, File()],
    space: Annotated[str | None, Form()] = None,
) -> LibraryDocument:
    data = await file.read()
    if len(data) > max_upload_bytes():
        limit = max_upload_bytes() // (1024 * 1024)
        _fail(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"The file is over {limit} MB",
            ValueError(),
        )
    try:
        document = await save_upload(
            user,
            file.filename or "upload.txt",
            file.content_type or "application/octet-stream",
            data,
            get_openfga_client(),
            space,
        )
    except UnknownSpace as exc:
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, "That knowledge space does not exist", exc)
    except WrongSpaceFile as exc:
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc), exc)
    except UnsupportedFile as exc:
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc), exc)
    except EmptyDocument as exc:
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc), exc)
    except EmbeddingError as exc:
        _fail(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc), exc)
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc
    try:
        saved = await documents_for(user)
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc
    match = next((item for item in saved if item.id == document.id), None)
    if match is None:
        _fail(status.HTTP_500_INTERNAL_SERVER_ERROR, "Upload was not saved", RuntimeError())
    return match


async def _open_workbook(user: User, document_id: uuid.UUID) -> None:
    from app.services.library import ensure_can_view

    try:
        await ensure_can_view(user, document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        denied = HTTPException(status.HTTP_403_FORBIDDEN, "Access was not granted")
        raise denied from exc


@router.get("/library/{document_id}/knowledge", response_model=ExcelKnowledge)
async def workbook_knowledge(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> ExcelKnowledge:
    from app.services.excel_workspace import WorkspaceNotFound, overview

    await _open_workbook(user, document_id)
    try:
        space = await overview(document_id)
    except WorkspaceNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook is not stored", exc)
    return ExcelKnowledge.model_validate(space)


@router.get("/library/{document_id}/knowledge/rows")
async def workbook_rows(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    sheet: Annotated[str, Query(min_length=1)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    q: Annotated[str, Query()] = "",
    sort: Annotated[str | None, Query()] = None,
    order: Annotated[str, Query()] = "asc",
    column: Annotated[str | None, Query()] = None,
    value: Annotated[str | None, Query()] = None,
) -> dict[str, object]:
    from app.services.excel_workspace import WorkspaceNotFound, sheet_page

    await _open_workbook(user, document_id)
    try:
        return await sheet_page(
            document_id,
            sheet,
            page=page,
            page_size=page_size,
            query=q,
            sort=sort,
            descending=order == "desc",
            column_filter=column,
            filter_value=value,
        )
    except WorkspaceNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That worksheet was not found", exc)


@router.get("/library/{document_id}/knowledge/analysis")
async def workbook_analysis(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    interpret: Annotated[bool, Query()] = False,
) -> dict[str, object]:
    from app.services.excel_workspace import WorkspaceNotFound, analysis

    await _open_workbook(user, document_id)
    try:
        return await analysis(document_id, interpret)
    except WorkspaceNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook is not stored", exc)


@router.get("/library/{document_id}/knowledge/index")
async def workbook_index(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> dict[str, object]:
    from app.services.excel_workspace import WorkspaceNotFound, vector_index

    await _open_workbook(user, document_id)
    try:
        return await vector_index(document_id, page, page_size)
    except WorkspaceNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook is not stored", exc)


@router.get("/library/{document_id}/knowledge/validation")
async def workbook_validation(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> dict[str, object]:
    from app.services.excel_workspace import WorkspaceNotFound, validation

    await _open_workbook(user, document_id)
    try:
        return await validation(document_id)
    except WorkspaceNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook is not stored", exc)


@router.patch(
    "/library/{document_id}/knowledge/relationships/{relationship_id}",
    response_model=ExcelKnowledge,
)
async def update_workbook_relationship(
    document_id: uuid.UUID,
    relationship_id: uuid.UUID,
    body: ExcelRelationshipUpdate,
    user: Annotated[User, Depends(current_user)],
) -> ExcelKnowledge:
    from app.repositories.excel_knowledge import set_relationship_approval
    from app.services.library import ensure_can_view

    try:
        await ensure_can_view(user, document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        denied = HTTPException(status.HTTP_403_FORBIDDEN, "Access was not granted")
        raise denied from exc
    updated = await set_relationship_approval(
        document_id,
        relationship_id,
        body.approved,
        user.email,
    )
    if updated is None:
        _fail(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "That relationship cannot be approved for analytical use",
            ValueError(),
        )
    return ExcelKnowledge.model_validate(updated)


@router.post("/library/{document_id}/knowledge/rules", response_model=ExcelKnowledge)
async def add_workbook_rule(
    document_id: uuid.UUID,
    body: ExcelRuleRequest,
    user: Annotated[User, Depends(current_user)],
) -> ExcelKnowledge:
    from app.repositories.excel_knowledge import add_business_rule
    from app.services.library import ensure_can_view

    try:
        await ensure_can_view(user, document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        denied = HTTPException(status.HTTP_403_FORBIDDEN, "Access was not granted")
        raise denied from exc
    updated = await add_business_rule(
        document_id,
        body.sheet,
        body.column_name,
        body.statement,
        user.email,
    )
    if updated is None:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook has no knowledge space", ValueError())
    return ExcelKnowledge.model_validate(updated)


@router.patch("/library/{document_id}/knowledge/rules/{rule_id}", response_model=ExcelKnowledge)
async def update_workbook_rule(
    document_id: uuid.UUID,
    rule_id: uuid.UUID,
    body: ExcelRuleStatusRequest,
    user: Annotated[User, Depends(current_user)],
) -> ExcelKnowledge:
    from app.repositories.excel_knowledge import set_rule_status
    from app.services.library import ensure_can_view

    try:
        await ensure_can_view(user, document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        denied = HTTPException(status.HTTP_403_FORBIDDEN, "Access was not granted")
        raise denied from exc
    updated = await set_rule_status(document_id, rule_id, body.status, user.email)
    if updated is None:
        _fail(status.HTTP_404_NOT_FOUND, "That business rule was not found", ValueError())
    return ExcelKnowledge.model_validate(updated)


@router.get("/library/{document_id}/intelligence")
async def document_intelligence(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> dict[str, object]:
    from app.repositories.uploads import get_document
    from app.services.library import ensure_can_view, profile_for_view

    try:
        await ensure_can_view(user, document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        denied = HTTPException(status.HTTP_403_FORBIDDEN, "Access was not granted")
        raise denied from exc
    document = await get_document(document_id)
    if document is None:
        _fail(
            status.HTTP_404_NOT_FOUND,
            "That document was not found",
            DocumentNotFound(str(document_id)),
        )  # noqa: E501
    try:
        return profile_for_view(document)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document profile was not found", exc)


@router.post("/library/{document_id}/intelligence")
async def regenerate_document_intelligence(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    semantic: Annotated[bool, Query()] = False,
) -> dict[str, object]:
    from app.services.library import regenerate_intelligence

    document = await _owner_document(user, document_id)
    return await regenerate_intelligence(document, semantic=semantic)


@router.patch("/library/{document_id}/intelligence")
async def correct_document_intelligence(
    document_id: uuid.UUID,
    body: IntelligenceCorrection,
    user: Annotated[User, Depends(current_user)],
) -> dict[str, object]:
    document = await _owner_document(user, document_id)
    updated = correct_intelligence(
        document,
        body.section,
        body.field,
        body.description,
        body.human_name,
    )
    orphaned = updated.get("orphaned_corrections") or []
    if any(
        item.get("section") == body.section and item.get("field") == body.field for item in orphaned
    ):  # noqa: E501
        _fail(status.HTTP_404_NOT_FOUND, "That field is not in the current profile", ValueError())
    return updated


async def _owner_document(user: User, document_id: uuid.UUID):
    from app.repositories.uploads import get_document

    document = await get_document(document_id)
    if document is None:
        _fail(
            status.HTTP_404_NOT_FOUND,
            "That document was not found",
            DocumentNotFound(str(document_id)),
        )  # noqa: E501
    if user.role != "super_admin" and user.id != document.owner_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can change this profile")
    return document


@dataclass
class _PreparedAsk:
    model_name: str
    settings: Settings
    conversation_id: uuid.UUID
    prior: list[dict[str, str]]
    intent: UserIntent
    memory: str = ""


def _ask_failure(exc: Exception) -> HTTPException:
    if isinstance(exc, ConversationNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, "That chat was not found")
    if isinstance(exc, DocumentNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, "That document was not found")
    if isinstance(exc, DocumentAccessError):
        return HTTPException(
            status.HTTP_403_FORBIDDEN,
            "An admin has not granted this account access to that document",
        )
    if isinstance(exc, OpenFGAError):
        return _unavailable(exc)
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "The document chat failed")


_ASK_ERRORS = (ConversationNotFound, DocumentNotFound, DocumentAccessError, OpenFGAError)


async def _prepare_ask(user: User, document_id: uuid.UUID, body: LibraryAskRequest) -> _PreparedAsk:
    model_name, chat_settings = await choice_settings(user, body.model_id)
    conversation_id, prior = await open_conversation(
        user, body.conversation_id, document_id, body.prompt
    )
    intent = await resolve_intent(body.prompt, prior)
    memory = await memory_for_chat(user.id, conversation_id)
    return _PreparedAsk(model_name, chat_settings, conversation_id, prior, intent, memory)


async def _save_exchange(
    user: User,
    document_id: uuid.UUID,
    prepared: _PreparedAsk,
    body: LibraryAskRequest,
    result: LibraryAskResponse,
) -> None:
    answer = result.answer if result.status == "success" and result.answer else result.error_message
    stored_answer = answer or "The model call failed."
    vectors = await exchange_vectors(body.prompt, stored_answer)
    await add_exchange(
        user.id,
        document_id,
        prepared.conversation_id,
        prepared.model_name,
        body.prompt,
        stored_answer,
        result.intent,
        vectors=vectors,
        steps=[step.model_dump() for step in result.steps],
        images=[picture.model_dump() for picture in result.images],
    )
    schedule_review(user.id, prepared.settings)


@router.post("/library/{document_id}/ask", response_model=LibraryAskResponse)
async def ask_library_document(
    document_id: uuid.UUID,
    body: LibraryAskRequest,
    user: Annotated[User, Depends(current_user)],
) -> LibraryAskResponse:
    try:
        prepared = await _prepare_ask(user, document_id, body)
        result = await ask_document(
            user,
            document_id,
            body.prompt,
            prepared.settings,
            prepared.prior,
            prepared.conversation_id,
            prepared.intent,
            memory=prepared.memory,
        )
    except _ASK_ERRORS as exc:
        raise _ask_failure(exc) from exc
    await _save_exchange(user, document_id, prepared, body, result)
    return result


_running: set[asyncio.Task[None]] = set()


@router.post("/library/{document_id}/ask/stream")
async def ask_library_document_stream(
    document_id: uuid.UUID,
    body: LibraryAskRequest,
    user: Annotated[User, Depends(current_user)],
) -> StreamingResponse:
    """Answer one question and report each step as it happens, one JSON object per line."""
    try:
        prepared = await _prepare_ask(user, document_id, body)
    except _ASK_ERRORS as exc:
        raise _ask_failure(exc) from exc
    queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    log = StepLog(sink=lambda step: queue.put_nowait({"type": "step", "step": step}))

    async def work() -> None:
        try:
            result = await ask_document(
                user,
                document_id,
                body.prompt,
                prepared.settings,
                prepared.prior,
                prepared.conversation_id,
                prepared.intent,
                log,
                memory=prepared.memory,
            )
            await _save_exchange(user, document_id, prepared, body, result)
            queue.put_nowait({"type": "done", "answer": result.model_dump(mode="json")})
        except Exception as exc:
            failure = _ask_failure(exc)
            if failure.status_code >= 500 and not isinstance(exc, OpenFGAError):
                logger.exception("document_chat_stream_failed", document_id=str(document_id))
            queue.put_nowait(
                {"type": "error", "status": failure.status_code, "detail": failure.detail}
            )

    task = asyncio.create_task(work())
    _running.add(task)
    task.add_done_callback(_running.discard)

    async def events():
        while True:
            item = await queue.get()
            yield json.dumps(item) + "\n"
            if item["type"] != "step":
                return

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/library/{document_id}/pdf")
async def pdf_structure(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> dict[str, object]:
    """How a PDF was read: page routes, OCR and index state, headings, tables and enrichment."""
    from app.repositories.uploads import get_document

    await _open_workbook(user, document_id)
    document = await get_document(document_id)
    shown = pdf_overview(document) if document is not None else None
    if document is None or shown is None:
        _fail(status.HTTP_404_NOT_FOUND, "This document has no PDF structure", DocumentNotFound(""))
    shown["can_edit"] = user.role == "super_admin" or user.id == document.owner_id
    return shown


@router.get("/library/{document_id}/pdf/pages/{page}/images/{index}")
async def pdf_picture(
    document_id: uuid.UUID,
    page: int,
    index: int,
    user: Annotated[User, Depends(current_user)],
) -> Response:
    """One picture of a PDF, cut from the stored file. It needs the same access as the chat."""
    from app.documents.pdf_images import PictureError
    from app.repositories.uploads import get_document

    await _open_workbook(user, document_id)
    document = await get_document(document_id)
    if document is None:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", DocumentNotFound(""))
    try:
        png = await picture_png(document, page, index)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That picture was not found", exc)
    except PictureError as exc:
        _fail(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc), exc)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=600"})


@router.post("/library/{document_id}/pdf/process", status_code=status.HTTP_202_ACCEPTED)
async def pdf_process(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    step: Annotated[Literal["pages", "enrichment"], Query()] = "pages",
) -> dict[str, object]:
    """Retry unread pages (then enrich), or only run the Ollama enrichment again."""
    document = await _owner_document(user, document_id)
    if pdf_overview(document) is None:
        _fail(status.HTTP_404_NOT_FOUND, "This document has no PDF structure", DocumentNotFound(""))
    started = process_pdf(document, enrich_only=step == "enrichment")
    if not started:
        raise HTTPException(status.HTTP_409_CONFLICT, "This PDF is already being processed")
    return {"started": True, "step": step}


async def _notes_owner(user: User, document_id: uuid.UUID):
    from app.repositories.uploads import get_document

    document = await get_document(document_id)
    if document is None:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", DocumentNotFound(""))
    if user.role != "super_admin" and user.id != document.owner_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can change these notes")
    return document


def _note_list(notes: list[dict[str, object]], can_edit: bool) -> WorkbookNoteList:
    return WorkbookNoteList(
        notes=[WorkbookNote.model_validate(note) for note in notes],
        can_edit=can_edit,
        embedding_model=get_settings().ollama_embed_model,
        unindexed=sum(1 for note in notes if not note["indexed"]),
    )


def _note_failure(exc: Exception) -> NoReturn:
    if isinstance(exc, UnknownSheet):
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, f"There is no worksheet named {exc}", exc)
    _fail(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        f"A workbook can hold {MAX_NOTES} notes. Delete one before adding another.",
        exc,
    )


@router.get("/library/{document_id}/notes", response_model=WorkbookNoteList)
async def workbook_notes(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> WorkbookNoteList:
    from app.repositories.excel_knowledge import notes_for
    from app.repositories.uploads import get_document

    await _open_workbook(user, document_id)
    notes = await notes_for(document_id)
    if notes is None:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook has no knowledge space", ValueError())
    document = await get_document(document_id)
    can_edit = document is not None and (user.role == "super_admin" or user.id == document.owner_id)
    return _note_list(notes, can_edit)


@router.post(
    "/library/{document_id}/notes",
    response_model=WorkbookNote,
    status_code=status.HTTP_201_CREATED,
)
async def add_workbook_note(
    document_id: uuid.UUID,
    body: WorkbookNoteRequest,
    user: Annotated[User, Depends(current_user)],
) -> WorkbookNote:
    await _notes_owner(user, document_id)
    try:
        note = await create_note(
            document_id, body.kind, body.title.strip(), body.body.strip(), body.sheet, user.email
        )
    except (UnknownSheet, TooManyNotes) as exc:
        _note_failure(exc)
    if note is None:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook has no knowledge space", ValueError())
    return WorkbookNote.model_validate(note)


@router.patch("/library/{document_id}/notes/{note_id}", response_model=WorkbookNote)
async def change_workbook_note(
    document_id: uuid.UUID,
    note_id: uuid.UUID,
    body: WorkbookNoteChange,
    user: Annotated[User, Depends(current_user)],
) -> WorkbookNote:
    await _notes_owner(user, document_id)
    changes = {
        name: (value.strip() if isinstance(value, str) and name != "sheet" else value)
        for name, value in body.model_dump(exclude_unset=True).items()
    }
    try:
        note = await update_note(document_id, note_id, changes)
    except UnknownSheet as exc:
        _note_failure(exc)
    if note is None:
        _fail(status.HTTP_404_NOT_FOUND, "That note was not found", ValueError())
    return WorkbookNote.model_validate(note)


@router.delete("/library/{document_id}/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workbook_note(
    document_id: uuid.UUID,
    note_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> None:
    from app.repositories.excel_knowledge import remove_note

    await _notes_owner(user, document_id)
    if not await remove_note(document_id, note_id):
        _fail(status.HTTP_404_NOT_FOUND, "That note was not found", ValueError())


@router.post("/library/{document_id}/notes/reindex")
async def reindex_workbook_notes(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> dict[str, int]:
    await _notes_owner(user, document_id)
    return await reindex_notes(document_id)


@router.get("/library/{document_id}/knowledge/tables", response_model=CalculationTables)
async def workbook_calculation_tables(
    document_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
) -> CalculationTables:
    from app.repositories.uploads import get_document

    await _open_workbook(user, document_id)
    document = await get_document(document_id)
    if document is None:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", DocumentNotFound(""))
    try:
        return CalculationTables.model_validate(calculation_tables(document, get_settings()))
    except OSError as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That workbook is not stored", exc)


@router.get("/admin/library", response_model=list[LibraryDocument])
async def admin_library(
    _admin: Annotated[User, Depends(require_super_admin)],
) -> list[LibraryDocument]:
    return await all_documents()


@router.get("/admin/library/{document_id}/access", response_model=list[DocumentAccess])
async def admin_library_access(
    document_id: uuid.UUID,
    _admin: Annotated[User, Depends(require_super_admin)],
) -> list[DocumentAccess]:
    try:
        return await access_list(document_id)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)


@router.post("/admin/library/{document_id}/access", status_code=status.HTTP_204_NO_CONTENT)
async def grant_library_access(
    document_id: uuid.UUID,
    body: ShareRequest,
    _admin: Annotated[User, Depends(require_super_admin)],
) -> None:
    try:
        await share_document(document_id, body.user_id, get_openfga_client(), body.relation)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document or member was not found", exc)
    except InvalidGrant as exc:
        _fail(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc), exc)
    except DuplicateGrantError as exc:
        _fail(status.HTTP_409_CONFLICT, "That member already has access", exc)
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc


@router.delete(
    "/admin/library/{document_id}/access/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_library_access(
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    _admin: Annotated[User, Depends(require_super_admin)],
) -> None:
    try:
        await unshare_document(document_id, user_id, get_openfga_client())
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That access grant was not found", exc)
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc
