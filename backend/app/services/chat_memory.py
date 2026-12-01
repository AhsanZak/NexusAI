"""Match a new question to this chat's earlier turns with the same embedding model.

Each saved message keeps a vector. The recent exchanges always stay in the prompt, as before,
because a question such as "what was my name?" or "and for 2025?" does not look like the turn
it refers to (their vectors are only about 0.4 similar). The vectors add recall: an older
exchange that has fallen out of the recent window rejoins the prompt when the new question is
close to it, so a long chat can still be asked about its early turns.
"""

import math
import uuid
from dataclasses import dataclass, field
from typing import Protocol

import structlog

from app.core.config import get_settings
from app.documents.ollama_embed import EmbeddingError, embed_texts
from app.repositories.chat import save_message_embeddings

log = structlog.get_logger(__name__)

RECENT_EXCHANGES = 8
RELATED_EXCHANGES = 4
RELATED_SCORE = 0.5
_EMBED_CHARS = 4000


class StoredMessage(Protocol):
    id: uuid.UUID
    role: str
    content: str
    embedding: list[float] | None


@dataclass
class Exchange:
    messages: list[StoredMessage] = field(default_factory=list)

    @property
    def turns(self) -> list[dict[str, str]]:
        return [{"role": item.role, "content": item.content} for item in self.messages]


async def embed_turns(texts: list[str]) -> list[list[float]] | None:
    """Vectors for chat text, or None when the embedding server cannot be reached."""
    settings = get_settings()
    try:
        return await embed_texts(
            [text[:_EMBED_CHARS] or " " for text in texts],
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
        )
    except EmbeddingError as exc:
        log.warning("chat_memory_unavailable", error=str(exc))
        return None


async def exchange_vectors(
    question: str,
    answer: str,
) -> tuple[list[float] | None, list[float] | None]:
    """The question and answer vectors to save beside the two messages."""
    vectors = await embed_turns([question, answer])
    if vectors is None:
        return None, None
    return vectors[0], vectors[1]


def exchanges(stored: list[StoredMessage]) -> list[Exchange]:
    """Group the saved messages into question and answer pairs, oldest first."""
    grouped: list[Exchange] = []
    for message in stored:
        if message.role == "user" or not grouped:
            grouped.append(Exchange([message]))
        else:
            grouped[-1].messages.append(message)
    return grouped


def cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return sum(a * b for a, b in zip(left, right, strict=True)) / norm if norm else 0.0


async def select_prior(question: str, stored: list[StoredMessage]) -> list[dict[str, str]]:
    """The earlier turns of this chat that the new question can depend on."""
    pairs = exchanges(stored)
    everything = [turn for pair in pairs for turn in pair.turns]
    if len(pairs) <= RECENT_EXCHANGES:
        return everything
    older, recent = pairs[:-RECENT_EXCHANGES], pairs[-RECENT_EXCHANGES:]
    missing = [item for pair in older for item in pair.messages if item.embedding is None]
    texts = [question, *(item.content for item in missing)]
    vectors = await embed_turns(texts)
    if vectors is None:
        return everything
    query = vectors[0]
    backfilled = {item.id: vector for item, vector in zip(missing, vectors[1:], strict=True)}
    await save_message_embeddings(backfilled)
    scored: list[tuple[float, int]] = []
    for position, pair in enumerate(older):
        best = max(
            (cosine(query, item.embedding or backfilled[item.id]) for item in pair.messages),
            default=0.0,
        )
        scored.append((best, position))
    related = sorted((item for item in scored if item[0] >= RELATED_SCORE), reverse=True)[
        :RELATED_EXCHANGES
    ]
    chosen = sorted(position for _score, position in related)
    log.info(
        "chat_memory_match",
        exchanges=len(pairs),
        recent=len(recent),
        related=len(chosen),
        best_older_score=round(max((score for score, _ in scored), default=0.0), 3),
    )
    return [turn for position in chosen for turn in older[position].turns] + [
        turn for pair in recent for turn in pair.turns
    ]
