"""Read and write the Excel knowledge space for one uploaded workbook."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from app.core.database import SessionLocal
from app.documents.excel_book import read_workbook
from app.documents.excel_intelligence import (
    build_manifest,
    compare_manifests,
    dictionary_rules,
    discover_links,
    file_hash,
)
from app.models.excel_knowledge import (
    ExcelBusinessRule,
    ExcelExecution,
    ExcelNote,
    ExcelRelationship,
    ExcelWorkbook,
    ExcelWorkbookVersion,
)
from app.models.upload import DocumentChunk, UploadedDocument


async def chunk_inventory(document_id: uuid.UUID) -> list[dict[str, Any]]:
    """Chunk text and whether an embedding was stored. Vectors themselves stay out of this view."""
    async with SessionLocal() as session:
        result = await session.execute(
            select(
                DocumentChunk.chunk_index,
                DocumentChunk.content,
                func.jsonb_typeof(DocumentChunk.embedding),
            )
            .where(DocumentChunk.document_id == document_id)
            .order_by(DocumentChunk.chunk_index)
        )
        rows = result.all()
    return [
        {"chunk_index": index, "content": content, "embedded": kind == "array"}
        for index, content, kind in rows
    ]


async def knowledge_for(document_id: uuid.UUID) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        workbook = await session.get(ExcelWorkbook, version.workbook_id)
        relationships = await _relationships(session, version.id)
        rules = await _rules(session, version.workbook_id)
        executions = await _executions(session, version.id)
    return _view(workbook, version, relationships, rules, executions)


async def ensure_knowledge(document: UploadedDocument, data: bytes) -> dict[str, Any] | None:
    """Create the knowledge space once per stored file. A later ask reuses that version."""
    existing = await knowledge_for(document.id)
    if existing is not None:
        return existing
    if document.space != "excel" and not document.filename.lower().endswith((".xlsx", ".xls")):
        return None
    return await store_knowledge(document, data)


async def store_knowledge(document: UploadedDocument, data: bytes) -> dict[str, Any]:
    book = read_workbook(document.filename, data)
    manifest = build_manifest(book, data)
    manifest["workbook_filename"] = document.filename
    links = discover_links(book)
    proposed = dictionary_rules(book)
    digest = file_hash(data)
    async with SessionLocal() as session:
        workbook = await _family(session, document)
        previous = await _latest(session, workbook.id)
        version_number = 1 if previous is None else previous.version_number + 1
        changes = (
            {"unchanged": True, "changes": ["First version."]}
            if previous is None
            else compare_manifests(previous.manifest, manifest)
        )
        if previous is not None and previous.file_hash == digest:
            changes = {"unchanged": True, "changes": ["File hash matches the previous version."]}
        version = ExcelWorkbookVersion(
            id=uuid.uuid4(),
            workbook_id=workbook.id,
            document_id=document.id,
            version_number=version_number,
            file_hash=digest,
            filename=document.filename,
            status="ready",
            manifest=manifest,
            changes=changes,
        )
        session.add(version)
        await session.flush()
        for link in links:
            session.add(
                ExcelRelationship(
                    id=uuid.uuid4(),
                    version_id=version.id,
                    history=[],
                    **link.as_dict(),
                )
            )
        await _carry_rules(session, workbook.id, version, proposed, manifest)
        await session.commit()
    stored = await knowledge_for(document.id)
    assert stored is not None
    return stored


async def set_relationship_approval(
    document_id: uuid.UUID,
    relationship_id: uuid.UUID,
    approved: bool,
    actor: str,
) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        row = await session.get(ExcelRelationship, relationship_id)
        if row is None or row.version_id != version.id:
            return None
        if approved and (row.relationship_type == "many_to_many" or not row.target_unique):
            return None
        history = list(row.history or [])
        history.append(
            {
                "at": datetime.now(UTC).isoformat(),
                "actor": actor,
                "approved": approved,
            }
        )
        row.approved = approved
        row.history = history
        await session.commit()
    return await knowledge_for(document_id)


async def add_business_rule(
    document_id: uuid.UUID,
    sheet: str,
    column_name: str,
    statement: str,
    actor: str,
) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        session.add(
            ExcelBusinessRule(
                id=uuid.uuid4(),
                workbook_id=version.workbook_id,
                version_id=version.id,
                sheet=sheet,
                column_name=column_name,
                statement=statement,
                source="user",
                confirmation_status="confirmed",
                history=[
                    {
                        "at": datetime.now(UTC).isoformat(),
                        "actor": actor,
                        "status": "confirmed",
                    }
                ],
            )
        )
        await session.commit()
    return await knowledge_for(document_id)


async def set_rule_status(
    document_id: uuid.UUID,
    rule_id: uuid.UUID,
    status: str,
    actor: str,
) -> dict[str, Any] | None:
    if status not in {"confirmed", "rejected", "proposed"}:
        return None
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        row = await session.get(ExcelBusinessRule, rule_id)
        if row is None or row.workbook_id != version.workbook_id:
            return None
        history = list(row.history or [])
        history.append({"at": datetime.now(UTC).isoformat(), "actor": actor, "status": status})
        row.confirmation_status = status
        row.history = history
        await session.commit()
    return await knowledge_for(document_id)


async def confirmed_rules(document_id: uuid.UUID) -> list[tuple[str, str, str]]:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return []
        rules = await _rules(session, version.workbook_id)
    return [
        (rule.sheet, rule.column_name, rule.statement)
        for rule in rules
        if rule.confirmation_status == "confirmed"
    ]


def _note_view(note: ExcelNote) -> dict[str, Any]:
    return {
        "id": str(note.id),
        "kind": note.kind,
        "title": note.title,
        "body": note.body,
        "sheet": note.sheet,
        "created_by": note.created_by,
        "indexed": note.embedding is not None,
        "embedding_model": note.embedding_model,
        "created_at": note.created_at.isoformat() if note.created_at else "",
        "updated_at": note.updated_at.isoformat() if note.updated_at else "",
    }


async def notes_for(
    document_id: uuid.UUID, *, vectors: bool = False
) -> list[dict[str, Any]] | None:
    """Every note of this workbook, oldest first. None when the workbook has no knowledge space."""
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        result = await session.execute(
            select(ExcelNote)
            .where(ExcelNote.workbook_id == version.workbook_id)
            .order_by(ExcelNote.created_at)
        )
        notes = list(result.scalars().all())
    views = [_note_view(note) for note in notes]
    if vectors:
        for view, note in zip(views, notes, strict=True):
            view["embedding"] = note.embedding
    return views


async def add_note(
    document_id: uuid.UUID,
    kind: str,
    title: str,
    body: str,
    sheet: str,
    actor: str,
    embedding: list[float] | None,
    embedding_model: str | None,
) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        note = ExcelNote(
            id=uuid.uuid4(),
            workbook_id=version.workbook_id,
            kind=kind,
            title=title,
            body=body,
            sheet=sheet,
            created_by=actor,
            embedding=embedding,
            embedding_model=embedding_model if embedding is not None else None,
        )
        session.add(note)
        await session.commit()
        await session.refresh(note)
        return _note_view(note)


async def change_note(
    document_id: uuid.UUID,
    note_id: uuid.UUID,
    fields: dict[str, str],
    embedding: list[float] | None,
    embedding_model: str | None,
) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return None
        note = await session.get(ExcelNote, note_id)
        if note is None or note.workbook_id != version.workbook_id:
            return None
        for name, value in fields.items():
            setattr(note, name, value)
        note.embedding = embedding
        note.embedding_model = embedding_model if embedding is not None else None
        note.updated_at = datetime.now(UTC)
        await session.commit()
        await session.refresh(note)
        return _note_view(note)


async def remove_note(document_id: uuid.UUID, note_id: uuid.UUID) -> bool:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return False
        note = await session.get(ExcelNote, note_id)
        if note is None or note.workbook_id != version.workbook_id:
            return False
        await session.delete(note)
        await session.commit()
    return True


async def save_note_vectors(
    document_id: uuid.UUID,
    vectors: dict[uuid.UUID, list[float]],
    embedding_model: str,
) -> None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return
        for note_id, vector in vectors.items():
            note = await session.get(ExcelNote, note_id)
            if note is not None and note.workbook_id == version.workbook_id:
                note.embedding = vector
                note.embedding_model = embedding_model
        await session.commit()


async def record_execution(
    document_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    question: str,
    plan: dict[str, Any],
    audit: dict[str, Any],
    validation_status: str,
) -> None:
    async with SessionLocal() as session:
        version = await _version(session, document_id)
        if version is None:
            return
        session.add(
            ExcelExecution(
                id=uuid.uuid4(),
                version_id=version.id,
                document_id=document_id,
                conversation_id=conversation_id,
                question=question[:4000],
                plan=plan,
                audit=audit,
                validation_status=validation_status,
            )
        )
        await session.commit()


async def _family(session: Any, document: UploadedDocument) -> ExcelWorkbook:
    result = await session.execute(
        select(ExcelWorkbook).where(
            ExcelWorkbook.owner_id == document.owner_id,
            ExcelWorkbook.filename == document.filename,
        )
    )
    workbook = result.scalar_one_or_none()
    if workbook is not None:
        return workbook
    workbook = ExcelWorkbook(
        id=uuid.uuid4(),
        owner_id=document.owner_id,
        filename=document.filename,
    )
    session.add(workbook)
    await session.flush()
    return workbook


async def _latest(session: Any, workbook_id: uuid.UUID) -> ExcelWorkbookVersion | None:
    result = await session.execute(
        select(ExcelWorkbookVersion)
        .where(ExcelWorkbookVersion.workbook_id == workbook_id)
        .order_by(ExcelWorkbookVersion.version_number.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _version(session: Any, document_id: uuid.UUID) -> ExcelWorkbookVersion | None:
    result = await session.execute(
        select(ExcelWorkbookVersion).where(ExcelWorkbookVersion.document_id == document_id)
    )
    return result.scalar_one_or_none()


async def _relationships(session: Any, version_id: uuid.UUID) -> list[ExcelRelationship]:
    result = await session.execute(
        select(ExcelRelationship).where(ExcelRelationship.version_id == version_id)
    )
    return list(result.scalars().all())


async def _rules(session: Any, workbook_id: uuid.UUID) -> list[ExcelBusinessRule]:
    result = await session.execute(
        select(ExcelBusinessRule).where(ExcelBusinessRule.workbook_id == workbook_id)
    )
    return list(result.scalars().all())


async def _executions(session: Any, version_id: uuid.UUID) -> list[ExcelExecution]:
    result = await session.execute(
        select(ExcelExecution)
        .where(ExcelExecution.version_id == version_id)
        .order_by(ExcelExecution.created_at.desc())
        .limit(20)
    )
    return list(result.scalars().all())


async def _carry_rules(
    session: Any,
    workbook_id: uuid.UUID,
    version: ExcelWorkbookVersion,
    proposed: list[dict[str, str]],
    manifest: dict[str, Any],
) -> None:
    existing = await _rules(session, workbook_id)
    known = {(rule.sheet, rule.column_name, rule.statement) for rule in existing}
    columns = {
        (sheet["name"], column["name"])
        for sheet in manifest.get("sheets", [])
        for column in sheet.get("columns", [])
    }
    for rule in existing:
        if rule.confirmation_status != "confirmed":
            continue
        names = {name for _sheet, name in columns}
        if (rule.sheet, rule.column_name) in columns or rule.column_name in names:
            continue
        history = list(rule.history or [])
        history.append(
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "stale",
                "reason": f"Missing {rule.column_name} on version {version.version_number}.",
            }
        )
        rule.confirmation_status = "stale"
        rule.history = history
    for item in proposed:
        key = (item["sheet"], item["column_name"], item["statement"])
        if key in known:
            continue
        session.add(
            ExcelBusinessRule(
                id=uuid.uuid4(),
                workbook_id=workbook_id,
                version_id=version.id,
                sheet=item["sheet"],
                column_name=item["column_name"],
                statement=item["statement"],
                source=item["source"],
                confirmation_status="proposed",
                history=[],
            )
        )


def _view(
    workbook: ExcelWorkbook | None,
    version: ExcelWorkbookVersion,
    relationships: list[ExcelRelationship],
    rules: list[ExcelBusinessRule],
    executions: list[ExcelExecution],
) -> dict[str, Any]:
    return {
        "workbook_id": str(version.workbook_id),
        "filename": workbook.filename if workbook is not None else version.filename,
        "version_id": str(version.id),
        "version_number": version.version_number,
        "document_id": str(version.document_id),
        "file_hash": version.file_hash,
        "status": version.status,
        "changes": version.changes,
        "manifest": version.manifest,
        "relationships": [
            {
                "id": str(row.id),
                "source_sheet": row.source_sheet,
                "source_column": row.source_column,
                "target_sheet": row.target_sheet,
                "target_column": row.target_column,
                "relationship_type": row.relationship_type,
                "source_unique": row.source_unique,
                "target_unique": row.target_unique,
                "matched_count": row.matched_count,
                "unmatched_source": row.unmatched_source,
                "unmatched_target": row.unmatched_target,
                "confidence": row.confidence,
                "validation_status": row.validation_status,
                "approved": row.approved,
                "history": row.history,
            }
            for row in relationships
        ],
        "rules": [
            {
                "id": str(row.id),
                "sheet": row.sheet,
                "column_name": row.column_name,
                "statement": row.statement,
                "source": row.source,
                "confirmation_status": row.confirmation_status,
                "history": row.history,
            }
            for row in rules
        ],
        "executions": [
            {
                "id": str(row.id),
                "question": row.question,
                "validation_status": row.validation_status,
                "plan": row.plan,
                "audit": row.audit,
                "created_at": row.created_at.isoformat(),
            }
            for row in executions
        ],
        "updated_at": version.created_at.isoformat(),
    }
