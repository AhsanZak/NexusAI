"""A failed calculation is mapped back onto stored columns before it is returned."""

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from app.core.config import get_settings
from app.documents.excel_analysis import (
    _best_sheet,
    _schema_tokens,
    analyse_book,
    mapping_failure,
    parse_recovery_plan,
    run_recovery_plan,
)
from app.documents.excel_book import read_workbook
from app.intent.classify import UserIntent
from app.services import library


def _book() -> object:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Sales_Transactions"
    sheet.append(["Order_Status", "Net_Revenue_USD", "Gross_Profit_USD"])
    sheet.append(["Delivered", 10, 4])
    sheet.append(["Delivered", 20, 6])
    sheet.append(["Delivered", 30, None])
    sheet.append(["Cancelled", 100, 40])
    tickets = workbook.create_sheet("Support_Tickets")
    tickets.append(["Status", "Priority"])
    tickets.append(["Delivered", "High"])
    tickets.append(["Open", "Low"])
    summary = workbook.create_sheet("Executive_Summary")
    summary.append(["Metric", "Value"])
    summary.append(["Delivered Net Revenue", 1])
    summary.append(["Delivered Gross Profit", 2])
    summary.append(["Delivered Orders", 3])
    buffer = BytesIO()
    workbook.save(buffer)
    return read_workbook("orders.xlsx", buffer.getvalue())


PLAN = """
{"sheet":"Sales_Transactions","filters":[{"column":"Order Status","value":"Delivered"}],
"sum_columns":["Net Revenue USD","Gross Profit USD"],"count":true,
"margin":{"profit":"Gross_Profit_USD","revenue":"Net_Revenue_USD"}}
"""
QUESTION = (
    "What is the total count of Delivered orders, total Delivered Net Revenue, "
    "total Delivered Gross Profit, and overall Gross Margin percentage across the entire dataset"
)


def test_a_mapped_plan_sums_only_the_named_status() -> None:
    book = _book()
    plan = parse_recovery_plan(PLAN)
    assert plan is not None
    result = run_recovery_plan(book, plan)
    assert result.failed is False
    assert result.metrics["count"] == 3
    assert result.metrics["rows_read"] == 4
    assert result.metrics["rows_kept"] == 3
    assert result.metrics["Net_Revenue_USD"] == 60
    assert result.metrics["Gross_Profit_USD"] == 10
    assert result.metrics["gross_profit_margin"] == pytest.approx(10 / 60 * 100)
    assert "not net profit" in result.text


def test_an_unknown_status_is_rejected_with_the_stored_values() -> None:
    book = _book()
    plan = parse_recovery_plan(PLAN.replace("Delivered", "Completed"))
    assert plan is not None
    result = run_recovery_plan(book, plan)
    assert result.failed is True
    assert "Completed" in result.text
    assert "Delivered" in result.text
    assert "60" not in result.text


def test_schema_tokens_drop_currency_and_separators() -> None:
    assert _schema_tokens("Net Revenue") == ["net", "revenue"]
    assert _schema_tokens("net_revenue_usd") == ["net", "revenue"]
    assert _schema_tokens("net revenue usd") == ["net", "revenue"]
    assert _schema_tokens("Order_Status") == ["order", "status"]
    assert _schema_tokens("Order_ID") == ["order"]


def test_spaced_names_calculate_delivered_rows() -> None:
    book = _book()
    assert _best_sheet(book, QUESTION) == "Sales_Transactions"
    result = analyse_book(book, QUESTION)
    assert result.failed is False
    assert result.sheets == ["Sales_Transactions"]
    assert result.metrics["transaction_count"] == 3
    assert result.metrics["rows_read"] == 4
    assert result.metrics["rows_kept"] == 3
    assert result.metrics["revenue"] == 60
    assert result.metrics["gross_profit"] == 10
    assert result.metrics["gross_profit_margin"] == pytest.approx(10 / 60 * 100)
    assert "Kept rows where Order_Status is Delivered." in result.text
    assert "not net profit" in result.text
    assert "100" not in result.text


