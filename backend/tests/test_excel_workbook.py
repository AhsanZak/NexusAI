"""The ERP workbook is indexed sheet by sheet and calculated from its rows."""

import inspect
import re
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
import structlog
from openpyxl import Workbook

from app.documents.excel_analysis import analyse_book, analyse_workbook
from app.documents.excel_book import ingest_excel, read_workbook, select_excel_chunks
from app.documents.extract import extract_upload
from app.models.upload import UploadedDocument
from app.models.user import User
from app.services.library import ask_document, can_view

FIXTURE = Path(__file__).parent / "fixtures" / "complex_erp_rag_test_workbook.xlsx"


@pytest.fixture(scope="module")
def workbook_bytes() -> bytes:
    return FIXTURE.read_bytes()


def test_every_worksheet_is_discovered(workbook_bytes: bytes) -> None:
    chunks, report = ingest_excel(FIXTURE.name, workbook_bytes)
    assert report["discovered"] == 9
    assert report["processed"] == 9
    assert report["failed_count"] == 0
    assert report["complete"] is True
    names = {sheet["name"] for sheet in report["sheets"]}
    assert names == {
        "START_HERE",
        "Sales",
        "Inventory",
        "HR",
        "Procurement",
        "Finance",
        "Targets",
        "Products",
        "Data_Dictionary",
    }
    assert set(report["searchable"]) == names
    assert all(sheet["chunks"] > 0 for sheet in report["sheets"])
    assert any("Worksheet: Inventory" in chunk for chunk in chunks)
    assert any("Worksheet: Products" in chunk for chunk in chunks)


def test_inventory_and_products_are_both_retrieved(workbook_bytes: bytes) -> None:
    chunks, _report = ingest_excel(FIXTURE.name, workbook_bytes)
    chosen = select_excel_chunks("Show the Inventory and Products data.", chunks)
    text = "\n".join(chunks[index] for index in chosen)
    assert "Worksheet: Inventory" in text
    assert "Worksheet: Products" in text


def test_inventory_joins_products_on_product_id(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, "Join Inventory and Products using Product_ID.")
    assert result.unavailable is False
    assert result.sheets == ["Inventory", "Products"]
    assert "Product_ID" in result.columns
    assert any(row.get("Preferred_Supplier") for row in result.rows)
    inventory = book.frame("Inventory")
    products = book.frame("Products")
    assert inventory is not None and products is not None
    expected = inventory.merge(products, on="Product_ID", how="inner")
    assert result.metrics["rows"] == len(expected)


