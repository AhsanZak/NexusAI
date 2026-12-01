"""Maximum chunks at upload, whole-content processing, upload readiness and chat memory."""

import asyncio
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from openpyxl import Workbook

from app.documents.excel_book import build_chunks, ingest_excel, read_workbook
from app.models.upload import UploadedDocument
from app.services import chat_memory, library

APEX = Path(__file__).parent / "fixtures" / "apextech_enterprise_rag_benchmark.xlsx"


def _workbook(sheets: dict[str, list[list[Any]]]) -> bytes:
    book = Workbook()
    book.remove(book.active)  # type: ignore[arg-type]
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()



def test_every_record_is_its_own_chunk_and_every_column_has_a_chunk() -> None:
    data = APEX.read_bytes()
    chunks, report = ingest_excel(APEX.name, data)
    frames = pd.read_excel(APEX, sheet_name=None)
    for name in ("Sales_Transactions", "Support_Tickets", "Customers_Master"):
        frame = frames[name]
        records = [c for c in chunks if f"Worksheet: {name}\n" in c and "excel-records" in c]
        columns = [c for c in chunks if f"Worksheet: {name}\n" in c and "excel-column" in c]
        assert len(records) == len(frame)
        assert all(chunk.count("Record row") == 1 for chunk in records)
        assert len(columns) == len(frame.columns)
    sales = next(item for item in report["sheets"] if item["name"] == "Sales_Transactions")
    assert sales["chunks"] >= 3200 + 16
    assert report["stored"] == len(chunks)


def test_a_column_chunk_is_described_from_every_row_not_a_sample() -> None:
    chunks, _report = ingest_excel(APEX.name, APEX.read_bytes())
    sales = pd.read_excel(APEX, sheet_name="Sales_Transactions")
    revenue = next(
        c for c in chunks
        if "Worksheet: Sales_Transactions\n" in c and "Column: Net_Revenue_USD\n" in c
    )
    assert f"Blank cells: {int(sales['Net_Revenue_USD'].isna().sum())}" in revenue
    assert f"max {sales['Net_Revenue_USD'].max():.10g}" in revenue
    status = next(
        c for c in chunks
        if "Worksheet: Sales_Transactions\n" in c and "Column: Order_Status\n" in c
    )
    for value, count in sales["Order_Status"].value_counts().items():
        assert f"{value} ({count})" in status
    assert f"Distinct values: {sales['Order_Status'].nunique()}" in status


def test_a_workbook_with_a_blank_column_and_a_blank_cell_keeps_both_in_the_chunks() -> None:
    data = _workbook({"Data": [["Id", "Note", "Empty"], [1, "a", None], [2, None, None]]})
    book = read_workbook("d.xlsx", data)
    chunks = build_chunks(book)
    empty = next(c for c in chunks if "Column: Empty\n" in c)
    assert "Blank cells: 2" in empty
    assert "Distinct values: 0" in empty
    assert sum("excel-records" in c for c in chunks) == 2










class _Report:
    def __init__(self, embedded: int, stored: int) -> None:
        self.embedded = embedded
        self.stored = stored


def _document() -> UploadedDocument:
    return SimpleNamespace(id=uuid.uuid4(), storage_name="x.xlsx", filename="x.xlsx")  # type: ignore[return-value]


def test_a_workbook_with_unembedded_passages_is_not_opened_for_chat(monkeypatch) -> None:
    monkeypatch.setattr(library, "_read_excel_report", lambda _name: _Report(10, 12))
    message = asyncio.run(library._excel_unready(_document()))
    assert message is not None
    assert "10 of 12 passages were embedded" in message


def test_a_workbook_with_missing_stored_chunks_is_not_opened_for_chat(monkeypatch) -> None:
    async def count(_id: uuid.UUID) -> int:
        return 7

    monkeypatch.setattr(library, "_read_excel_report", lambda _name: _Report(12, 12))
    monkeypatch.setattr(library, "count_chunks", count)
    message = asyncio.run(library._excel_unready(_document()))
    assert message is not None
    assert "7 of 12 passages are stored" in message


