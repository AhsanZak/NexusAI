"""A question being answered goes before background enrichment on the shared GPU."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.services import library, pdf_enrichment


def _model(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def complete(messages, **_kwargs):
        calls.append(messages[1]["content"])
        return SimpleNamespace(status="success", response_text='{"summary": "x"}')

    monkeypatch.setattr(pdf_enrichment, "complete", complete)
    monkeypatch.setattr(pdf_enrichment, "_CHAT_POLL_SECONDS", 0.01)
    return calls


def _enrich():
    return pdf_enrichment._ask("system", "part one", SimpleNamespace())


def test_enrichment_runs_at_once_when_no_question_is_being_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _model(monkeypatch)
    assert asyncio.run(_enrich()) == {"summary": "x"} and calls == ["part one"]


def test_enrichment_waits_while_a_question_is_answered_then_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _model(monkeypatch)

    async def scenario() -> tuple[list[str], list[str]]:
        async with pdf_enrichment.chat_in_progress():
            task = asyncio.create_task(_enrich())
            await asyncio.sleep(0.1)
            during = list(calls)
        await asyncio.wait_for(task, 2)
        return during, list(calls)

    during, after = asyncio.run(scenario())
    assert during == [] and after == ["part one"]


def test_the_hold_ends_even_when_the_answer_fails() -> None:
    async def scenario() -> int:
        with pytest.raises(RuntimeError):
            async with pdf_enrichment.chat_in_progress():
                raise RuntimeError("model down")
        return pdf_enrichment._chats_open

    assert asyncio.run(scenario()) == 0


def test_two_questions_at_once_hold_enrichment_until_both_are_done() -> None:
    async def scenario() -> list[int]:
        seen: list[int] = []
        async with pdf_enrichment.chat_in_progress():
            async with pdf_enrichment.chat_in_progress():
                seen.append(pdf_enrichment._chats_open)
            seen.append(pdf_enrichment._chats_open)
        seen.append(pdf_enrichment._chats_open)
        return seen

    assert asyncio.run(scenario()) == [2, 1, 0]


@pytest.mark.parametrize("fails", [False, True])
def test_a_document_question_holds_enrichment_for_the_whole_answer(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    held: list[int] = []

    async def answer(*_args: object) -> str:
        held.append(pdf_enrichment._chats_open)
        if fails:
            raise RuntimeError("boom")
        return "answered"

    monkeypatch.setattr(library, "_answer_document", answer)

    async def ask():
        return await library.ask_document(SimpleNamespace(), None, "q")  # type: ignore[arg-type]

    if fails:
        with pytest.raises(RuntimeError):
            asyncio.run(ask())
    else:
        assert asyncio.run(ask()) == "answered"
    assert held == [1] and pdf_enrichment._chats_open == 0
