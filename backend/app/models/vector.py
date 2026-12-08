"""The pgvector `vector` column type, so embeddings are stored as native vectors, not JSON."""

from typing import Any

from sqlalchemy import cast
from sqlalchemy.types import UserDefinedType


def to_literal(values: list[float]) -> str:
    return "[" + ",".join(repr(float(value)) for value in values) + "]"


def from_literal(text: str) -> list[float]:
    body = text.strip()[1:-1]
    return [float(part) for part in body.split(",")] if body else []


class Vector(UserDefinedType[list[float]]):
    """A `vector` of any dimension. The dimension of each row is the generated column
    `embedding_dims`, so rows made by different embedding models can sit in one table and the
    HNSW index for each dimension is a partial index."""

    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "vector"

    def bind_processor(self, dialect: Any):
        def process(value: list[float] | None) -> str | None:
            if value is None:
                return None
            return to_literal(value)

        return process

    def bind_expression(self, bindvalue: Any):
        return cast(bindvalue, self)

    def result_processor(self, dialect: Any, coltype: Any):
        def process(value: str | None) -> list[float] | None:
            if value is None:
                return None
            return from_literal(value)

        return process