def test_a_fully_stored_workbook_is_ready(monkeypatch) -> None:
    async def count(_id: uuid.UUID) -> int:
        return 12

    monkeypatch.setattr(library, "_read_excel_report", lambda _name: _Report(12, 12))
    monkeypatch.setattr(library, "count_chunks", count)
    assert asyncio.run(library._excel_unready(_document())) is None


def test_a_failed_upload_step_removes_the_document_and_its_files(monkeypatch, tmp_path) -> None:
    removed: list[uuid.UUID] = []
    document = SimpleNamespace(id=uuid.uuid4())

    async def insert_document(*_args: object) -> Any:
        return document

    async def insert_chunks(*_args: object) -> None:
        return None

    async def delete_document(document_id: uuid.UUID) -> str:
        removed.append(document_id)
        return "gone"

    async def failing_knowledge(*_args: object) -> None:
        raise RuntimeError("profile could not be stored")

    async def embed(texts: list[str], **_kwargs: object) -> list[list[float]]:
        return [[0.1] for _ in texts]

    import app.repositories.excel_knowledge as knowledge

    monkeypatch.setattr(library, "_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(library, "embed_texts", embed)
    monkeypatch.setattr(library, "insert_document", insert_document)
    monkeypatch.setattr(library, "insert_chunks", insert_chunks)
    monkeypatch.setattr(library, "delete_document", delete_document)
    monkeypatch.setattr(knowledge, "store_knowledge", failing_knowledge)
    owner = SimpleNamespace(id=uuid.uuid4())
    with pytest.raises(RuntimeError, match="profile could not be stored"):
        asyncio.run(
            library.save_upload(owner, "d.xlsx", "x", APEX.read_bytes(), object(), "excel")  # type: ignore[arg-type]
        )
    assert removed == [document.id]
    assert list(tmp_path.iterdir()) == []



def _message(role: str, content: str, vector: list[float] | None) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role=role, content=content, embedding=vector)


def _chat(vectors: list[list[float] | None]) -> list[Any]:
    messages: list[Any] = []
    for index, vector in enumerate(vectors):
        messages.append(_message("user", f"question {index}", vector))
        messages.append(_message("assistant", f"answer {index}", vector))
    return messages


def _patch_embed(
    monkeypatch,
    question_vector: list[float] | None,
    backfill: list[float] | None = None,
):
    calls: list[list[str]] = []
    saved: dict[uuid.UUID, list[float]] = {}

    async def fake_embed(texts: list[str]) -> list[list[float]] | None:
        calls.append(texts)
        if question_vector is None:
            return None
        return [question_vector, *([backfill or question_vector] * (len(texts) - 1))]

    async def fake_save(vectors: dict[uuid.UUID, list[float]]) -> None:
        saved.update(vectors)

    monkeypatch.setattr(chat_memory, "embed_turns", fake_embed)
    monkeypatch.setattr(chat_memory, "save_message_embeddings", fake_save)
    return calls, saved


def test_a_short_chat_keeps_every_turn_and_needs_no_embedding(monkeypatch) -> None:
    calls, _saved = _patch_embed(monkeypatch, [1.0, 0.0])
    stored = _chat([[1.0, 0.0], [0.0, 1.0]])
    prior = asyncio.run(chat_memory.select_prior("next", stored))
    assert [turn["content"] for turn in prior] == [m.content for m in stored]
    assert calls == []


def test_an_older_turn_joins_the_recent_ones_only_when_the_question_is_close_to_it(
    monkeypatch,
) -> None:
    monkeypatch.setattr(chat_memory, "RECENT_EXCHANGES", 2)
    _patch_embed(monkeypatch, [1.0, 0.0])
    stored = _chat([[0.0, 1.0], [1.0, 0.0], [0.0, 1.0], [0.0, 1.0], [0.0, 1.0]])
    prior = asyncio.run(chat_memory.select_prior("about question 1", stored))
    contents = [turn["content"] for turn in prior]
    assert contents == [
        "question 1", "answer 1",
        "question 3", "answer 3", "question 4", "answer 4",
    ]
    assert "question 0" not in contents
    assert "question 2" not in contents


