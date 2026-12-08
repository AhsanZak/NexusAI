"""Owner notes are indexed and chosen per question, and answers report the steps behind them."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import Workbook

from app.api import chat as chat_api
from app.api import library as library_api
from app.api.auth import current_user
from app.documents.ollama_embed import EmbeddingError
from app.models.user import User
from app.repositories import excel_knowledge, uploads
from app.schemas.library import LibraryAskResponse
from app.services import excel_notes, library
from app.services.excel_notes import (
    NOTE_CHARS,
    TooManyNotes,
    UnknownSheet,
    note_line,
    select_notes,
)

DOCUMENT = uuid.uuid4()
OWNER = uuid.uuid4()


def _note(position: int, body: str = "x", vector: list[float] | None = None, **extra: Any):
    return {
        "id": str(uuid.UUID(int=position + 1)),
        "kind": "formula",
        "title": f"Note {position}",
        "body": body,
        "sheet": "",
        "created_by": "owner@nexusai.local",
        "indexed": vector is not None,
        "embedding_model": "bge-m3" if vector is not None else None,
        "created_at": f"2026-12-01T10:0{position}:00+00:00",
        "updated_at": f"2026-12-01T10:0{position}:00+00:00",
        "embedding": vector,
        **extra,
    }


def _serve(monkeypatch, notes: list[dict[str, Any]]) -> None:
    async def notes_for(document_id, *, vectors=False):
        return notes

    monkeypatch.setattr(excel_notes, "notes_for", notes_for)


def _embed_question(monkeypatch, vector: list[float] | None) -> None:
    async def embed(texts, *, base_url, model):
        if vector is None:
            raise EmbeddingError("down")
        return [vector]

    monkeypatch.setattr(excel_notes, "embed_texts", embed)


def test_a_note_is_written_with_its_type_and_worksheet() -> None:
    assert (
        note_line({"kind": "formula", "title": "Margin", "body": "a / b", "sheet": "Sales"})
        == "[Calculation] Margin (worksheet Sales): a / b"
    )
    assert (
        note_line({"kind": "context", "title": "Units", "body": "US dollars", "sheet": ""})
        == "[Context] Units: US dollars"
    )


def test_every_note_is_used_while_they_fit(monkeypatch) -> None:
    notes = [_note(0, "short"), _note(1, "also short", [1.0, 0.0]), _note(2, "third")]
    _serve(monkeypatch, notes)
    _embed_question(monkeypatch, None)
    chosen = asyncio.run(select_notes(DOCUMENT, "anything"))
    assert [note["title"] for note in chosen.used] == ["Note 0", "Note 1", "Note 2"]
    assert chosen.total == 3 and chosen.left_out == 0 and chosen.ranked is False


def test_too_many_notes_are_ranked_by_closeness_to_the_question(monkeypatch) -> None:
    big = "y" * (NOTE_CHARS // 2 - 100)
    notes = [
        _note(0, big, [1.0, 0.0, 0.0]),
        _note(1, big, [0.0, 1.0, 0.0]),
        _note(2, big, [0.0, 0.0, 1.0]),
        _note(3, big),
    ]
    _serve(monkeypatch, notes)
    _embed_question(monkeypatch, [0.0, 0.1, 1.0])
    chosen = asyncio.run(select_notes(DOCUMENT, "third topic"))
    assert [note["title"] for note in chosen.used][0] == "Note 2"
    assert len(chosen.used) == 2
    assert chosen.ranked is True
    assert chosen.unindexed_left_out == 1
    assert chosen.unmatched_left_out == 1
    assert chosen.left_out == 2 and chosen.total == 4


def test_without_the_embedding_server_the_newest_indexed_notes_are_used(monkeypatch) -> None:
    big = "y" * (NOTE_CHARS // 2 - 100)
    notes = [_note(position, big, [1.0, 0.0]) for position in range(3)]
    _serve(monkeypatch, notes)
    _embed_question(monkeypatch, None)
    chosen = asyncio.run(select_notes(DOCUMENT, "q"))
    assert [note["title"] for note in chosen.used] == ["Note 2", "Note 1"]
    assert chosen.ranked is False and chosen.unmatched_left_out == 1


def test_a_workbook_without_notes_selects_nothing(monkeypatch) -> None:
    _serve(monkeypatch, [])
    chosen = asyncio.run(select_notes(DOCUMENT, "q"))
    assert chosen.used == [] and chosen.total == 0 and chosen.lines() == []


def test_editing_a_note_indexes_it_again_and_checks_the_worksheet(monkeypatch) -> None:
    current = _note(0, "old body", [1.0], sheet="Sales")
    _serve(monkeypatch, [current])
    embedded: list[tuple[str, str, str, str]] = []
    saved: list[tuple[dict[str, str], list[float] | None, str | None]] = []

    async def embed_note(title, body, sheet, kind):
        embedded.append((title, body, sheet, kind))
        return [0.5, 0.5], "bge-m3"

    async def change(document_id, note_id, fields, vector, model):
        saved.append((fields, vector, model))
        return {**current, **fields}

    async def knowledge(document_id):
        return {"manifest": {"sheets": [{"name": "Sales"}, {"name": "Stock"}]}}

    monkeypatch.setattr(excel_notes, "embed_note", embed_note)
    monkeypatch.setattr(excel_notes, "change_note", change)
    monkeypatch.setattr(excel_notes, "knowledge_for", knowledge)
    note_id = uuid.UUID(current["id"])

    asyncio.run(excel_notes.update_note(DOCUMENT, note_id, {"body": "new body", "title": None}))
    assert embedded == [("Note 0", "new body", "Sales", "formula")]
    assert saved[0][0] == {
        "kind": "formula",
        "title": "Note 0",
        "body": "new body",
        "sheet": "Sales",
    }
    assert saved[0][1] == [0.5, 0.5]

    asyncio.run(excel_notes.update_note(DOCUMENT, note_id, {"sheet": "Stock"}))
    with pytest.raises(UnknownSheet):
        asyncio.run(excel_notes.update_note(DOCUMENT, note_id, {"sheet": "Missing"}))
    assert asyncio.run(excel_notes.update_note(DOCUMENT, uuid.uuid4(), {"body": "x"})) is None


def test_a_note_for_a_missing_worksheet_or_over_the_limit_is_refused(monkeypatch) -> None:
    async def knowledge(document_id):
        return {"manifest": {"sheets": [{"name": "Sales"}]}}

    monkeypatch.setattr(excel_notes, "knowledge_for", knowledge)
    _serve(monkeypatch, [])
    with pytest.raises(UnknownSheet):
        asyncio.run(excel_notes.create_note(DOCUMENT, "formula", "t", "b", "Nope", "a@b"))
    _serve(monkeypatch, [_note(0)] * excel_notes.MAX_NOTES)
    with pytest.raises(TooManyNotes):
        asyncio.run(excel_notes.create_note(DOCUMENT, "formula", "t", "b", "Sales", "a@b"))


def test_a_note_is_still_saved_when_the_embedding_server_is_down(monkeypatch) -> None:
    async def knowledge(document_id):
        return {"manifest": {"sheets": []}}

    stored: dict[str, Any] = {}

    async def add(document_id, kind, title, body, sheet, actor, vector, model):
        stored.update(vector=vector, model=model, title=title)
        return {"id": "n"}

    _embed_question(monkeypatch, None)
    _serve(monkeypatch, [])
    monkeypatch.setattr(excel_notes, "knowledge_for", knowledge)
    monkeypatch.setattr(excel_notes, "add_note", add)
    asyncio.run(excel_notes.create_note(DOCUMENT, "context", "Units", "US dollars", "", "a@b"))
    assert stored == {"vector": None, "model": None, "title": "Units"}


def test_reindex_embeds_only_the_notes_without_a_vector(monkeypatch) -> None:
    notes = [_note(0, "kept", [1.0]), _note(1, "pending one"), _note(2, "pending two")]
    _serve(monkeypatch, notes)
    texts: list[list[str]] = []
    saved: dict[uuid.UUID, list[float]] = {}

    async def embed(batch, *, base_url, model):
        texts.append(batch)
        return [[float(index)] for index, _ in enumerate(batch)]

    async def save(document_id, vectors, model):
        saved.update(vectors)

    monkeypatch.setattr(excel_notes, "embed_texts", embed)
    monkeypatch.setattr(excel_notes, "save_note_vectors", save)
    assert asyncio.run(excel_notes.reindex(DOCUMENT)) == {"indexed": 2, "failed": 0}
    assert len(texts[0]) == 2 and "pending one" in texts[0][0]
    assert set(saved) == {uuid.UUID(notes[1]["id"]), uuid.UUID(notes[2]["id"])}


def test_reindex_reports_a_failure_instead_of_claiming_success(monkeypatch) -> None:
    _serve(monkeypatch, [_note(0, "pending")])
    _embed_question(monkeypatch, None)
    assert asyncio.run(excel_notes.reindex(DOCUMENT)) == {"indexed": 0, "failed": 1}


def _user(role: str = "member", user_id: uuid.UUID | None = None) -> User:
    return User(
        id=user_id or uuid.uuid4(),
        email="someone@nexusai.local",
        display_name="Someone",
        password_hash="x",
        role=role,
    )


@pytest.fixture
def api(client, monkeypatch):
    def sign_in(user: User) -> None:
        client.app.dependency_overrides[current_user] = lambda: user

    async def can_view(user, document_id):
        return None

    async def get_document(document_id):
        return SimpleNamespace(id=document_id, owner_id=OWNER)

    monkeypatch.setattr(library, "ensure_can_view", can_view)
    monkeypatch.setattr(uploads, "get_document", get_document)
    sign_in(_user(user_id=OWNER))
    client.sign_in = sign_in
    yield client
    client.app.dependency_overrides.clear()


def test_the_owner_sees_the_notes_and_which_are_not_indexed(api, monkeypatch) -> None:
    async def notes_for(document_id, *, vectors=False):
        return [_note(0, "a", [1.0]), _note(1, "b")]

    monkeypatch.setattr(excel_knowledge, "notes_for", notes_for)
    body = api.get(f"/api/v1/library/{DOCUMENT}/notes").json()
    assert body["can_edit"] is True and body["unindexed"] == 1
    assert [note["indexed"] for note in body["notes"]] == [True, False]
    assert all("embedding" not in note for note in body["notes"])


def test_a_viewer_can_read_the_notes_but_not_change_them(api, monkeypatch) -> None:
    async def notes_for(document_id, *, vectors=False):
        return [_note(0, "a", [1.0])]

    async def create(*args):
        raise AssertionError("a viewer must not create notes")

    monkeypatch.setattr(excel_knowledge, "notes_for", notes_for)
    monkeypatch.setattr(library_api, "create_note", create)
    api.sign_in(_user())
    assert api.get(f"/api/v1/library/{DOCUMENT}/notes").json()["can_edit"] is False
    payload = {"kind": "formula", "title": "t", "body": "b"}
    assert api.post(f"/api/v1/library/{DOCUMENT}/notes", json=payload).status_code == 403
    note = uuid.uuid4()
    assert (
        api.patch(f"/api/v1/library/{DOCUMENT}/notes/{note}", json={"title": "x"}).status_code
        == 403
    )
    assert api.delete(f"/api/v1/library/{DOCUMENT}/notes/{note}").status_code == 403
    assert api.post(f"/api/v1/library/{DOCUMENT}/notes/reindex").status_code == 403


def test_a_note_is_validated_before_it_is_saved(api, monkeypatch) -> None:
    seen: list[tuple[Any, ...]] = []

    async def create(document_id, kind, title, body, sheet, actor):
        seen.append((kind, title, body, sheet, actor))
        if sheet == "Missing":
            raise UnknownSheet(sheet)
        return _note(0, body, [1.0], title=title)

    monkeypatch.setattr(library_api, "create_note", create)
    url = f"/api/v1/library/{DOCUMENT}/notes"
    assert api.post(url, json={"kind": "other", "title": "t", "body": "b"}).status_code == 422
    assert api.post(url, json={"kind": "formula", "title": "", "body": "b"}).status_code == 422
    assert (
        api.post(url, json={"kind": "formula", "title": "t", "body": "x" * 4001}).status_code == 422
    )
    missing = api.post(url, json={"kind": "formula", "title": "t", "body": "b", "sheet": "Missing"})
    assert missing.status_code == 422 and "Missing" in missing.json()["detail"]
    ok = api.post(
        url, json={"kind": "formula", "title": "  Margin  ", "body": " a / b ", "sheet": ""}
    )
    assert ok.status_code == 201 and ok.json()["indexed"] is True
    assert seen[-1][:4] == ("formula", "Margin", "a / b", "")


def test_changing_and_deleting_a_note_that_does_not_exist_is_a_404(api, monkeypatch) -> None:
    async def update(document_id, note_id, changes):
        return None

    async def remove(document_id, note_id):
        return False

    monkeypatch.setattr(library_api, "update_note", update)
    monkeypatch.setattr(excel_knowledge, "remove_note", remove)
    base = f"/api/v1/library/{DOCUMENT}/notes/{uuid.uuid4()}"
    assert api.patch(base, json={"title": "x"}).status_code == 404
    assert api.delete(base).status_code == 404


def test_only_the_fields_that_were_sent_are_changed(api, monkeypatch) -> None:
    received: list[dict[str, Any]] = []

    async def update(document_id, note_id, changes):
        received.append(changes)
        return _note(0, "b", [1.0])

    monkeypatch.setattr(library_api, "update_note", update)
    url = f"/api/v1/library/{DOCUMENT}/notes/{uuid.uuid4()}"
    assert api.patch(url, json={"body": " new "}).status_code == 200
    assert received == [{"body": "new"}]


def _response(steps: list[dict[str, Any]], status: str = "success") -> LibraryAskResponse:
    return LibraryAskResponse(
        conversation_id=uuid.uuid4(),
        document_id=DOCUMENT,
        filename="orders.xlsx",
        status=status,
        answer="42",
        error_message=None,
        intent="analytics",
        intent_label="Structured analytics",
        excerpts=[],
        steps=steps,
    )


def _prepared(memory: str = "") -> library_api._PreparedAsk:
    return library_api._PreparedAsk(
        "Smart Ollama",
        SimpleNamespace(),
        uuid.uuid4(),
        [],
        SimpleNamespace(name="analytics", label="Structured analytics"),
        memory,
    )


def _lines(reply) -> list[dict[str, Any]]:
    return [json.loads(line) for line in reply.iter_lines() if line]


def test_the_stream_reports_each_step_then_the_saved_answer(api, monkeypatch) -> None:
    saved: list[Any] = []
    received: list[str] = []

    async def prepare(user, document_id, body):
        return _prepared("USER PROFILE\nPrefers tables")

    async def ask(
        user, document_id, prompt, settings, prior, conversation_id, intent, trail, memory=""
    ):
        received.append(memory)
        trail.add("Workbook opened", "3 of 3 worksheets read.")
        await asyncio.to_thread(
            trail.from_thread,
            {
                "title": "SQL query ran",
                "detail": "1 row returned.",
                "status": "done",
                "code": "SELECT 1",
            },
        )
        trail.add("Result checked", "The figure 42.")
        return _response(trail.steps)

    async def save(user, document_id, prepared, body, result):
        saved.append([step.title for step in result.steps])

    monkeypatch.setattr(library_api, "_prepare_ask", prepare)
    monkeypatch.setattr(library_api, "ask_document", ask)
    monkeypatch.setattr(library_api, "_save_exchange", save)
    with api.stream(
        "POST", f"/api/v1/library/{DOCUMENT}/ask/stream", json={"prompt": "q"}
    ) as reply:
        assert reply.status_code == 200
        assert reply.headers["content-type"].startswith("application/x-ndjson")
        events = _lines(reply)
    assert [event["type"] for event in events] == ["step", "step", "step", "done"]
    assert [event["step"]["title"] for event in events[:3]] == [
        "Workbook opened",
        "SQL query ran",
        "Result checked",
    ]
    assert events[1]["step"]["code"] == "SELECT 1"
    done = events[3]["answer"]
    assert done["answer"] == "42" and [step["title"] for step in done["steps"]] == [
        "Workbook opened",
        "SQL query ran",
        "Result checked",
    ]
    assert saved == [["Workbook opened", "SQL query ran", "Result checked"]]
    assert received == ["USER PROFILE\nPrefers tables"]


def test_a_failure_during_the_stream_is_sent_as_an_error_event(api, monkeypatch) -> None:
    async def prepare(user, document_id, body):
        return _prepared()

    async def ask(*args, **kwargs):
        raise library.DocumentAccessError("orders.xlsx")

    monkeypatch.setattr(library_api, "_prepare_ask", prepare)
    monkeypatch.setattr(library_api, "ask_document", ask)
    with api.stream(
        "POST", f"/api/v1/library/{DOCUMENT}/ask/stream", json={"prompt": "q"}
    ) as reply:
        events = _lines(reply)
    assert events == [
        {
            "type": "error",
            "status": 403,
            "detail": "An admin has not granted this account access to that document",
        }
    ]


def test_a_chat_that_cannot_be_opened_fails_before_the_stream_starts(api, monkeypatch) -> None:
    async def prepare(user, document_id, body):
        raise library_api.ConversationNotFound

    monkeypatch.setattr(library_api, "_prepare_ask", prepare)
    reply = api.post(f"/api/v1/library/{DOCUMENT}/ask/stream", json={"prompt": "q"})
    assert reply.status_code == 404 and reply.json()["detail"] == "That chat was not found"


def test_the_saved_steps_come_back_with_the_chat_history(api, monkeypatch) -> None:
    conversation = uuid.uuid4()
    steps = [
        {"title": "Workbook opened", "detail": "3 worksheets", "status": "done", "code": None},
        {"title": "Calculation failed", "detail": "boom", "status": "failed", "code": "x"},
    ]

    def row(role: str, content: str, saved: list[dict[str, Any]] | None):
        return SimpleNamespace(
            id=uuid.uuid4(),
            role=role,
            content=content,
            model_name="Smart Ollama",
            intent="analytics",
            created_at=datetime.now(UTC),
            steps=saved,
            images=None,
            document_id=None,
        )

    async def conversation_for(user_id, conversation_id):
        return SimpleNamespace(document_id=None)

    async def messages_for(conversation_id):
        return [row("user", "q", None), row("assistant", "a", steps)]

    monkeypatch.setattr(chat_api, "conversation_for", conversation_for)
    monkeypatch.setattr(chat_api, "messages_for", messages_for)
    turns = api.get(f"/api/v1/chat/history?conversation_id={conversation}").json()
    assert turns[0]["steps"] == []
    assert [step["title"] for step in turns[1]["steps"]] == [
        "Workbook opened",
        "Calculation failed",
    ]
    assert turns[1]["steps"][1]["status"] == "failed"
    assert turns[1]["steps"][0]["duration_ms"] is None


def test_the_calculation_tables_of_a_stored_workbook_are_listed(api, monkeypatch, tmp_path) -> None:
    book = Workbook()
    orders = book.active
    orders.title = "Customer Orders"
    orders.append(["Status", "Amount"])
    for position in range(5):
        orders.append(["Delivered", position])
    book.create_sheet("Customers").append(["Tier"])
    book["Customers"].append(["Gold"])
    stream = BytesIO()
    book.save(stream)
    path = tmp_path / "orders.xlsx"
    path.write_bytes(stream.getvalue())

    async def get_document(document_id):
        return SimpleNamespace(
            id=document_id, owner_id=OWNER, filename="orders.xlsx", storage_name="orders.xlsx"
        )

    monkeypatch.setattr(uploads, "get_document", get_document)
    monkeypatch.setattr(library, "_upload_dir", lambda: tmp_path)
    body = api.get(f"/api/v1/library/{DOCUMENT}/knowledge/tables").json()
    assert body["engine"] == "PandasAI"
    assert {table["table"] for table in body["tables"]} == {"customer_orders", "customers"}
    orders = next(table for table in body["tables"] if table["table"] == "customer_orders")
    assert orders["rows"] == 5 and [c["name"] for c in orders["columns"]][0] == "Status"
