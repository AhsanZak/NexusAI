"""PostgreSQL access for uploaded documents and their chunks."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import defer
from sqlalchemy.sql.elements import TextClause

from app.core.database import SessionLocal
from app.documents.vectors import page_of
from app.models.upload import DocumentChunk, UploadedDocument
from app.models.vector import to_literal

# HNSW indexes `vector` up to 2000 dimensions and `halfvec` up to 4000. A model with larger
# vectors is searched exactly, without an index.
_VECTOR_LIMIT = 2000
_HALFVEC_LIMIT = 4000
_indexed_dims: set[int] = set()
# Up to this many documents are searched exactly. Beyond it the HNSW index is used.
_EXACT_DOCUMENTS = 25
_WIDE_EF_SEARCH = 100


async def insert_document(
    owner_id: uuid.UUID,
    filename: str,
    media_type: str,
    storage_name: str,
    extracted_text: str,
    extractor: str,
    embedding_kind: str,
    space: str,
) -> UploadedDocument:
    document = UploadedDocument(
        id=uuid.uuid4(),
        owner_id=owner_id,
        filename=filename,
        space=space,
        media_type=media_type,
        storage_name=storage_name,
        extracted_text=extracted_text,
        extractor=extractor,
        embedding_kind=embedding_kind,
    )
    async with SessionLocal() as session:
        session.add(document)
        await session.commit()
        await session.refresh(document)
        return document


def _chunk_row(
    document_id: uuid.UUID, index: int, content: str, embedding: list[float], model: str
) -> DocumentChunk:
    return DocumentChunk(
        id=uuid.uuid4(),
        document_id=document_id,
        chunk_index=index,
        content=content,
        page=page_of(content),
        embedding=embedding,
        embedding_model=model,
    )


async def insert_chunks(
    document_id: uuid.UUID,
    chunks: list[tuple[int, str, list[float]]],
    embedding_model: str,
) -> None:
    async with SessionLocal() as session:
        for index, content, embedding in chunks:
            session.add(_chunk_row(document_id, index, content, embedding, embedding_model))
        await session.commit()
    await ensure_vector_index({len(embedding) for _, _, embedding in chunks})


async def update_document_text(document_id: uuid.UUID, text: str, extractor: str) -> None:
    async with SessionLocal() as session:
        document = await session.get(UploadedDocument, document_id)
        if document is None:
            return
        document.extracted_text = text
        document.extractor = extractor
        await session.commit()


async def list_documents() -> list[UploadedDocument]:
    async with SessionLocal() as session:
        result = await session.execute(
            select(UploadedDocument).order_by(UploadedDocument.created_at.desc())
        )
        return list(result.scalars().all())


async def get_document(document_id: uuid.UUID) -> UploadedDocument | None:
    async with SessionLocal() as session:
        return await session.get(UploadedDocument, document_id)


async def delete_document(document_id: uuid.UUID) -> str | None:
    """Remove the document row. Chunks and chats that point at it are removed too."""
    async with SessionLocal() as session:
        document = await session.get(UploadedDocument, document_id)
        if document is None:
            return None
        storage_name = document.storage_name
        await session.delete(document)
        await session.commit()
        return storage_name


async def save_embeddings(
    document_id: uuid.UUID,
    embedding_kind: str,
    vectors: dict[int, list[float]],
    embedding_model: str,
) -> None:
    async with SessionLocal() as session:
        document = await session.get(UploadedDocument, document_id)
        if document is None:
            return
        document.embedding_kind = embedding_kind
        result = await session.execute(
            select(DocumentChunk).where(DocumentChunk.document_id == document_id)
        )
        for chunk in result.scalars().all():
            vector = vectors.get(chunk.chunk_index)
            if vector is not None:
                chunk.embedding = vector
                chunk.embedding_model = embedding_model
        await session.commit()
    await ensure_vector_index({len(vector) for vector in vectors.values()})


async def replace_chunks(
    document_id: uuid.UUID,
    embedding_kind: str,
    chunks: list[tuple[int, str, list[float]]],
    embedding_model: str,
) -> None:
    async with SessionLocal() as session:
        document = await session.get(UploadedDocument, document_id)
        if document is None:
            return
        document.embedding_kind = embedding_kind
        await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
        for index, content, embedding in chunks:
            session.add(_chunk_row(document_id, index, content, embedding, embedding_model))
        await session.commit()
    await ensure_vector_index({len(embedding) for _, _, embedding in chunks})


async def chunks_for(document_id: uuid.UUID) -> list[DocumentChunk]:
    """The chunks without their vectors. Ranking happens in the database, not in Python."""
    async with SessionLocal() as session:
        result = await session.execute(
            select(DocumentChunk)
            .options(defer(DocumentChunk.embedding))
            .where(DocumentChunk.document_id == document_id)
            .order_by(DocumentChunk.chunk_index)
        )
        return list(result.scalars().all())


async def count_chunks(document_id: uuid.UUID) -> int:
    async with SessionLocal() as session:
        result = await session.execute(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.document_id == document_id)
        )
        return int(result.scalar_one())


def vector_kind(dims: int) -> str:
    """The pgvector type a dimension is searched as, which is also the type its index is on."""
    return "halfvec" if _VECTOR_LIMIT < dims <= _HALFVEC_LIMIT else "vector"


async def ensure_vector_index(dimensions: set[int]) -> None:
    """Make sure each dimension in use has its HNSW index. The dimension comes from the vectors
    just stored, so a different embedding model gets its own index without a code change."""
    for dims in sorted(dimensions - _indexed_dims):
        if dims <= 0 or dims > _HALFVEC_LIMIT:
            _indexed_dims.add(dims)
            continue
        kind = vector_kind(dims)
        async with SessionLocal() as session:
            await session.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS ix_app_document_chunks_hnsw_{dims} "
                    f"ON app.document_chunks USING hnsw ((embedding::{kind}({dims})) "
                    f"{kind}_cosine_ops) WITH (m = 16, ef_construction = 64) "
                    f"WHERE embedding_dims = {dims}"
                )
            )
            await session.commit()
        _indexed_dims.add(dims)


def _search_statement(dims: int, by_page: bool, exact: bool = True) -> TextClause:
    """The search for vectors of `dims` dimensions.

    An exact search first picks the chunks of the allowed documents (by `document_id`) and then
    orders only those, so it cannot miss a closer chunk. A wide search orders through the HNSW
    index, whose cast and `embedding_dims` test are the ones the index is built on."""
    kind = vector_kind(dims)
    distance = f"embedding::{kind}({dims}) <=> CAST(:query AS {kind}({dims}))"
    page_filter = "AND page = ANY(CAST(:pages AS integer[])) " if by_page else ""
    chosen = (
        "document_id = ANY(CAST(:ids AS uuid[])) AND embedding_model = :model "
        f"AND embedding_dims = {dims} {page_filter}"
    )
    if exact:
        return text(
            "WITH scoped AS MATERIALIZED (SELECT chunk_index, page, embedding "
            f"FROM app.document_chunks WHERE {chosen}) "
            f"SELECT chunk_index, page, 1 - ({distance}) AS score FROM scoped "
            f"ORDER BY {distance} LIMIT :limit"
        )
    return text(
        f"SELECT chunk_index, page, 1 - ({distance}) AS score FROM app.document_chunks "
        f"WHERE {chosen}ORDER BY {distance} LIMIT :limit"
    )


@dataclass(frozen=True)
class ChunkHit:
    chunk_index: int
    page: int | None
    score: float


async def search_chunks(
    document_ids: Sequence[uuid.UUID],
    query_vector: list[float],
    embedding_model: str,
    *,
    limit: int = 6,
    pages: Sequence[int] | None = None,
    exact: bool | None = None,
) -> list[ChunkHit]:
    """The chunks closest to the question by cosine similarity, best first.

    The search is limited, inside the query, to the given documents and to vectors made by the
    same model and of the same dimension as the question, so vectors of another model are never
    compared. The caller passes only documents the person is allowed to read. `pages` limits the
    search to those pages.

    A search over a few documents is exact: it scores every chunk of those documents. A search
    over many documents uses the HNSW index, which is approximate and so can miss a close chunk;
    pass `exact` to choose the mode yourself."""
    if not document_ids or not query_vector:
        return []
    dims = len(query_vector)
    use_exact = len(document_ids) <= _EXACT_DOCUMENTS if exact is None else exact
    statement = _search_statement(dims, pages is not None, use_exact)
    params: dict[str, object] = {
        "query": to_literal(query_vector),
        "ids": [str(item) for item in document_ids],
        "model": embedding_model,
        "limit": limit,
    }
    if pages is not None:
        params["pages"] = list(pages)
    async with SessionLocal() as session:
        if not use_exact:
            # Keeps the index scan going until the filters are satisfied, so a filtered search
            # returns as many chunks as asked for, and looks at more candidates than the default.
            await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
            await session.execute(text(f"SET LOCAL hnsw.ef_search = {_WIDE_EF_SEARCH}"))
        rows = (await session.execute(statement, params)).all()
    return [ChunkHit(int(row[0]), row[1], float(row[2])) for row in rows]