def test_an_unrelated_question_does_not_pull_in_older_turns_beyond_the_recent_window(
    monkeypatch,
) -> None:
    monkeypatch.setattr(chat_memory, "RECENT_EXCHANGES", 2)
    _patch_embed(monkeypatch, [1.0, 0.0])
    stored = _chat([[0.0, 1.0]] * 6)
    prior = asyncio.run(chat_memory.select_prior("something else", stored))
    assert [turn["content"] for turn in prior] == [
        "question 4", "answer 4", "question 5", "answer 5",
    ]


def test_old_messages_without_a_vector_are_embedded_and_saved(monkeypatch) -> None:
    monkeypatch.setattr(chat_memory, "RECENT_EXCHANGES", 2)
    calls, saved = _patch_embed(monkeypatch, [1.0, 0.0], backfill=[1.0, 0.0])
    stored = _chat([None, [0.0, 1.0], [0.0, 1.0], [0.0, 1.0]])
    prior = asyncio.run(chat_memory.select_prior("about question 0", stored))
    assert calls[0][0] == "about question 0"
    assert len(saved) == 2
    assert prior[0]["content"] == "question 0"


def test_when_embedding_is_unavailable_the_whole_chat_stays_in_the_prompt(monkeypatch) -> None:
    _patch_embed(monkeypatch, None)
    stored = _chat([[0.0, 1.0]] * 5)
    prior = asyncio.run(chat_memory.select_prior("anything", stored))
    assert len(prior) == len(stored)


def test_exchange_vectors_are_saved_for_both_messages_or_for_neither(monkeypatch) -> None:
    async def fake_embed(texts: list[str]) -> list[list[float]] | None:
        return [[1.0], [2.0]]

    monkeypatch.setattr(chat_memory, "embed_turns", fake_embed)
    assert asyncio.run(chat_memory.exchange_vectors("q", "a")) == ([1.0], [2.0])

    async def no_embed(texts: list[str]) -> list[list[float]] | None:
        return None

    monkeypatch.setattr(chat_memory, "embed_turns", no_embed)
    assert asyncio.run(chat_memory.exchange_vectors("q", "a")) == (None, None)


def test_a_question_and_its_answer_are_paired_even_when_saved_in_one_instant() -> None:
    stored = [
        _message("user", "q1", None), _message("assistant", "a1", None),
        _message("user", "q2", None), _message("assistant", "a2", None),
    ]
    paired = chat_memory.exchanges(stored)
    assert [[m.content for m in pair.messages] for pair in paired] == [["q1", "a1"], ["q2", "a2"]]


def test_a_low_similarity_question_still_sees_every_turn_in_the_recent_window(monkeypatch) -> None:
    calls, _saved = _patch_embed(monkeypatch, [1.0, 0.0])
    stored = _chat([[0.0, 1.0]] * chat_memory.RECENT_EXCHANGES)
    prior = asyncio.run(chat_memory.select_prior("what was my name", stored))
    assert [turn["content"] for turn in prior] == [m.content for m in stored]
    assert calls == []


def test_the_prompt_keeps_the_recent_turns_and_the_older_turns_matched_by_vector() -> None:
    from app.services.chat_context import append_prior

    prior = [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"turn {index}"}
        for index in range(24)
    ]
    base: list[dict[str, object]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "q"},
    ]
    messages = append_prior(base, prior)
    kept = [item["content"] for item in messages[1:-1]]
    assert kept == [f"turn {index}" for index in range(24)]


def test_the_intent_router_sees_every_selected_turn_shortened() -> None:
    from app.intent.router import _user_text

    prior = [{"role": "user", "content": "x" * 400}] + [
        {"role": "assistant", "content": f"later {index}"} for index in range(10)
    ]
    text = _user_text("what did I ask first?", prior)
    assert "user: " + "x" * 150 in text
    assert "x" * 151 not in text
    assert "later 9" in text