def test_a_question_with_no_matching_column_still_fails() -> None:
    result = analyse_book(_book(), "Calculate the average shoe size.")
    assert result.failed is True
    assert "No populated worksheet matches" in result.text
    assert "60" not in result.text


def test_entire_dataset_uses_the_largest_sheet_when_nothing_matches() -> None:
    workbook = Workbook()
    large = workbook.active
    assert large is not None
    large.title = "Ledger"
    large.append(["Amount"])
    for amount in (1, 2, 3, 4):
        large.append([amount])
    small = workbook.create_sheet("Notes")
    small.append(["Amount"])
    small.append([100])
    buffer = BytesIO()
    workbook.save(buffer)
    book = read_workbook("ledger.xlsx", buffer.getvalue())
    question = "What is the total across the entire dataset?"
    assert _best_sheet(book, question) == "Ledger"
    result = analyse_book(book, question)
    assert result.failed is False
    assert result.sheets == ["Ledger"]
    assert result.metrics["sum"] == 10
    assert "most rows" in result.text


def test_equal_sized_sheets_are_not_guessed() -> None:
    workbook = Workbook()
    first = workbook.active
    assert first is not None
    first.title = "Alpha"
    first.append(["Amount"])
    first.append([1])
    first.append([2])
    second = workbook.create_sheet("Beta")
    second.append(["Amount"])
    second.append([3])
    second.append([4])
    buffer = BytesIO()
    workbook.save(buffer)
    book = read_workbook("tie.xlsx", buffer.getvalue())
    assert _best_sheet(book, "What is the total across the entire dataset?") is None


def test_retry_reads_the_failure_and_uses_the_second_mapping(monkeypatch) -> None:
    book = _book()
    failure = mapping_failure(book, "No populated worksheet matches that calculation.")
    calls = {"count": 0}

    async def fake_intent(question: str, prior: list[dict[str, str]] | None) -> UserIntent:
        assert prior is not None
        assert prior[-1]["role"] == "assistant"
        assert "Analytical execution failed" in prior[-1]["content"]
        return UserIntent("lookup", "Document lookup", "Read the document.", True)

    async def fake_complete(messages: list[dict[str, str]], **_kwargs: object) -> SimpleNamespace:
        calls["count"] += 1
        assert "Failed result" in messages[-1]["content"]
        if calls["count"] == 1:
            return SimpleNamespace(status="success", response_text='{"sheet":"Missing"}')
        return SimpleNamespace(status="success", response_text=PLAN)

    monkeypatch.setattr(library, "resolve_intent", fake_intent)
    monkeypatch.setattr(library, "complete", fake_complete)
    result = asyncio.run(
        library.retry_failed_analysis(book, QUESTION, None, failure, get_settings())
    )
    assert calls["count"] == 2
    assert result.failed is False
    assert result.metrics["count"] == 3
    assert "Attempt 2 of 3" in result.text


def test_three_unmapped_replies_do_not_invent_a_total(monkeypatch) -> None:
    book = _book()
    failure = mapping_failure(book, "No populated worksheet matches that calculation.")
    calls = {"count": 0}

    async def fake_intent(_question: str, _prior: list[dict[str, str]] | None) -> UserIntent:
        return UserIntent("lookup", "Document lookup", "Read the document.", True)

    async def fake_complete(_messages: list[dict[str, str]], **_kwargs: object) -> SimpleNamespace:
        calls["count"] += 1
        return SimpleNamespace(status="success", response_text="I cannot tell.")

    monkeypatch.setattr(library, "resolve_intent", fake_intent)
    monkeypatch.setattr(library, "complete", fake_complete)
    result = asyncio.run(
        library.retry_failed_analysis(book, QUESTION, None, failure, get_settings())
    )
    assert calls["count"] == 3
    assert result.failed is True
    assert "60" not in result.text
