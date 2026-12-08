"""A passage in another language is translated for the prompt, and the stored text is left alone."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from app.documents import translate
from app.documents.translate import (
    TranslationError,
    TranslationUnavailable,
    chat_language,
    language_of,
    translate_passage,
)
from app.intent.classify import intent_by_name
from app.models.upload import UploadedDocument
from app.services import library

ARABIC = "يسر صندوق تنمية الموارد البشرية دعوتكم لحضور الملتقى"
ARABIC_TWO = "فندق فوكو في مدينة الرياض"
ENGLISH = "The fund is pleased to invite you to the forum"
TABLE = "| الاسم | القيمة |\n|---|---|\n| فندق | فوكو |"


class _Server:
    """A stand-in for Ollama's /api/chat that translates from a table and records what it got."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[dict[str, Any]] = []
        self.answers: dict[str, str] = {}
        self.status = 200
        self.reply: dict[str, Any] | None = None
        self.merge = False
        real = httpx.AsyncClient
        monkeypatch.setattr(
            translate.httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(self.handle), **kw),
        )
        translate._cache.clear()

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "no"})
        if self.reply is not None:
            return httpx.Response(200, json=self.reply)
        prompt = body["messages"][0]["content"]
        text = prompt.split("\n\n\n", 1)[1]
        if self.merge and "\n\n" in text:
            return httpx.Response(200, json={"message": {"content": "one blob"}, "done": True})
        parts = [self.answers.get(part, f"EN[{part}]") for part in text.split("\n\n")]
        content = "\n\n".join(parts)
        return httpx.Response(200, json={"message": {"content": content}, "done": True})

    def texts(self) -> list[str]:
        return [
            request["messages"][0]["content"].split("\n\n\n", 1)[1] for request in self.requests
        ]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    return _Server(monkeypatch)


def _go(text: str, target: str = "en", **kw: Any):
    return asyncio.run(
        translate_passage(text, target, base_url="http://ollama", model="translator", timeout=5)
    )


# --- languages ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "language"),
    [
        (ARABIC, "ar"),
        ("فندق voco في الرياض", "ar"),
        (ENGLISH, "en"),
        ("比亞迪停止提供充電服務", "zh"),
        ("максимальная мощность двигателя", "ru"),
        ("こんにちは せかい", "ja"),
        ("2026 10:00 - 4:00", None),
        ("", None),
    ],
)
def test_the_language_is_read_from_the_script(text: str, language: str | None) -> None:
    assert language_of(text) == language


def test_the_chat_language_is_the_language_the_person_writes_in() -> None:
    assert chat_language("where is the hotel?") == "en"
    assert chat_language("أين يقع الفندق؟") == "ar"
    earlier = [{"role": "user", "content": "أين الفندق"}, {"role": "assistant", "content": "x"}]
    assert chat_language("12", earlier) == "ar"
    assert chat_language("12", None) == "en"


# --- translating a passage ------------------------------------------------------------------


def test_arabic_paragraphs_are_translated_and_the_rest_is_kept(server: _Server) -> None:
    text = f"[Page 1 · Invitation]\n{ARABIC}\n\n{ENGLISH}\n\nHRDFKSA\n\n{TABLE}\n\n{ARABIC_TWO}"
    result = _go(text)
    assert result.text == (
        f"[Page 1 · Invitation]\nEN[{ARABIC}]\n\n{ENGLISH}\n\nHRDFKSA\n\n{TABLE}"
        f"\n\nEN[{ARABIC_TWO}]"
    )
    assert (result.translated, result.tables, result.source) == (2, 1, {"ar"})
    assert server.texts() == [ARABIC, ARABIC_TWO]
    prompt = server.requests[0]["messages"][0]["content"]
    assert "Arabic (ar) to English (en) translator" in prompt
    assert server.requests[0]["options"]["temperature"] == 0


def test_english_is_translated_to_arabic_when_the_chat_is_in_arabic(server: _Server) -> None:
    result = _go(f"{ENGLISH}\n\n{ARABIC}", target="ar")
    assert result.text == f"EN[{ENGLISH}]\n\n{ARABIC}"
    assert "English (en) to Arabic (ar) translator" in server.requests[0]["messages"][0]["content"]


