"""What the memory page shows and accepts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class MemoryNote(BaseModel):
    id: UUID
    kind: Literal["user", "memory"]
    content: str
    status: Literal["active", "pending"]
    source: str
    updated_at: datetime


class MemoryList(BaseModel):
    kind: Literal["user", "memory"]
    label: str
    limit: int
    used: int
    percent: int
    notes: list[MemoryNote]


class MemoryReview(BaseModel):
    at: datetime | None
    status: str | None
    detail: str | None


class MemorySettings(BaseModel):
    auto_learn: bool
    write_approval: bool
    review_interval: int
    messages_until_review: int


class MemoryOverview(BaseModel):
    lists: list[MemoryList]
    pending: list[MemoryNote]
    settings: MemorySettings
    last_review: MemoryReview


class MemoryNoteRequest(BaseModel):
    kind: Literal["user", "memory"]
    content: str = Field(min_length=1, max_length=4000)


class MemoryNoteChange(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class MemorySettingsChange(BaseModel):
    auto_learn: bool | None = None
    write_approval: bool | None = None


class HistoryResult(BaseModel):
    message_id: UUID
    conversation_id: UUID
    document_id: UUID | None
    space: str | None
    title: str
    role: str
    snippet: str
    created_at: datetime


class ReviewRun(BaseModel):
    ran: bool
    review: MemoryReview
