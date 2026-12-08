"""Store embeddings as native pgvector vectors instead of JSON, with an HNSW index.

Revision ID: 0016_native_vectors
Revises: 0015_chat_message_images
Create Date: 2026-12-08

Nothing is deleted. The old JSON column of each table is renamed to `embedding_json`, made
nullable, and kept as it was. The vectors are copied into a new `vector` column and the copy is
checked before the migration finishes. A later migration can drop `embedding_json` once the copy
has been confirmed in use.

The `vector` column has no fixed dimension, because the embedding model is a setting. The
dimension of each row is the generated column `embedding_dims`, and the HNSW index is a partial
index for each dimension that exists, using cosine distance.
"""

import sqlalchemy as sa
from alembic import op

from app.core.config import get_settings

revision = "0016_native_vectors"
down_revision = "0015_chat_message_images"
branch_labels = None
depends_on = None

_TERM_VECTOR = "term-vector"


def _index_type(dims: int) -> str | None:
    """The pgvector type whose HNSW index can hold this many dimensions."""
    if dims <= 2000:
        return "vector"
    if dims <= 4000:
        return "halfvec"
    return None


def upgrade() -> None:
    bind = op.get_bind()

    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    model = get_settings().ollama_embed_model

    op.execute("ALTER TABLE app.document_chunks RENAME COLUMN embedding TO embedding_json")
    op.execute("ALTER TABLE app.document_chunks ALTER COLUMN embedding_json DROP NOT NULL")
    op.execute("ALTER TABLE app.document_chunks ADD COLUMN page integer")
    op.execute("ALTER TABLE app.document_chunks ADD COLUMN embedding vector")
    op.execute("ALTER TABLE app.document_chunks ADD COLUMN embedding_model varchar(80)")
    op.execute(
        "ALTER TABLE app.document_chunks ADD COLUMN embedding_dims integer "
        "GENERATED ALWAYS AS (vector_dims(embedding)) STORED"
    )
    op.execute(
        sa.text(
            """
            UPDATE app.document_chunks AS c
            SET embedding = c.embedding_json::text::vector,
                embedding_model = CASE WHEN d.embedding_kind = 'bge-m3'
                                       THEN :model ELSE :term END,
                page = (regexp_match(c.content, '^\\[Page (\\d+)'))[1]::integer
            FROM app.uploaded_documents AS d
            WHERE d.id = c.document_id AND c.embedding_json IS NOT NULL
            """
        ).bindparams(model=model, term=_TERM_VECTOR)
    )
    _verify(bind, "app.document_chunks")

    op.execute("ALTER TABLE app.chat_messages RENAME COLUMN embedding TO embedding_json")
    op.execute("ALTER TABLE app.chat_messages ADD COLUMN embedding vector")
    op.execute("ALTER TABLE app.chat_messages ADD COLUMN embedding_model varchar(80)")
    op.execute(
        sa.text(
            "UPDATE app.chat_messages SET embedding = embedding_json::text::vector, "
            "embedding_model = :model WHERE embedding_json IS NOT NULL"
        ).bindparams(model=model)
    )
    _verify(bind, "app.chat_messages")

    op.execute("ALTER TABLE app.excel_notes RENAME COLUMN embedding TO embedding_json")
    op.execute("ALTER TABLE app.excel_notes ADD COLUMN embedding vector")
    op.execute(
        "UPDATE app.excel_notes SET embedding = embedding_json::text::vector "
        "WHERE embedding_json IS NOT NULL"
    )
    _verify(bind, "app.excel_notes")

    op.execute(
        "CREATE INDEX ix_app_document_chunks_document_page ON app.document_chunks (document_id, page)"
    )

    dims = bind.execute(
        sa.text(
            "SELECT DISTINCT embedding_dims FROM app.document_chunks "
            "WHERE embedding_dims IS NOT NULL AND embedding_model <> :term"
        ),
        {"term": _TERM_VECTOR},
    ).scalars()
    for size in sorted(dims):
        kind = _index_type(int(size))
        if kind is None:
            continue
        op.execute(
            f"CREATE INDEX ix_app_document_chunks_hnsw_{int(size)} "
            f"ON app.document_chunks USING hnsw ((embedding::{kind}({int(size)})) "
            f"{kind}_cosine_ops) WITH (m = 16, ef_construction = 64) "
            f"WHERE embedding_dims = {int(size)}"
        )


def _verify(bind: sa.Connection, table: str) -> None:
    """Stop the migration if any stored JSON vector was not copied to the vector column."""
    lost = bind.execute(
        sa.text(
            f"SELECT count(*) FROM {table} WHERE embedding_json IS NOT NULL "
            "AND (embedding IS NULL OR vector_dims(embedding) <> jsonb_array_length(embedding_json))"
        )
    ).scalar_one()
    if lost:
        raise RuntimeError(f"{lost} embeddings in {table} were not copied correctly")


def downgrade() -> None:
    for table in ("app.excel_notes", "app.chat_messages"):
        op.execute(
            f"UPDATE {table} SET embedding_json = to_jsonb(embedding::real[]) "
            "WHERE embedding IS NOT NULL AND embedding_json IS NULL"
        )
        op.execute(f"ALTER TABLE {table} DROP COLUMN embedding")
        op.execute(f"ALTER TABLE {table} RENAME COLUMN embedding_json TO embedding")
    op.execute("ALTER TABLE app.chat_messages DROP COLUMN embedding_model")
    op.execute(
        "UPDATE app.document_chunks SET embedding_json = to_jsonb(embedding::real[]) "
        "WHERE embedding IS NOT NULL AND embedding_json IS NULL"
    )
    op.execute("DROP INDEX IF EXISTS app.ix_app_document_chunks_document_page")
    op.execute(
        "DO $$ DECLARE r record; BEGIN FOR r IN SELECT indexname FROM pg_indexes "
        "WHERE schemaname = 'app' AND indexname LIKE 'ix_app_document_chunks_hnsw_%' "
        "LOOP EXECUTE format('DROP INDEX app.%I', r.indexname); END LOOP; END $$"
    )
    for column in ("embedding_dims", "embedding_model", "embedding", "page"):
        op.execute(f"ALTER TABLE app.document_chunks DROP COLUMN {column}")
    op.execute("ALTER TABLE app.document_chunks RENAME COLUMN embedding_json TO embedding")
    op.execute("ALTER TABLE app.document_chunks ALTER COLUMN embedding SET NOT NULL")