def test_consecutive_paragraphs_go_together_and_come_back_apart(server: _Server) -> None:
    result = _go(f"{ARABIC}\n\n{ARABIC_TWO}")
    assert len(server.requests) == 1 and result.translated == 2
    assert result.text == f"EN[{ARABIC}]\n\nEN[{ARABIC_TWO}]"


def test_a_long_passage_is_sent_in_batches_that_stay_small(server: _Server) -> None:
    paragraphs = [f"{ARABIC} {number}" for number in range(60)]
    result = _go("\n\n".join(paragraphs))
    assert len(server.requests) > 1
    assert all(len(text) <= translate._BATCH_CHARS + 200 for text in server.texts())
    assert result.translated == 60 and result.text.count("EN[") == 60


def test_a_model_that_merges_paragraphs_is_asked_one_paragraph_at_a_time(
    server: _Server,
) -> None:
    server.merge = True
    result = _go(f"{ARABIC}\n\n{ARABIC_TWO}")
    assert result.text == f"EN[{ARABIC}]\n\nEN[{ARABIC_TWO}]"
    assert len(server.requests) == 3


def test_a_passage_already_in_the_chat_language_is_not_sent_anywhere(server: _Server) -> None:
    result = _go(f"{ENGLISH}\n\n10:00 - 4:00")
    assert server.requests == []
    assert result.text == f"{ENGLISH}\n\n10:00 - 4:00" and result.translated == 0


def test_the_same_passage_is_translated_once(server: _Server) -> None:
    _go(ARABIC)
    _go(ARABIC)
    assert len(server.requests) == 1


def test_a_title_that_mixes_arabic_and_english_lines_is_translated(server: _Server) -> None:
    title = "صندوق تنمية\nالموارد البشرية\nHUMAN RESOURCES\nDEVELOPMENT FUND"
    result = _go(title)
    assert server.texts() == [title] and result.text == f"EN[{title}]"
    assert result.source == {"ar"}


def test_one_arabic_word_and_a_date_line_are_translated(server: _Server) -> None:
    result = _go("للتسجيل\n\n15-14-13\nديسمبر 2026")
    assert result.translated == 2 and server.texts() == ["للتسجيل\n\n15-14-13\nديسمبر 2026"]


def test_an_arabic_sentence_that_only_names_a_brand_is_not_translated_to_arabic(
    server: _Server,
) -> None:
    sentence = f"{ARABIC} في فندق IHG"
    result = _go(sentence, target="ar")
    assert server.requests == [] and result.text == sentence


def test_an_english_word_alone_is_translated_but_an_acronym_is_not(server: _Server) -> None:
    result = _go("Registration\n\nHRDFKSA\n\nB2B", target="ar")
    assert server.texts() == ["Registration"]
    assert result.text == "EN[Registration]\n\nHRDFKSA\n\nB2B"


def test_a_page_marker_and_a_lone_handle_are_never_translated(server: _Server) -> None:
    result = _go(f"## Page 3\n\nHRDFKSA\n\n{ARABIC}", target="ar")
    assert server.requests == [] and result.text == f"## Page 3\n\nHRDFKSA\n\n{ARABIC}"


# --- failures are raised, not hidden ----------------------------------------------------------


def test_a_missing_model_is_unavailable_not_an_empty_translation(server: _Server) -> None:
    server.status = 404
    with pytest.raises(TranslationUnavailable, match="translator is not installed"):
        _go(ARABIC)


@pytest.mark.parametrize(
    "reply",
    [
        {"message": {"content": "  "}, "done": True},
        {"message": {"content": "cut off"}, "done": True, "done_reason": "length"},
        {"unexpected": True},
    ],
)
def test_an_empty_or_cut_off_translation_is_an_error(
    server: _Server, reply: dict[str, Any]
) -> None:
    server.reply = reply
    with pytest.raises(TranslationError):
        _go(ARABIC)


