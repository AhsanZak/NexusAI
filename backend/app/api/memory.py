"""Each signed-in person reads and edits only their own memory and searches only their own chats."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.auth import current_user
from app.api.chat import choice_settings
from app.core.config import get_settings
from app.models.memory import MemoryEntry, MemoryState
from app.models.user import User
from app.repositories.memory import (
    DuplicateNote,
    MemoryFull,
    MemoryWriteError,
    NoteNotFound,
    count_messages_since,
    ensure_state,
    entries_for,
    search_history,
    update_state,
)
from app.schemas.memory import (
    HistoryResult,
    MemoryList,
    MemoryNote,
    MemoryNoteChange,
    MemoryNoteRequest,
    MemoryOverview,
    MemoryReview,
    MemorySettings,
    MemorySettingsChange,
    ReviewRun,
)
from app.services.memory import add_note, approve_note, delete_note, edit_note, note_lists
from app.services.memory_review import review_if_due

router = APIRouter(prefix="/memory", tags=["memory"])

_HISTORY_LIMIT = 30


def _note(entry: MemoryEntry) -> MemoryNote:
    return MemoryNote(
        id=entry.id,
        kind=entry.kind,  # type: ignore[arg-type]
        content=entry.content,
        status=entry.status,  # type: ignore[arg-type]
        source=entry.source,
        updated_at=entry.updated_at,
    )


def _failure(exc: MemoryWriteError) -> HTTPException:
    if isinstance(exc, NoteNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, (MemoryFull, DuplicateNote)):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))


def _review(state: MemoryState) -> MemoryReview:
    return MemoryReview(
        at=state.last_review_at, status=state.last_review_status, detail=state.last_review_detail
    )


async def _overview(user: User) -> MemoryOverview:
    settings = get_settings()
    state = await ensure_state(user.id)
    waiting = await count_messages_since(user.id, state.reviewed_through)
    lists = await note_lists(user.id, settings)
    pending = await entries_for(user.id, status="pending")
    return MemoryOverview(
        lists=[
            MemoryList(
                kind=item.kind,  # type: ignore[arg-type]
                label=item.label,
                limit=item.limit,
                used=item.used,
                percent=item.percent,
                notes=[_note(entry) for entry in item.entries],
            )
            for item in lists
        ],
        pending=[_note(entry) for entry in pending],
        settings=MemorySettings(
            auto_learn=state.auto_learn,
            write_approval=state.write_approval,
            review_interval=settings.memory_review_interval,
            messages_until_review=max(settings.memory_review_interval - waiting, 0),
        ),
        last_review=_review(state),
    )


@router.get("", response_model=MemoryOverview)
async def read_memory(user: Annotated[User, Depends(current_user)]) -> MemoryOverview:
    return await _overview(user)


@router.post("/notes", response_model=MemoryNote, status_code=status.HTTP_201_CREATED)
async def create_note(
    body: MemoryNoteRequest, user: Annotated[User, Depends(current_user)]
) -> MemoryNote:
    try:
        return _note(await add_note(user.id, body.kind, body.content, source="user"))
    except MemoryWriteError as exc:
        raise _failure(exc) from exc


@router.patch("/notes/{note_id}", response_model=MemoryNote)
async def change_note(
    note_id: uuid.UUID, body: MemoryNoteChange, user: Annotated[User, Depends(current_user)]
) -> MemoryNote:
    try:
        return _note(await edit_note(user.id, note_id, body.content))
    except MemoryWriteError as exc:
        raise _failure(exc) from exc


@router.delete("/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_note(note_id: uuid.UUID, user: Annotated[User, Depends(current_user)]) -> Response:
    try:
        await delete_note(user.id, note_id)
    except MemoryWriteError as exc:
        raise _failure(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/notes/{note_id}/approve", response_model=MemoryNote)
async def approve(note_id: uuid.UUID, user: Annotated[User, Depends(current_user)]) -> MemoryNote:
    try:
        return _note(await approve_note(user.id, note_id))
    except MemoryWriteError as exc:
        raise _failure(exc) from exc


@router.put("/settings", response_model=MemorySettings)
async def change_settings(
    body: MemorySettingsChange, user: Annotated[User, Depends(current_user)]
) -> MemorySettings:
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if changes:
        await update_state(user.id, **changes)
    return (await _overview(user)).settings


@router.post("/review", response_model=ReviewRun)
async def review_now(user: Annotated[User, Depends(current_user)]) -> ReviewRun:
    """Review this person's recent chats now instead of waiting for the next scheduled review."""
    _, chat_settings = await choice_settings(user, None)
    ran = await review_if_due(user.id, chat_settings, force=True)
    return ReviewRun(ran=ran, review=_review(await ensure_state(user.id)))


@router.get("/history", response_model=list[HistoryResult])
async def history(
    user: Annotated[User, Depends(current_user)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
) -> list[HistoryResult]:
    hits = await search_history(user.id, q.strip(), _HISTORY_LIMIT)
    return [HistoryResult(**hit.__dict__) for hit in hits]