def test_replenishment_cost_uses_the_rows_below_reorder(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(
        book,
        "Identify products below their reorder levels and calculate the replenishment cost.",
    )
    inventory = book.frame("Inventory")
    assert inventory is not None
    usable = inventory.dropna(subset=["On_Hand_Qty", "Reorder_Level"]).copy()
    short = usable[usable["On_Hand_Qty"] < usable["Reorder_Level"]]
    expected_cost = float(((short["Reorder_Level"] - short["On_Hand_Qty"]) * short["Unit_Cost_SAR"]).sum())  # noqa: E501
    assert result.unavailable is False
    assert "Inventory" in result.sheets
    assert "Products" in result.sheets
    assert result.metrics["rows"] == len(short)
    assert result.metrics["replenishment_cost"] == pytest.approx(expected_cost)
    assert any(row.get("Warehouse") == "Jeddah" and row.get("Product_ID") == "P1001" for row in result.rows)  # noqa: E501


def test_completed_sales_exclude_returned_and_cancelled(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, "Calculate the total completed sales.")
    sales = book.frame("Sales")
    assert sales is not None
    kept = sales[~sales["Transaction_Status"].isin(["Returned", "Cancelled"])]
    expected = float(pd.to_numeric(kept["Net_Revenue_SAR"], errors="coerce").sum())
    assert result.unavailable is False
    assert result.sheets == ["Sales"]
    assert result.metrics["sum"] == pytest.approx(expected)
    assert any("Returned" in item and "Cancelled" in item for item in result.assumptions)


def test_branch_sales_use_every_row_not_the_retrieved_subset(workbook_bytes: bytes) -> None:
    question = (
        "Calculate total completed sales revenue for each branch from January to November 2026. "
        "Show transaction count, quantity sold, average transaction value, gross profit "
        "and gross profit margin."
    )
    chunks, _report = ingest_excel(FIXTURE.name, workbook_bytes)
    retrieved_ids: list[str] = []
    for index in select_excel_chunks(question, chunks):
        retrieved_ids.extend(re.findall(r"Sales_ID: (\S+)", chunks[index]))
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    assert sales is not None
    assert 0 < len(retrieved_ids) < len(sales)

    with structlog.testing.capture_logs() as captured:
        result = analyse_book(book, question)

    assert result.unavailable is False
    assert result.sheets == ["Sales"]
    assert result.metrics["rows_read"] == len(sales)
    assert any(
        entry.get("rows_read") == len(sales) and entry.get("source") == "stored_workbook"
        for entry in captured
    )
    assert "complete filtered worksheet" in result.text

    kept = sales[~sales["Transaction_Status"].isin(["Returned", "Cancelled"])].copy()
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    kept = kept.loc[(parsed >= "2026-01-01") & (parsed < "2026-12-01")].copy()
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows_excluded"] == len(sales) - len(kept)

    spellings: dict[str, dict[str, int]] = {}
    for value in kept["Branch"].tolist():
        text = str(value).strip()
        spellings.setdefault(text.casefold(), {})
        spellings[text.casefold()][text] = spellings[text.casefold()].get(text, 0) + 1
    chosen = {
        key: sorted(options, key=lambda item: (-options[item], item))[0]
        for key, options in spellings.items()
    }
    kept["Branch"] = [chosen[str(value).strip().casefold()] for value in kept["Branch"]]
    assert any("riyadh" in item for item in result.issues)

    for branch, part in kept.groupby("Branch"):
        row = next(item for item in result.rows if item.get("Branch") == branch)
        revenue = pd.to_numeric(part["Net_Revenue_SAR"], errors="coerce")
        profit = pd.to_numeric(part["Gross_Profit_SAR"], errors="coerce")
        quantity = pd.to_numeric(part["Quantity"], errors="coerce")
        assert row["transaction_count"] == len(part)
        assert row["quantity_sold"] == pytest.approx(float(quantity.sum()))
        assert row["revenue"] == pytest.approx(float(revenue.sum()))
        assert row["average_transaction_value"] == pytest.approx(float(revenue.mean()))
        assert row["gross_profit"] == pytest.approx(float(profit.sum()))
        assert row["gross_profit_margin"] == pytest.approx(float(profit.sum() / revenue.sum()))

    subset = sales[sales["Sales_ID"].astype(str).isin(retrieved_ids)]
    subset_revenue = float(pd.to_numeric(subset["Net_Revenue_SAR"], errors="coerce").sum())
    full_revenue = float(sum(float(row["revenue"]) for row in result.rows))
    assert subset_revenue != pytest.approx(full_revenue)


def test_sales_are_compared_with_targets_by_branch_and_month(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, "Compare Sales against Targets by branch and month.")
    assert result.unavailable is False
    assert result.sheets == ["Sales", "Targets"]
    assert result.metrics["rows"] > 0
    assert {"Actual", "Target", "Variance"} <= set(result.rows[0])
    sales = book.frame("Sales")
    targets = book.frame("Targets")
    assert sales is not None and targets is not None
    done = sales[~sales["Transaction_Status"].isin(["Returned", "Cancelled"])].copy()
    done["Month"] = pd.to_datetime(done["Sale_Date"], errors="coerce").dt.to_period("M").astype(str)
    targets = targets.copy()
    targets["Month"] = pd.to_datetime(targets["Month"], errors="coerce").dt.to_period("M").astype(str)  # noqa: E501
    actual = done.groupby(["Branch", "Month"])["Net_Revenue_SAR"].sum()
    goal = targets.groupby(["Branch", "Month"])["Sales_Target_SAR"].sum()
    compared = pd.concat([actual.rename("Actual"), goal.rename("Target")], axis=1).dropna()
    assert result.metrics["variance"] == pytest.approx(float((compared["Actual"] - compared["Target"]).sum()))  # noqa: E501


def test_data_quality_findings_come_from_the_cells(workbook_bytes: bytes) -> None:
    result = analyse_workbook(
        FIXTURE.name,
        workbook_bytes,
        "Which missing values, inconsistent dates, and inconsistent supplier names are in this workbook?",  # noqa: E501
    )
    text = " ".join(result.issues)
    assert "Sales.Customer_ID" in text
    assert "Inventory.On_Hand_Qty" in text
    assert "Sale_Date" in text
    assert "TechNova" in text and "Tech Nova" in text
    assert result.unavailable is False


def test_a_missing_subject_is_not_invented(workbook_bytes: bytes) -> None:
    result = analyse_workbook(FIXTURE.name, workbook_bytes, "What is each employee's shoe size?")
    assert result.unavailable is True
    assert "Inventory" in result.text
    assert "shoe" not in result.text.lower() or "no worksheet" in result.text.lower()


def test_a_follow_up_keeps_the_branch_from_the_earlier_turn(workbook_bytes: bytes) -> None:
    result = analyse_workbook(
        FIXTURE.name,
        workbook_bytes,
        "How many units are on hand there?",
        prior=[{"role": "user", "content": "Look at the Jeddah warehouse in Inventory."}],
    )
    assert result.unavailable is False
    assert any("Jeddah" in item for item in result.assumptions)
    book = read_workbook(FIXTURE.name, workbook_bytes)
    inventory = book.frame("Inventory")
    assert inventory is not None
    jeddah = inventory[inventory["Warehouse"] == "Jeddah"]
    expected = float(pd.to_numeric(jeddah["On_Hand_Qty"], errors="coerce").sum())
    assert result.metrics["sum"] == pytest.approx(expected)


def test_excel_answers_stay_behind_the_document_grant() -> None:
    owner = User(
        id=uuid.uuid4(),
        email="owner@nexusai.local",
        display_name="Owner",
        password_hash="x",
        role="member",
    )
    member = User(
        id=uuid.uuid4(),
        email="member@nexusai.local",
        display_name="Member",
        password_hash="x",
        role="member",
    )
    document = UploadedDocument(
        owner_id=owner.id,
        filename="erp.xlsx",
        space="excel",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        storage_name="erp.xlsx",
        extracted_text="workbook",
        extractor="excel",
        embedding_kind="bge-m3",
        created_at=datetime.now(),
    )
    assert can_view(owner, document, set()) is True
    assert can_view(member, document, set()) is False
    source = inspect.getsource(ask_document)
    assert source.find("ensure_can_view") < source.find("_excel_findings")


def test_a_hidden_sheet_is_reported_and_a_blank_sheet_is_empty() -> None:
    workbook = Workbook()
    visible = workbook.active
    assert visible is not None
    visible.title = "Shown"
    visible.append(["Item", "Quantity"])
    visible.append(["Bolt", 2])
    hidden = workbook.create_sheet("Archive")
    hidden.sheet_state = "hidden"
    hidden.append(["Code"])
    hidden.append(["H1"])
    workbook.create_sheet("Blank")
    buffer = Path("/tmp/nexus-hidden.xlsx")
    workbook.save(buffer)
    _chunks, report = ingest_excel("stores.xlsx", buffer.read_bytes())
    by_name = {sheet["name"]: sheet for sheet in report["sheets"]}
    assert by_name["Archive"]["state"] == "hidden"
    assert "Archive" in report["hidden"]
    assert by_name["Archive"]["chunks"] > 0
    assert by_name["Blank"]["empty"] is True
    assert "Blank" in report["empty"]


def test_extract_upload_keeps_every_sheet_name(workbook_bytes: bytes) -> None:
    extracted = extract_upload(FIXTURE.name, workbook_bytes)
    assert extracted.extractor == "excel"
    for name in ("Inventory", "Products", "Sales", "Targets"):
        assert f"Worksheet: {name}" in extracted.text