def test_a_server_error_is_an_error(server: _Server) -> None:
    server.status = 500
    with pytest.raises(TranslationError, match="HTTP 500"):
        _go(ARABIC)


def test_an_unreachable_server_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        translate.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(refuse), **kw),
    )
    translate._cache.clear()
    with pytest.raises(TranslationUnavailable, match="could not be reached"):
        _go(ARABIC)


# --- the document chat ---------------------------------------------------------------------


def _ask(monkeypatch: pytest.MonkeyPatch, text: str, question: str, *, model: str = "translator"):
    document = UploadedDocument(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        filename="invitation.pdf",
        space="pdf",
        media_type="application/pdf",
        storage_name="invitation.pdf",
        extracted_text=text,
        extractor="pymupdf+ollama-vl",
        embedding_kind="bge-m3",
        created_at=datetime.now(),
    )
    sent: list[list[dict[str, Any]]] = []

    async def allowed(*_args: object) -> None:
        return None

    async def get(_id: uuid.UUID) -> UploadedDocument:
        return document

    async def none(*_args: object, **_kwargs: object) -> list[object]:
        return []

    async def empty(*_args: object, **_kwargs: object) -> str:
        return ""

    async def complete(messages: list[dict[str, Any]], **_kwargs: object):
        sent.append(messages)
        return SimpleNamespace(response_text="ok", status="success", error_message=None)

    for name, value in {
        "ensure_can_view": allowed,
        "get_document": get,
        "_current_chunks": none,
        "_rank": none,
        "_pdf_context": empty,
        "complete": complete,
    }.items():
        monkeypatch.setattr(library, name, value)
    settings = get_settings().model_copy(update={"ollama_translation_model": model})
    monkeypatch.setattr(library, "get_settings", lambda: settings)
    answer = asyncio.run(
        library.ask_document(
            SimpleNamespace(id=document.owner_id),
            document.id,
            question,
            intent=intent_by_name("lookup"),
        )
    )
    return answer, sent, document


def test_an_arabic_document_is_given_to_the_model_in_english(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    text = f"## Page 1\n\n{ARABIC}\n\n{ARABIC_TWO}"
    answer, sent, document = _ask(monkeypatch, text, "where is the hotel?")
    system = sent[0][0]["content"]
    assert f"EN[{ARABIC}]" in system and ARABIC not in system.replace(f"EN[{ARABIC}]", "")
    assert "Write the answer in English." in system
    assert document.extracted_text == text
    assert answer.excerpts[0].content == text
    step = next(step for step in answer.steps if step.title == "Passages translated")
    assert "from Arabic to English with translator" in step.detail
    assert "original text is unchanged" in step.detail


def test_an_english_document_is_given_to_the_model_in_arabic(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    answer, sent, _ = _ask(monkeypatch, f"{ENGLISH}\n\nThe fund is here today", "أين الفندق؟")
    system = sent[0][0]["content"]
    assert "EN[" in system and "Write the answer in Arabic." in system
    assert any(step.title == "Passages translated" for step in answer.steps)
    assert "English (en) to Arabic (ar)" in server.requests[0]["messages"][0]["content"]


def test_a_failed_translation_is_shown_and_the_original_is_still_given(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    server.status = 404
    answer, sent, _ = _ask(monkeypatch, ARABIC, "where is the hotel?")
    failed = next(step for step in answer.steps if step.title == "Translation failed")
    assert failed.status == "failed" and "not installed" in failed.detail
    assert ARABIC in sent[0][0]["content"] and answer.status == "success"


def test_the_step_can_be_turned_off(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    answer, sent, _ = _ask(monkeypatch, ARABIC, "where is the hotel?", model="")
    assert server.requests == [] and ARABIC in sent[0][0]["content"]
    assert not any("ranslat" in step.title for step in answer.steps)


def test_a_document_already_in_the_chat_language_costs_no_translation(
    monkeypatch: pytest.MonkeyPatch, server: _Server
) -> None:
    answer, _, _ = _ask(monkeypatch, f"{ENGLISH} today", "where is the hotel?")
    assert server.requests == []
    assert not any("ranslat" in step.title for step in answer.steps)
