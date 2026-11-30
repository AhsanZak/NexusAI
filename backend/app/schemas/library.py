"""Uploaded document list, chat, and admin sharing."""

from datetime import datetime
from typing import Any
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
    missing_cells: int = 0
    duplicate_rows: int = 0
    long_text_columns: list[str] = Field(default_factory=list)
    duplicate_keys: list[str] = Field(default_factory=list)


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
    relationships: list[str] = Field(default_factory=list)
    long_text: list[str] = Field(default_factory=list)
    duplicate_keys: list[str] = Field(default_factory=list)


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
    intelligence_status: str = "absent"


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


class ExcelKnowledge(BaseModel):
    workbook_id: str
    filename: str
    version_id: str
    version_number: int
    document_id: str
    file_hash: str
    status: str
    changes: dict[str, Any] = Field(default_factory=dict)
    manifest: dict[str, Any]
    relationships: list[dict[str, Any]]
    rules: list[dict[str, Any]]
    executions: list[dict[str, Any]]
    updated_at: str
    file_bytes: int = 0
    uploaded_at: str = ""
    uploaded_by: str = ""
    embedding_model: str = ""
    chunk_count: int = 0
    embedded_count: int = 0
    persisted_count: int = 0
    column_count: int = 0
    sheet_count: int = 0
    processing_status: str = "incomplete"
    warnings: list[str] = Field(default_factory=list)


class ExcelRelationshipUpdate(BaseModel):
    approved: bool


class ExcelRuleRequest(BaseModel):
    sheet: str = Field(min_length=1, max_length=200)
    column_name: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=2000)


class ExcelRuleStatusRequest(BaseModel):
    status: str = Field(pattern="^(confirmed|rejected|proposed)$")


class IntelligenceCorrection(BaseModel):
    section: str = Field(min_length=1, max_length=200)
    field: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    human_name: str | None = Field(default=None, max_length=200)


class ShareRequest(BaseModel):
    user_id: UUID
    relation: str = Field(default="viewer", min_length=1, max_length=32)


class DocumentAccess(BaseModel):
    user_id: UUID
    display_name: str
    email: str
    owner: bool
    relation: str
