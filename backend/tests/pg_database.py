"""A throwaway PostgreSQL database with the application's tables, for tests that need real SQL.

NEXUS_PGVECTOR_TEST_URL is a superuser URL of a server that has the `vector` extension, for
example postgresql+asyncpg://nexus:...@127.0.0.1:5434/postgres. Each test gets its own database,
dropped afterwards. Without the variable the tests that use it are skipped, not passed.
"""

import asyncio
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

URL = os.environ.get("NEXUS_PGVECTOR_TEST_URL")
needs_database = pytest.mark.skipif(not URL, reason="NEXUS_PGVECTOR_TEST_URL is not set")

# What the migrations add on top of the table definitions.
_EXTRA_SQL = (
    "CREATE INDEX ix_app_chat_messages_fts ON app.chat_messages "
    "USING gin (to_tsvector('simple', content))",
)


@contextmanager
def throwaway_database() -> Iterator[async_sessionmaker[AsyncSession]]:
    from app.models import (  # noqa: F401
        Base,
        access_grant,
        chat,
        excel_knowledge,
        llm_trace,
        memory,
        upload,
        user,
    )

    assert URL
    name = f"nexus_test_{uuid.uuid4().hex[:10]}"
    admin_url = make_url(URL)

    async def admin(statement: str) -> None:
        engine = create_async_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
        async with engine.connect() as connection:
            await connection.execute(text(statement))
        await engine.dispose()

    asyncio.run(admin(f'CREATE DATABASE "{name}"'))
    url = admin_url.set(database=name)

    async def prepare() -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.begin() as connection:
            await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS app"))
            await connection.run_sync(Base.metadata.create_all)
            for statement in _EXTRA_SQL:
                await connection.execute(text(statement))
        await engine.dispose()

    try:
        asyncio.run(prepare())
        # NullPool: a connection is opened and closed per use, so every test's own event loop
        # can use it.
        engine = create_async_engine(url, poolclass=NullPool)
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        asyncio.run(admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
