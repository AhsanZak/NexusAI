"""Uploaded document list, chat, and admin sharing."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class ExcelSheetReport(BaseModel):
    name: str
    state: str
    empty: bool
    rows: int
    columns: int
    column_names: list[str] = Field(default_factory=list)
    chunks: int
    error: str | None = None


class ExcelIngestion(BaseModel):
    discovered: int
    processed: int
    embedded: int = 0
    stored: int = 0
    failed_count: int = 0
    failed: list[dict[str, str]] = Field(default_factory=list)
    empty: list[str] = Field(default_factory=list)
    hidden: list[str] = Field(default_factory=list)
    searchable: list[str] = Field(default_factory=list)
    complete: bool
    sheets: list[ExcelSheetReport]


class LibraryDocument(BaseModel):
    id: UUID
    filename: str
    space: str
    media_type: str
    extractor: str
    embedding_kind: str
    owner_id: UUID
    owner_name: str
    owner_email: str
    shared: bool
    excerpt: str
    created_at: datetime
    ingestion: ExcelIngestion | None = None


class LibraryAskRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)
    model_id: str | None = None
    conversation_id: UUID | None = None


class LibraryExcerpt(BaseModel):
    chunk_index: int
    content: str


class LibraryAskResponse(BaseModel):
    conversation_id: UUID
    document_id: UUID
    filename: str
    status: str
    answer: str | None
    error_message: str | None
    intent: str
    intent_label: str
    excerpts: list[LibraryExcerpt]


class ShareRequest(BaseModel):
    user_id: UUID
    relation: str = Field(default="viewer", min_length=1, max_length=32)


class DocumentAccess(BaseModel):
    user_id: UUID
    display_name: str
    email: str
    owner: bool
    relation: str
