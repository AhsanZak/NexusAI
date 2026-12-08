"""Chunk vectors are native pgvector vectors, searched and filtered inside PostgreSQL.

The storage tests need a PostgreSQL server that has the `vector` extension (see pg_database.py)
and are skipped, not passed, without NEXUS_PGVECTOR_TEST_URL.
"""

import asyncio
import math
import random
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.documents.vectors import page_of
from app.models.vector import Vector, from_literal, to_literal
from app.repositories import uploads
from pg_database import needs_database, throwaway_database

MODEL = "model-a"

# --- no database needed ----------------------------------------------------------------------


def test_a_vector_survives_the_text_form_pgvector_reads_and_writes() -> None:
    values = [0.5, -1.25, 3.0, 1e-07, -2.5e-05, 0.1]
    assert from_literal(to_literal(values)) == values
    assert to_literal([1.0, 2.0]) == "[1.0,2.0]"
    assert from_literal("[]") == []
    assert from_literal(" [1,2.5] ") == [1.0, 2.5]


def test_the_vector_type_has_no_fixed_dimension() -> None:
    assert Vector().get_col_spec() == "vector"


def test_the_page_comes_from_the_label_chunking_gave_the_chunk() -> None:
    assert page_of("[Page 7 · Fees]\ntext") == 7
    assert page_of("[Page 12]\ntext") == 12
    assert page_of("no label here") is None
    assert page_of("text [Page 3] in the middle") is None


def test_each_dimension_is_searched_as_the_type_its_index_is_on() -> None:
    assert uploads.vector_kind(1024) == "vector"
    assert uploads.vector_kind(2000) == "vector"
    assert uploads.vector_kind(2001) == "halfvec"
    assert uploads.vector_kind(4000) == "halfvec"
    statement = uploads._search_statement(1024, by_page=False, exact=False).text
    assert "embedding::vector(1024)" in statement and "embedding_dims = 1024" in statement
    wide = uploads._search_statement(3072, by_page=False, exact=False).text
    assert "embedding::halfvec(3072)" in wide


# --- PostgreSQL ------------------------------------------------------------------------------


@pytest.fixture
def database(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[], async_sessionmaker[AsyncSession]]]:
    with throwaway_database() as factory:
        monkeypatch.setattr(uploads, "SessionLocal", factory)
        # The set of dimensions that already have an index is remembered by the process.
        monkeypatch.setattr(uploads, "_indexed_dims", set())
        yield lambda: factory


async def _owner(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    from app.models.user import User

    person = User(
        id=uuid.uuid4(),
        email=f"owner-{uuid.uuid4().hex[:6]}@example.test",
        display_name="Owner",
        password_hash="x",
        role="member",
    )
    async with factory() as session:
        session.add(person)
        await session.commit()
    return person.id


async def _document(owner: uuid.UUID, name: str = "doc.pdf") -> uuid.UUID:
    document = await uploads.insert_document(
        owner, name, "application/pdf", f"{uuid.uuid4().hex}.pdf", "text", "pdf", "bge-m3", "pdf"
    )
    return document.id


def _unit(rng: random.Random, dims: int) -> list[float]:
    values = [rng.uniform(-1, 1) for _ in range(dims)]
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


@needs_database
def test_a_stored_chunk_keeps_its_vector_page_model_and_dimension(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        vector = [0.25, -0.5, 0.125, 1.0, 0.0, 2.0, -3.0, 0.75]
        await uploads.insert_chunks(document, [(0, "[Page 4 · Fees]\nbody", vector)], MODEL)

        async with factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT embedding::text, page, embedding_model, embedding_dims "
                        "FROM app.document_chunks WHERE document_id = :id"
                    ),
                    {"id": document},
                )
            ).one()
        assert from_literal(row[0]) == pytest.approx(vector)
        assert (row[1], row[2], row[3]) == (4, MODEL, 8)

    asyncio.run(run())


