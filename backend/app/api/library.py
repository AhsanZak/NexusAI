"""Upload a document, chat with it locally, and let an admin grant access."""

import uuid
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status

from app.api.auth import current_user, require_super_admin
from app.api.chat import ConversationNotFound, choice_settings, open_conversation
from app.authz.client import OpenFGAError, get_openfga_client
from app.authz.demo import InvalidGrant
from app.documents.extract import EmptyDocument, UnsupportedFile
from app.documents.ollama_embed import EmbeddingError
from app.intent import resolve_intent
from app.knowledge import UnknownSpace, WrongSpaceFile, space_by_id
from app.models.user import User
from app.repositories.chat import add_exchange
from app.repositories.grants import DuplicateGrantError
from app.schemas.library import (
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
)
from app.services.library import (
    DocumentAccessError,
    DocumentNotFound,
    access_list,
    all_documents,
    ask_document,
    correct_intelligence,
    documents_for,
    max_upload_bytes,
    save_upload,
    share_document,
    unshare_document,
)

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
        _fail(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The file is over 20 MB", ValueError())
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
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", DocumentNotFound(str(document_id)))  # noqa: E501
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
    if any(item.get("section") == body.section and item.get("field") == body.field for item in orphaned):  # noqa: E501
        _fail(status.HTTP_404_NOT_FOUND, "That field is not in the current profile", ValueError())
    return updated


async def _owner_document(user: User, document_id: uuid.UUID):
    from app.repositories.uploads import get_document

    document = await get_document(document_id)
    if document is None:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", DocumentNotFound(str(document_id)))  # noqa: E501
    if user.role != "super_admin" and user.id != document.owner_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can change this profile")
    return document


@router.post("/library/{document_id}/ask", response_model=LibraryAskResponse)
async def ask_library_document(
    document_id: uuid.UUID,
    body: LibraryAskRequest,
    user: Annotated[User, Depends(current_user)],
) -> LibraryAskResponse:
    try:
        model_name, chat_settings = await choice_settings(user, body.model_id)
        conversation_id, prior = await open_conversation(
            user,
            body.conversation_id,
            document_id,
            body.prompt,
        )
        intent = await resolve_intent(body.prompt, prior)
        result = await ask_document(
            user,
            document_id,
            body.prompt,
            chat_settings,
            prior,
            conversation_id,
            intent,
        )
    except ConversationNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That chat was not found", exc)
    except DocumentNotFound as exc:
        _fail(status.HTTP_404_NOT_FOUND, "That document was not found", exc)
    except DocumentAccessError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="An admin has not granted this account access to that document",
        ) from exc
    except OpenFGAError as exc:
        raise _unavailable(exc) from exc
    answer = result.answer if result.status == "success" and result.answer else result.error_message
    await add_exchange(
        user.id,
        document_id,
        conversation_id,
        model_name,
        body.prompt,
        answer or "The model call failed.",
        result.intent,
    )
    return result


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
