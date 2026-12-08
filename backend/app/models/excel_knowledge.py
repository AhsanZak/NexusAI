"""Persistent workbook profile, validated relationships, rules, and execution audits."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base
from app.models.vector import Vector


class ExcelWorkbook(Base):
    __tablename__ = "excel_workbooks"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.users.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExcelWorkbookVersion(Base):
    __tablename__ = "excel_workbook_versions"
    __table_args__ = (
        UniqueConstraint("document_id", name="uq_app_excel_version_document"),
        UniqueConstraint("workbook_id", "version_number", name="uq_app_excel_version_number"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    workbook_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.uploaded_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ready")
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    changes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExcelRelationship(Base):
    __tablename__ = "excel_relationships"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbook_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_sheet: Mapped[str] = mapped_column(String(200), nullable=False)
    source_column: Mapped[str] = mapped_column(String(200), nullable=False)
    target_sheet: Mapped[str] = mapped_column(String(200), nullable=False)
    target_column: Mapped[str] = mapped_column(String(200), nullable=False)
    relationship_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_unique: Mapped[bool] = mapped_column(Boolean, nullable=False)
    target_unique: Mapped[bool] = mapped_column(Boolean, nullable=False)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False)
    unmatched_source: Mapped[int] = mapped_column(Integer, nullable=False)
    unmatched_target: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    validation_status: Mapped[str] = mapped_column(String(20), nullable=False)
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False)
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)


class ExcelBusinessRule(Base):
    __tablename__ = "excel_business_rules"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    workbook_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbook_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    sheet: Mapped[str] = mapped_column(String(200), nullable=False)
    column_name: Mapped[str] = mapped_column(String(200), nullable=False)
    statement: Mapped[str] = mapped_column(Text(), nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    confirmation_status: Mapped[str] = mapped_column(String(20), nullable=False)
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExcelNote(Base):
    """A calculation, definition or piece of context the workbook owner wrote for a workbook."""

    __tablename__ = "excel_notes"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    workbook_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbooks.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text(), nullable=False)
    sheet: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExcelExecution(Base):
    __tablename__ = "excel_executions"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.excel_workbook_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("app.uploaded_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    question: Mapped[str] = mapped_column(Text(), nullable=False)
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    audit: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    validation_status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