@needs_database
def test_loading_chunks_does_not_load_their_vectors(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(1)
        await uploads.insert_chunks(
            document, [(i, f"[Page {i}]\nbody {i}", _unit(rng, 8)) for i in range(5)], MODEL
        )
        chunks = await uploads.chunks_for(document)
        assert [chunk.chunk_index for chunk in chunks] == [0, 1, 2, 3, 4]
        assert all("embedding" in inspect(chunk).unloaded for chunk in chunks)
        assert [chunk.page for chunk in chunks] == [0, 1, 2, 3, 4]

    asyncio.run(run())


@needs_database
def test_the_database_ranking_matches_an_independent_cosine_calculation(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(7)
        stored = [_unit(rng, 8) for _ in range(40)]
        await uploads.insert_chunks(
            document, [(i, f"[Page {i % 5 + 1}]\nbody", vec) for i, vec in enumerate(stored)], MODEL
        )
        query = _unit(rng, 8)

        hits = await uploads.search_chunks([document], query, MODEL, limit=6)

        expected = sorted(range(40), key=lambda i: _cosine(stored[i], query), reverse=True)[:6]
        assert [hit.chunk_index for hit in hits] == expected
        for hit in hits:
            assert hit.score == pytest.approx(_cosine(stored[hit.chunk_index], query), abs=1e-5)
        assert [hit.page for hit in hits] == [i % 5 + 1 for i in expected]

    asyncio.run(run())


@needs_database
def test_only_the_documents_the_caller_passes_are_searched(database: Any) -> None:
    async def run() -> None:
        factory = database()
        owner = await _owner(factory)
        allowed, forbidden = await _document(owner, "a.pdf"), await _document(owner, "b.pdf")
        rng = random.Random(3)
        query = _unit(rng, 8)
        # The forbidden document holds the single closest chunk of all.
        await uploads.insert_chunks(forbidden, [(0, "[Page 1]\nsecret", query)], MODEL)
        await uploads.insert_chunks(
            allowed, [(i, f"[Page {i + 1}]\nbody", _unit(rng, 8)) for i in range(6)], MODEL
        )
        hits = await uploads.search_chunks([allowed], query, MODEL, limit=10)
        assert len(hits) == 6
        both = await uploads.search_chunks([allowed, forbidden], query, MODEL, limit=1)
        assert both[0].score == pytest.approx(1.0, abs=1e-6)
        assert await uploads.search_chunks([], query, MODEL) == []

    asyncio.run(run())


@needs_database
def test_vectors_of_another_model_or_dimension_are_never_compared(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(5)
        query = _unit(rng, 8)
        await uploads.insert_chunks(document, [(0, "[Page 1]\nright", _unit(rng, 8))], MODEL)
        await uploads.insert_chunks(document, [(1, "[Page 2]\nother model", query)], "model-b")
        await uploads.insert_chunks(document, [(2, "[Page 3]\nother size", _unit(rng, 6))], MODEL)

        hits = await uploads.search_chunks([document], query, MODEL, limit=10)
        assert [hit.chunk_index for hit in hits] == [0]
        other = await uploads.search_chunks([document], _unit(rng, 6), MODEL, limit=10)
        assert [hit.chunk_index for hit in other] == [2]
        assert await uploads.search_chunks([document], _unit(rng, 5), MODEL) == []

    asyncio.run(run())


@needs_database
def test_a_search_can_be_limited_to_pages_and_still_fills_the_limit(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(11)
        await uploads.insert_chunks(
            document,
            [(i, f"[Page {i % 10 + 1}]\nbody", _unit(rng, 8)) for i in range(100)],
            MODEL,
        )
        query = _unit(rng, 8)
        hits = await uploads.search_chunks([document], query, MODEL, limit=6, pages=[3, 4])
        assert len(hits) == 6
        assert {hit.page for hit in hits} <= {3, 4}
        everything = await uploads.search_chunks([document], query, MODEL, limit=100)
        wanted = [hit for hit in everything if hit.page in {3, 4}][:6]
        assert [hit.chunk_index for hit in hits] == [hit.chunk_index for hit in wanted]

    asyncio.run(run())


async def _plan(factory: Any, statement: Any, params: dict[str, Any], *, wide: bool) -> str:
    async with factory() as session:
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        await session.execute(text("SET LOCAL enable_bitmapscan = off"))
        if wide:
            await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        rows = await session.execute(text("EXPLAIN " + statement.text), params)
        return "\n".join(row[0] for row in rows)


def _params(documents: list[uuid.UUID], query: list[float]) -> dict[str, Any]:
    return {
        "query": to_literal(query),
        "ids": [str(item) for item in documents],
        "model": MODEL,
        "limit": 6,
    }


@needs_database
def test_a_new_dimension_gets_its_own_hnsw_index_and_the_planner_uses_it(database: Any) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(13)
        await uploads.insert_chunks(
            document, [(i, f"[Page {i + 1}]\nbody", _unit(rng, 12)) for i in range(60)], MODEL
        )
        async with factory() as session:
            names = (
                await session.execute(
                    text("SELECT indexname FROM pg_indexes WHERE indexname LIKE '%hnsw%'")
                )
            ).scalars()
            assert "ix_app_document_chunks_hnsw_12" in set(names)
            await session.execute(text("ANALYZE app.document_chunks"))
            await session.commit()
        plan = await _plan(
            factory,
            uploads._search_statement(12, by_page=False, exact=False),
            _params([document], _unit(rng, 12)),
            wide=True,
        )
        assert "ix_app_document_chunks_hnsw_12" in plan

    asyncio.run(run())


@needs_database
def test_a_search_over_a_few_documents_is_exact_and_never_goes_through_the_hnsw_index(
    database: Any,
) -> None:
    async def run() -> None:
        factory = database()
        document = await _document(await _owner(factory))
        rng = random.Random(17)
        await uploads.insert_chunks(
            document, [(i, f"[Page {i + 1}]\nbody", _unit(rng, 12)) for i in range(60)], MODEL
        )
        plan = await _plan(
            factory,
            uploads._search_statement(12, by_page=False, exact=True),
            _params([document], _unit(rng, 12)),
            wide=False,
        )
        assert "hnsw" not in plan
        assert "document_chunks" in plan

    asyncio.run(run())


@needs_database
def test_a_wide_search_uses_the_index_and_finds_the_closest_chunks(database: Any) -> None:
    async def run() -> None:
        factory = database()
        owner = await _owner(factory)
        rng = random.Random(19)
        documents = [await _document(owner, f"{n}.pdf") for n in range(30)]
        for number, document in enumerate(documents):
            await uploads.insert_chunks(
                document,
                [(i, f"[Page {i + 1}]\nbody {number}", _unit(rng, 12)) for i in range(20)],
                MODEL,
            )
        queries = [_unit(rng, 12) for _ in range(5)]
        found = 0
        for query in queries:
            exact = await uploads.search_chunks(documents, query, MODEL, limit=6, exact=True)
            wide = await uploads.search_chunks(documents, query, MODEL, limit=6, exact=False)
            assert len(wide) == 6
            # A hit does not name its document, so hits are matched by their (unique) score.
            found += len({round(h.score, 6) for h in exact} & {round(h.score, 6) for h in wide})
        # HNSW is approximate. On 600 vectors with ef_search 100 it should find nearly all.
        assert found >= 5 * 6 - 2

    asyncio.run(run())


@needs_database
def test_the_search_is_exact_for_a_few_documents_and_indexed_for_many(
    database: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    modes: list[bool] = []
    real = uploads._search_statement

    def record(dims: int, by_page: bool, exact: bool = True) -> Any:
        modes.append(exact)
        return real(dims, by_page, exact)

    monkeypatch.setattr(uploads, "_search_statement", record)

    async def run() -> None:
        factory = database()
        owner = await _owner(factory)
        rng = random.Random(23)
        documents = [
            await _document(owner, f"{n}.pdf") for n in range(uploads._EXACT_DOCUMENTS + 1)
        ]
        await uploads.insert_chunks(documents[0], [(0, "[Page 1]\nbody", _unit(rng, 8))], MODEL)
        query = _unit(rng, 8)
        await uploads.search_chunks(documents[: uploads._EXACT_DOCUMENTS], query, MODEL)
        await uploads.search_chunks(documents, query, MODEL)
        await uploads.search_chunks(documents, query, MODEL, exact=True)

    asyncio.run(run())
    assert modes == [True, False, True]
