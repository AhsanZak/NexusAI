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

from app.documents.excel_analysis import _best_sheet, _date_window, analyse_book, analyse_workbook
from app.documents.excel_book import ingest_excel, read_workbook, select_excel_chunks
from app.documents.excel_intelligence import discover_links
from app.documents.excel_records import prefers_existing_calculation, retrieve_records
from app.documents.extract import extract_upload
from app.models.upload import UploadedDocument
from app.models.user import User
from app.services.library import ask_document, can_view, explanation_messages, uses_model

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
        entry.get("rows_read") == len(sales) and entry.get("source") == "complete_worksheet"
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
        margin = float(profit.sum() / revenue.sum()) * 100
        assert row["gross_profit_margin"] == pytest.approx(margin)

    subset = sales[sales["Sales_ID"].astype(str).isin(retrieved_ids)]
    subset_revenue = float(pd.to_numeric(subset["Net_Revenue_SAR"], errors="coerce").sum())
    full_revenue = float(sum(float(row["revenue"]) for row in result.rows))
    assert subset_revenue != pytest.approx(full_revenue)


SALES_QUESTION = (
    "Calculate total completed sales revenue for each branch from January to November 2026. "
    "For each branch, provide total completed sales revenue, number of completed transactions, "
    "total quantity sold, average transaction value, gross profit, and gross profit margin percentage. "  # noqa: E501
    "Exclude Returned and Cancelled transactions. Show the results in a comparison table and "
    "identify the highest-revenue branch."
)
HR_QUESTION = (
    "Using the HR and Finance worksheets, prepare a department-level analysis for the company. "
    "Calculate the current employee headcount for each department, counting only employees with "
    "Active status. For each department, retrieve its total budget and actual expenditure from "
    "the Finance worksheet. Calculate the remaining budget and budget utilization percentage. "
    "Calculate actual expenditure per active employee. Identify the department with the highest "
    "headcount, the highest actual expenditure, and the highest budget utilization. Identify "
    "departments that have exceeded their allocated budget. Provide a consolidated company-wide "
    "total for active employees, budget, actual expenditure, and remaining budget. Join the "
    "worksheets using Department. Do not count inactive employees. Do not invent values for "
    "missing departments or financial records. Clearly identify any missing or unmatched "
    "department values."
)


def _completed_sales(sales: pd.DataFrame) -> pd.DataFrame:
    kept = sales[~sales["Transaction_Status"].isin(["Returned", "Cancelled"])].copy()
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept["Sale_Date"], errors="coerce", dayfirst=True))
    return kept.loc[(parsed >= "2026-01-01") & (parsed < "2026-12-01")].copy()


def test_naming_riyadh_for_grouping_does_not_filter_to_one_row(workbook_bytes: bytes) -> None:
    question = (
        "Calculate total completed sales revenue for each branch from January to November 2026. "
        "For each branch provide total completed sales revenue, number of completed transactions, "
        "total quantity sold, average transaction value, gross profit and gross profit margin. "
        "Exclude Returned and Cancelled transactions. Group Riyadh and riyadh as the same branch. "
        "Present a comparison table and identify the highest-revenue branch."
    )
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    assert sales is not None
    prior = [
        {"role": "user", "content": "Show sales for Jeddah only."},
        {"role": "assistant", "content": "Jeddah was the branch in the previous answer."},
    ]
    result = analyse_book(book, question, prior)
    kept = _completed_sales(sales)
    assert result.failed is False
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows_kept"] != 1
    assert result.metrics["groups"] == 3
    assert not any(note.startswith("Limited Branch") for note in result.assumptions)
    assert any("riyadh" in item for item in result.issues)
    folded = kept.copy()
    folded["Branch"] = folded["Branch"].astype(str).str.strip().str.casefold()
    assert set(folded["Branch"]) == {"riyadh", "dammam", "jeddah"}
    assert sum(int(row["transaction_count"]) for row in result.rows) == len(kept)


def test_an_explicit_branch_request_still_filters(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    assert sales is not None
    result = analyse_book(
        book,
        "Calculate total completed sales revenue for Dammam only from January to November 2026.",
    )
    dammam = _completed_sales(sales)
    dammam = dammam[dammam["Branch"].astype(str).str.casefold().eq("dammam")]
    assert result.failed is False
    assert any("Limited Branch to Dammam" in note for note in result.assumptions)
    assert result.metrics["rows_kept"] == len(dammam)


def test_explicit_exclude_uses_every_completed_sale(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    assert sales is not None
    chunks, _report = ingest_excel(FIXTURE.name, workbook_bytes)
    retrieved = []
    for index in select_excel_chunks(SALES_QUESTION, chunks):
        retrieved.extend(re.findall(r"Sales_ID: (\S+)", chunks[index]))
    assert len(retrieved) < len(sales)
    with structlog.testing.capture_logs() as captured:
        result = analyse_book(book, SALES_QUESTION)
    kept = _completed_sales(sales)
    assert result.failed is False
    assert result.reconciliation == "passed"
    assert result.analytical is True
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows_kept"] != 558
    assert result.metrics["groups"] == kept["Branch"].astype(str).str.casefold().nunique()
    assert any(entry.get("rows_kept") == len(kept) and entry.get("path") == "structured_analytics" for entry in captured)  # noqa: E501
    text_dates = sales[sales["Sale_Date"].map(lambda value: isinstance(value, str))]
    assert len(text_dates) == 1
    assert text_dates.iloc[0]["Sales_ID"] in set(kept["Sales_ID"])
    assert "text-formatted dates" in result.text
    folded = kept.copy()
    folded["Branch"] = folded["Branch"].astype(str).str.strip().str.casefold()
    for key, part in folded.groupby("Branch"):
        row = next(item for item in result.rows if str(item["Branch"]).casefold() == key)
        revenue = pd.to_numeric(part["Net_Revenue_SAR"], errors="coerce")
        profit = pd.to_numeric(part["Gross_Profit_SAR"], errors="coerce")
        quantity = pd.to_numeric(part["Quantity"], errors="coerce")
        assert row["transaction_count"] == len(part)
        assert row["revenue"] == pytest.approx(float(revenue.sum()))
        assert row["quantity_sold"] == pytest.approx(float(quantity.sum()))
        assert row["gross_profit"] == pytest.approx(float(profit.sum()))
        assert row["average_transaction_value"] == pytest.approx(float(revenue.sum()) / len(part))
        margin = float(profit.sum() / revenue.sum()) * 100
        assert row["gross_profit_margin"] == pytest.approx(margin)
    prompt = explanation_messages(SALES_QUESTION, result.text)[0]["content"]
    assert "Sales_ID:" not in prompt
    assert str(result.metrics["rows_kept"]) in prompt
    assert "Do not recompute" in prompt


def test_hr_and_finance_use_both_complete_worksheets(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    hr = book.frame("HR")
    finance = book.frame("Finance")
    assert hr is not None and finance is not None
    result = analyse_book(book, HR_QUESTION)
    active = hr[hr["Employment_Status"].astype(str).str.casefold().eq("active")]
    assert result.failed is False
    assert result.reconciliation == "passed"
    assert set(result.sheets) == {"HR", "Finance"}
    assert result.metrics["rows_read"] == len(hr)
    assert result.metrics["finance_rows"] == len(finance)
    assert result.metrics["rows_kept"] == len(active)
    assert result.metrics["rows_excluded"] == len(hr) - len(active)
    missing = int(active["Department"].map(lambda value: value is None or str(value).strip() in {"", "nan"}).sum())  # noqa: E501
    assert result.metrics["missing_department_employees"] == missing
    assert "no department" in " ".join(result.issues).lower()
    company_budget = float(pd.to_numeric(finance["Budget_SAR"], errors="coerce").sum())
    company_actual = float(pd.to_numeric(finance["Actual_Expense_SAR"], errors="coerce").sum())
    assert result.metrics["company_budget"] == pytest.approx(company_budget)
    assert result.metrics["company_actual"] == pytest.approx(company_actual)
    assert result.metrics["company_remaining"] == pytest.approx(company_budget - company_actual)
    utilization = company_actual / company_budget * 100
    assert result.metrics["company_utilization"] == pytest.approx(utilization)
    assert f"{company_budget:,.2f}" in result.text
    assert f"{company_actual:,.2f}" in result.text
    assert f"{company_budget - company_actual:,.2f}" in result.text
    assert f"{utilization:,.2f}%" in result.text
    assert "e+" not in result.text.lower()
    assert "7,268,000" not in result.text
    grouped = (
        finance.groupby("Department")[["Budget_SAR", "Actual_Expense_SAR"]]
        .sum()
    )
    headcount = (
        active[active["Department"].notna()]
        .groupby(active.loc[active["Department"].notna(), "Department"].astype(str))
        .size()
    )
    assert sum(float(row["budget"]) for row in result.rows if row["budget"] is not None) == pytest.approx(company_budget)  # noqa: E501
    assert sum(float(row["actual_expenditure"]) for row in result.rows if row["actual_expenditure"] is not None) == pytest.approx(company_actual)  # noqa: E501
    for department, amounts in grouped.iterrows():
        row = next(item for item in result.rows if item["Department"] == department)
        assert row["budget"] == pytest.approx(float(amounts["Budget_SAR"]))
        assert row["actual_expenditure"] == pytest.approx(float(amounts["Actual_Expense_SAR"]))
        assert row["remaining_budget"] == pytest.approx(float(amounts["Budget_SAR"] - amounts["Actual_Expense_SAR"]))  # noqa: E501
        assert row["budget_utilization"] == pytest.approx(
            float(amounts["Actual_Expense_SAR"] / amounts["Budget_SAR"] * 100)
        )
        assert row["active_headcount"] == int(headcount[department])
        assert row["expenditure_per_active_employee"] == pytest.approx(
            float(amounts["Actual_Expense_SAR"]) / int(headcount[department])
        )


def test_analytics_ignore_an_empty_vector_result(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    retrieved: list[int] = []
    result = analyse_book(book, SALES_QUESTION)
    sales = book.frame("Sales")
    assert sales is not None
    assert retrieved == []
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(_completed_sales(sales))


def test_a_failed_calculation_is_not_sent_to_the_model(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, "Calculate the average shoe size.")
    assert result.analytical is True
    assert result.failed is True
    assert result.text.startswith("Analytical execution failed")
    assert uses_model(result) is False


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
    done["Branch"] = done["Branch"].map(lambda value: str(value).strip().casefold())
    parsed = pd.to_datetime(done["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(done["Sale_Date"], errors="coerce", dayfirst=True))
    done["Month"] = parsed.dt.to_period("M").astype(str)
    targets = targets.copy()
    targets["Branch"] = targets["Branch"].map(lambda value: str(value).strip().casefold())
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


MONTHLY_QUESTION = (
    "Using the Sales worksheet, prepare a monthly sales performance report "
    "from January to November 2026. "
    "For each month, calculate: "
    "1. Total completed sales revenue (Net_Revenue_SAR). "
    "2. Number of completed transactions. "
    "3. Total quantity sold. "
    "4. Total gross profit. "
    "5. Average transaction value. "
    "6. Gross profit margin. "
    "Apply the following rules: "
    "Include only transactions with Status = Completed. "
    "Exclude Returned and Cancelled transactions. "
    "Include all branches. "
    "Group transactions by calendar month using Sale_Date. "
    "Correctly parse dates even if some dates are stored as text rather than Excel date values. "
    "Do not exclude valid transactions because of inconsistent date formatting. "
    "Use the complete Sales worksheet, not retrieved document excerpts. "
    "After producing the monthly table, identify the month with the highest revenue, "
    "the month with the lowest revenue, the month with the highest gross profit margin, "
    "the month with the highest transaction volume, whether revenue increased or decreased "
    "from October to November, and the overall revenue growth or decline from January to "
    "November, expressed as a percentage. "
    "Include company-wide totals across all 11 months and verify that the sum of monthly "
    "figures reconciles with the complete filtered dataset."
)


def test_monthly_sales_keep_completed_rows_and_group_by_sale_date(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    assert sales is not None
    result = analyse_book(book, MONTHLY_QUESTION)
    kept = sales[sales["Transaction_Status"].astype(str).str.casefold().eq("completed")]
    assert result.failed is False
    assert "no numeric values" not in result.text
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["groups"] == 11
    assert [row["Month"] for row in result.rows] == [f"2026-{month:02d}" for month in range(1, 12)]
    expected = float(pd.to_numeric(kept["Net_Revenue_SAR"], errors="coerce").sum())
    assert sum(float(row["revenue"]) for row in result.rows) == pytest.approx(expected)
    assert f"{expected:,.2f}" in result.text
    assert f"average_transaction_value={expected / len(kept):,.2f}" in result.text
    assert any(note.startswith("Kept only Completed") for note in result.assumptions)
    assert not any(note.startswith("Limited Branch") for note in result.assumptions)
    text_dates = sales[sales["Sale_Date"].map(lambda value: isinstance(value, str))]
    assert len(text_dates) == 1
    assert str(text_dates.iloc[0]["Transaction_Status"]).casefold() == "completed"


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


def _fold_series(series: pd.Series) -> pd.Series:
    """Same case-and-spacing fold the calculation uses, recomputed from the cells."""
    counts: dict[str, dict[str, int]] = {}
    for value in series.tolist():
        if _missing(value):
            continue
        text = re.sub(r"\s+", " ", str(value).strip())
        counts.setdefault(text.casefold(), {})
        counts[text.casefold()][text] = counts[text.casefold()].get(text, 0) + 1
    mapping: dict[str, str] = {}
    for spellings in counts.values():
        if len(spellings) < 2:
            continue
        canonical = sorted(spellings, key=lambda item: (-spellings[item], item))[0]
        mapping.update({spelling: canonical for spelling in spellings})

    def replace(value: object) -> object:
        if _missing(value):
            return value
        text = re.sub(r"\s+", " ", str(value).strip())
        return mapping.get(text, value)

    return series.map(replace)


def _missing(value: object) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except TypeError:
        return False


def _month_text(series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(series, errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(series, errors="coerce", dayfirst=True))
    return parsed.map(lambda value: None if pd.isna(value) else str(value.to_period("M")))


def _inventory_expectation(sales: pd.DataFrame, inventory: pd.DataFrame) -> dict[str, object]:
    """Demand aggregated from the sales cells, then compared with each inventory row."""
    status = next(name for name in sales.columns if "status" in str(name).lower())
    sale_date = next(name for name in sales.columns if "date" in str(name).lower())
    product = next(name for name in sales.columns if "product" in str(name).lower())
    branch = next(name for name in sales.columns if "branch" in str(name).lower())
    quantity = next(name for name in sales.columns if "quantity" in str(name).lower())
    kept = sales[sales[status].astype(str).str.strip().str.casefold().eq("completed")].copy()
    parsed = pd.to_datetime(kept[sale_date], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept[sale_date], errors="coerce", dayfirst=True))
    kept = kept[(parsed >= "2026-09-01") & (parsed < "2026-11-30")].copy()
    kept[branch] = _fold_series(kept[branch])
    kept["_product"] = kept[product].map(
        lambda value: "" if _missing(value) else str(value).strip()
    )
    kept["_location"] = kept[branch].map(
        lambda value: "" if _missing(value) else str(value).strip().casefold()
    )
    demand = kept.groupby(["_product", "_location"], dropna=False)[quantity].sum()
    stock_product = next(name for name in inventory.columns if "product" in str(name).lower())
    warehouse = next(name for name in inventory.columns if "warehouse" in str(name).lower())
    on_hand = next(name for name in inventory.columns if "on_hand" in str(name).lower())
    reorder = next(name for name in inventory.columns if "reorder" in str(name).lower())
    cost_column = next(name for name in inventory.columns if "unit_cost" in str(name).lower())
    shortfall = 0.0
    cost = 0.0
    below = 0
    blank = 0
    blank_row: dict[str, object] | None = None
    sample: dict[str, object] | None = None
    for record in inventory.to_dict(orient="records"):
        hand = record[on_hand]
        level = record[reorder]
        if _missing(hand) or _missing(level):
            blank += 1
            blank_row = {"Product_ID": record[stock_product], "Warehouse": record[warehouse]}
            continue
        gap = max(float(level) - float(hand), 0.0)
        shortfall += gap
        cost += gap * float(record[cost_column])
        if gap > 0:
            below += 1
        key = (str(record[stock_product]).strip(), str(record[warehouse]).strip().casefold())
        sold = float(demand.get(key, 0.0))
        if sold > 0:
            coverage = float(hand) / (sold / 90)
            if sample is None or coverage < float(sample["coverage"]):
                sample = {
                    "Product_ID": record[stock_product],
                    "Warehouse": record[warehouse],
                    "sold": sold,
                    "on_hand": float(hand),
                    "coverage": coverage,
                }
    assert blank_row is not None and sample is not None
    return {
        "sales_rows": len(kept),
        "shortfall": shortfall,
        "cost": cost,
        "below": below,
        "blank": blank,
        "blank_row": blank_row,
        "sample": sample,
    }


TARGET_QUESTION = """
Using the Sales and Targets worksheets, prepare a branch-by-branch monthly sales
target performance report for January to November 2026.
Use only Completed transactions. Exclude Returned and Cancelled transactions.
Normalize branch names so Riyadh and riyadh are treated as the same branch.
Aggregate completed Net_Revenue_SAR by branch and month.
Join the result to Targets using Branch and Month.
For every branch-month combination, show actual completed revenue, sales target,
variance, target attainment percentage, completed transaction count, and quantity sold.
Identify every branch-month combination that achieved or exceeded its target.
Identify the best and worst branch-month combinations by target attainment.
Provide a branch-level summary and reconcile the monthly totals.
Show the full 33-row branch-month result.
"""


def test_branch_month_targets_keep_every_month_and_the_lowercase_branch(
    workbook_bytes: bytes,
) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    targets = book.frame("Targets")
    assert sales is not None and targets is not None
    result = analyse_book(book, TARGET_QUESTION)
    status = next(name for name in sales.columns if "status" in str(name).lower())
    revenue = next(name for name in sales.columns if "revenue" in str(name).lower())
    quantity = next(name for name in sales.columns if "quantity" in str(name).lower())
    branch = next(name for name in sales.columns if "branch" in str(name).lower())
    sale_date = next(name for name in sales.columns if "date" in str(name).lower())
    kept = sales[sales[status].astype(str).str.strip().str.casefold().eq("completed")].copy()
    parsed = pd.to_datetime(kept[sale_date], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept[sale_date], errors="coerce", dayfirst=True))
    kept = kept[(parsed >= "2026-01-01") & (parsed < "2026-12-01")].copy()
    kept[branch] = _fold_series(kept[branch])
    kept["Month"] = _month_text(kept[sale_date])
    target_branch = next(name for name in targets.columns if "branch" in str(name).lower())
    target_value = next(name for name in targets.columns if "target" in str(name).lower())
    target_month = next(name for name in targets.columns if "month" in str(name).lower())
    expected_targets = targets.copy()
    expected_targets[target_branch] = _fold_series(expected_targets[target_branch])
    expected_targets["Month"] = _month_text(expected_targets[target_month])
    assert result.failed is False
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows"] == len(expected_targets)
    assert result.text.count("\nRow:") == len(expected_targets)
    assert result.metrics["actual"] == pytest.approx(float(kept[revenue].sum()))
    assert result.metrics["target"] == pytest.approx(float(expected_targets[target_value].sum()))
    assert result.metrics["transaction_count"] == len(kept)
    assert result.metrics["quantity_sold"] == pytest.approx(float(kept[quantity].sum()))
    grouped = kept.groupby([branch, "Month"], dropna=False)
    for row in result.rows:
        part = grouped.get_group((row["Branch"], row["Month"]))
        assert row["Actual"] == pytest.approx(float(part[revenue].sum()))
        assert row["transaction_count"] == len(part)
        assert row["quantity_sold"] == pytest.approx(float(part[quantity].sum()))
    listed = sum(float(row["Actual"]) for row in result.rows)
    assert listed == pytest.approx(float(kept[revenue].sum()))
    assert result.reconciliation == "passed"


COVERAGE_QUESTION = """
Identify inventory replenishment priorities using the Inventory, Sales, and Products worksheets.
Use completed sales from 1 September through 29 November 2026.
Normalize branch and warehouse names.
Exclude Returned and Cancelled sales.
Calculate the total quantity sold for each Product_ID and warehouse.
Calculate average daily demand as quantity sold divided by the number of days.
Calculate estimated stock coverage in days.
Compare current stock against Reorder_Level.
Calculate reorder shortfall.
Join Products to retrieve product names and unit costs.
Calculate replenishment cost as shortfall multiplied by unit cost.
Do not treat a missing quantity as zero.
"""


def test_inventory_demand_is_aggregated_before_the_join(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    inventory = book.frame("Inventory")
    sales = book.frame("Sales")
    assert inventory is not None and sales is not None
    result = analyse_book(book, COVERAGE_QUESTION)
    expected = _inventory_expectation(sales, inventory)
    assert result.failed is False
    assert result.metrics["inventory_rows"] == len(inventory)
    assert result.metrics["rows"] == len(inventory)
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["aggregated_rows"] <= len(inventory)
    assert result.metrics["shortfall"] == pytest.approx(expected["shortfall"])
    assert result.metrics["replenishment_cost"] == pytest.approx(expected["cost"])
    assert result.metrics["below_reorder"] == expected["below"]
    assert result.metrics["unassessed_rows"] == expected["blank"]
    keys = [(row["Product_ID"], row["Warehouse"]) for row in result.rows]
    assert len(keys) == len(set(keys)) == len(inventory)
    blank = expected["blank_row"]
    missing = next(
        row
        for row in result.rows
        if row["Product_ID"] == blank["Product_ID"] and row["Warehouse"] == blank["Warehouse"]
    )
    assert missing["On_Hand_Qty"] is None
    assert missing["shortfall"] is None
    assert missing["replenishment_cost"] is None
    sample = expected["sample"]
    covered = next(
        row
        for row in result.rows
        if row["Product_ID"] == sample["Product_ID"] and row["Warehouse"] == sample["Warehouse"]
    )
    assert covered["quantity_sold_90_days"] == pytest.approx(sample["sold"])
    assert covered["On_Hand_Qty"] == pytest.approx(sample["on_hand"])
    assert covered["coverage_days"] == pytest.approx(sample["coverage"])
    assert str(len(sales) * len(inventory)) not in result.text
    assert f"{blank['Product_ID']} {blank['Warehouse']}" in " ".join(result.issues)


def test_relative_and_written_dates_resolve_to_the_same_window() -> None:
    today = pd.Timestamp("2026-11-29")
    relative = _date_window("completed sales demand from the last 90 days", today=today)
    written = _date_window(
        "completed sales demand from September 1, 2026 through November 29, 2026",
        today=today,
    )
    shared_year = _date_window(
        "over the 90-day period September 1 through November 29, 2026, inclusive",
        today=today,
    )
    assert relative == written == shared_year == (
        pd.Timestamp("2026-09-01"),
        pd.Timestamp("2026-11-30"),
    )
    assert _date_window("last 30 days", today=today) == (
        pd.Timestamp("2026-10-31"),
        pd.Timestamp("2026-11-30"),
    )
    assert _date_window("this month", today=today) == (
        pd.Timestamp("2026-11-01"),
        pd.Timestamp("2026-11-30"),
    )
    assert _date_window("previous month", today=today) == (
        pd.Timestamp("2026-10-01"),
        pd.Timestamp("2026-11-01"),
    )
    assert _date_window("year to date", today=today) == (
        pd.Timestamp("2026-01-01"),
        pd.Timestamp("2026-11-30"),
    )
    assert _date_window("calculate stock coverage") is None


COVERAGE_BODY = (
    "Analyse inventory across all branches. Identify products below their reorder levels, "
    "calculate stock shortfall and replenishment cost, and calculate current stock coverage "
    "in days using completed sales demand from "
)


def test_last_90_days_matches_the_written_september_range(
    workbook_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    def frozen_today(cls, tz=None):  # noqa: ANN001
        return pd.Timestamp("2026-11-29")

    monkeypatch.setattr(pd.Timestamp, "today", classmethod(frozen_today))
    book = read_workbook(FIXTURE.name, workbook_bytes)
    relative = analyse_book(book, COVERAGE_BODY + "the last 90 days.")
    written = analyse_book(
        book,
        COVERAGE_BODY + "September 1, 2026 through November 29, 2026.",
    )
    assert relative.failed is False
    assert written.failed is False
    assert "2026-09-01" in relative.text and "2026-11-29" in relative.text
    assert "2026-09-01" in written.text and "2026-11-29" in written.text
    assert relative.metrics["rows_kept"] == written.metrics["rows_kept"]
    assert relative.metrics["shortfall"] == written.metrics["shortfall"]
    assert relative.metrics["replenishment_cost"] == written.metrics["replenishment_cost"]
    inventory = book.frame("Inventory")
    assert inventory is not None
    assert relative.metrics["rows"] == written.metrics["rows"] == len(inventory)
    missing_date = analyse_book(
        book,
        "Analyse inventory across all branches. Identify products below their reorder levels, "
        "calculate stock shortfall and replenishment cost, and calculate current stock coverage "
        "in days using completed sales demand.",
    )
    assert missing_date.failed is True
    assert "Stock coverage needs a date range" in missing_date.text


RISK_QUESTION = (
    "Perform a complete inventory risk analysis across all branches.\n\n"
    "Use the Inventory worksheet snapshot dated November 29, 2026.\n\n"
    "Calculate completed sales demand over the 90-day period "
    "September 1 through November 29, 2026, inclusive.\n\n"
    "For each inventory record:\n"
    "- Product ID and product name\n"
    "- Warehouse\n"
    "- On-hand quantity\n"
    "- Reorder level\n"
    "- Stock shortfall\n"
    "- Unit cost\n"
    "- Replenishment cost\n"
    "- Quantity sold during the 90-day period\n"
    "- Average daily demand\n"
    "- Stock coverage in days\n\n"
    "First aggregate Sales quantities by Product_ID and Branch. "
    "Then join the aggregated results to Inventory using Product_ID and Warehouse/Branch. "
    "Join Products to obtain product details and unit costs.\n\n"
    "Identify products below reorder level, rank the inventory risks by lowest stock coverage "
    "and report missing stock information separately.\n\n"
    "Do not treat missing quantities as zero. "
    "Do not multiply inventory records through transaction-level joins. "
    "Preserve all 36 inventory records.\n"
)


def test_month_day_range_with_one_year_keeps_the_inventory_rows(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    inventory = book.frame("Inventory")
    sales = book.frame("Sales")
    assert inventory is not None and sales is not None
    result = analyse_book(book, RISK_QUESTION)
    expected = _inventory_expectation(sales, inventory)
    assert result.failed is False
    assert "2026-09-01" in result.text and "2026-11-29" in result.text
    assert result.metrics["rows"] == len(inventory)
    assert result.metrics["rows_kept"] == expected["sales_rows"]
    assert result.metrics["shortfall"] == pytest.approx(expected["shortfall"])
    assert result.metrics["replenishment_cost"] == pytest.approx(expected["cost"])


REP_QUESTION = (
    "Analyse sales representative productivity using all completed transactions "
    "from January 1 to November 29, 2026.\n\n"
    "Aggregate sales by Sales_Rep_ID and calculate:\n\n"
    "Completed transaction count\n"
    "Quantity sold\n"
    "Net revenue\n"
    "Gross profit\n"
    "Gross margin percentage\n"
    "Join the aggregated sales results with HR using Sales_Rep_ID and Employee_ID.\n\n"
    "Show employee name, department, branch and employment status. "
    "Rank representatives by revenue.\n\n"
    "Identify:\n\n"
    "Highest-revenue representative.\n"
    "Lowest-revenue representative.\n"
    "Representatives with sales activity despite being Resigned or On Leave.\n"
    "Sales representatives who cannot be matched to HR.\n"
    "Total revenue and transactions by employment status.\n"
    "Do not exclude historical sales merely because an employee is no longer active. "
    "Do not count Returned or Cancelled transactions.\n"
)


def test_sales_reps_are_aggregated_before_the_hr_join(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    hr = book.frame("HR")
    assert sales is not None and hr is not None
    result = analyse_book(book, REP_QUESTION)
    status = sales["Transaction_Status"].astype(str).str.strip().str.casefold()
    kept = sales[status.eq("completed")].copy()
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept["Sale_Date"], errors="coerce", dayfirst=True))
    kept = kept[(parsed >= "2026-01-01") & (parsed < "2026-11-30")]
    grouped = kept.groupby("Sales_Rep_ID", dropna=False)
    assert result.failed is False
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows"] == kept["Sales_Rep_ID"].nunique()
    assert result.metrics["rows"] < len(kept)
    assert "2026-01-01" in result.text and "2026-11-29" in result.text
    assert result.metrics["revenue"] == pytest.approx(float(kept["Net_Revenue_SAR"].sum()))
    assert result.metrics["transaction_count"] == len(kept)
    for row in result.rows:
        part = grouped.get_group(row["Sales_Rep_ID"])
        assert row["revenue"] == pytest.approx(float(part["Net_Revenue_SAR"].sum()))
        assert row["gross_profit"] == pytest.approx(float(part["Gross_Profit_SAR"].sum()))
        assert row["transaction_count"] == len(part)
        assert row["Employee_Name"]
        assert row["Employment_Status"]
    ranked = sorted(result.rows, key=lambda item: float(item["revenue"]), reverse=True)
    assert result.rows[0]["Sales_Rep_ID"] == ranked[0]["Sales_Rep_ID"]
    assert result.rows[-1]["Sales_Rep_ID"] == ranked[-1]["Sales_Rep_ID"]
    inactive = [
        row for row in result.rows if row["Employment_Status"] in {"Resigned", "On Leave"}
    ]
    assert inactive
    assert sum(float(row["revenue"]) for row in inactive) > 0
    assert "Every Sales_Rep_ID matched an employee." in result.text
    assert result.reconciliation == "passed"


MULTI_QUESTION = (
    "Analyse completed sales from January 1 to November 29, 2026.\n"
    "Aggregate sales by Sales_Rep_ID and Product_ID.\n"
    "Calculate completed transaction count, quantity sold, net revenue and gross profit.\n"
    "Join the aggregated sales results with HR using Sales_Rep_ID and Employee_ID.\n"
    "Join the aggregated sales results with Products using Product_ID and Product_ID.\n"
    "Show employee name, employment status, product name, category and preferred supplier.\n"
    "Rank the combinations by revenue and identify the highest-revenue and lowest-revenue "
    "combination.\n"
    "Do not exclude historical sales because an employee is Resigned or On Leave.\n"
    "Do not count Returned or Cancelled transactions.\n"
    "Every completed sales row in this date window must remain inside the totals."
)


def test_rep_and_product_groups_keep_every_filtered_sale(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    sales = book.frame("Sales")
    hr = book.frame("HR")
    products = book.frame("Products")
    assert sales is not None and hr is not None and products is not None
    result = analyse_book(book, MULTI_QUESTION)
    status = sales["Transaction_Status"].astype(str).str.strip().str.casefold()
    kept = sales[status.eq("completed")].copy()
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept["Sale_Date"], errors="coerce", dayfirst=True))
    kept = kept[(parsed >= "2026-01-01") & (parsed < "2026-11-30")]
    grouped = kept.groupby(["Sales_Rep_ID", "Product_ID"], dropna=False)
    assert result.failed is False
    assert result.sheets == ["Sales", "HR", "Products"]
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["transaction_count"] == len(kept)
    assert result.metrics["rows"] == grouped.ngroups
    assert result.metrics["rows"] < len(kept)
    assert len(result.rows) == grouped.ngroups
    assert result.metrics["revenue"] == pytest.approx(float(kept["Net_Revenue_SAR"].sum()))
    assert sum(float(row["revenue"]) for row in result.rows) == pytest.approx(
        float(kept["Net_Revenue_SAR"].sum())
    )
    assert sum(int(row["transaction_count"]) for row in result.rows) == len(kept)
    employees = hr.set_index("Employee_ID")
    catalogue = products.set_index("Product_ID")
    for row in result.rows:
        part = grouped.get_group((row["Sales_Rep_ID"], row["Product_ID"]))
        assert row["revenue"] == pytest.approx(float(part["Net_Revenue_SAR"].sum()))
        assert row["gross_profit"] == pytest.approx(float(part["Gross_Profit_SAR"].sum()))
        assert row["quantity_sold"] == pytest.approx(float(part["Quantity"].sum()))
        assert row["transaction_count"] == len(part)
        employee = employees.loc[row["Sales_Rep_ID"]]
        product = catalogue.loc[row["Product_ID"]]
        assert row["Employee_Name"] == employee["Employee_Name"]
        assert row["Employment_Status"] == employee["Employment_Status"]
        assert row["Product_Name"] == product["Product_Name"]
        assert row["Category"] == product["Category"]
        assert row["Preferred_Supplier"] == product["Preferred_Supplier"]
    inactive = [
        row for row in result.rows if row["Employment_Status"] in {"Resigned", "On Leave"}
    ]
    assert inactive
    assert sum(float(row["revenue"]) for row in inactive) > 0
    assert "every group" in result.text.lower()
    assert "highest and lowest only" in result.text
    assert result.reconciliation == "passed"


PROCUREMENT_QUESTION = (
    "Perform a procurement reconciliation using all 180 records in the Procurement worksheet.\n\n"
    "Calculate:\n\n"
    "Total purchase orders by status.\n"
    "Total ordered and received quantities.\n"
    "Outstanding quantities for Open and Partially Received orders.\n"
    "Outstanding procurement value.\n"
    "Total PO value by status.\n"
    "Identify supplier-name inconsistencies.\n"
    "Compare procurement Product_ID values against the Products worksheet.\n"
    "Validate whether PO_Value_SAR equals Ordered_Qty multiplied by Unit_Cost_SAR.\n"
    "Identify duplicate purchase order IDs and missing product references.\n"
    "Exclude Cancelled orders from outstanding commitments, "
    "but retain them in the historical procurement summary.\n\n"
    "Show the affected PO IDs and original supplier names. "
    "Do not silently modify source data.\n"
)


def test_procurement_reconciliation_uses_every_purchase_order(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    orders = book.frame("Procurement")
    products = book.frame("Products")
    assert orders is not None and products is not None
    assert prefers_existing_calculation(PROCUREMENT_QUESTION) is True
    assert retrieve_records(book, PROCUREMENT_QUESTION) is None
    result = analyse_book(book, PROCUREMENT_QUESTION)
    assert result.failed is False
    assert result.metrics["rows_read"] == len(orders) == 180
    assert result.metrics["rows_kept"] == 180
    status = orders["PO_Status"].astype(str)
    for name, count in status.value_counts().items():
        assert f"status={name}" in result.text
        assert f"orders={count}" in result.text
    open_orders = orders[status.isin(["Open", "Partially Received"])]
    gap = (
        pd.to_numeric(open_orders["Ordered_Qty"]) - pd.to_numeric(open_orders["Received_Qty"])
    ).clip(lower=0)
    assert result.metrics["outstanding_qty"] == pytest.approx(float(gap.sum()))
    assert result.metrics["outstanding_value"] == pytest.approx(
        float((gap * pd.to_numeric(open_orders["Unit_Cost_SAR"])).sum())
    )
    spellings: dict[str, set[str]] = {}
    for name in orders["Supplier"].astype(str):
        key = "".join(character for character in name.casefold() if character.isalnum())
        spellings.setdefault(key, set()).add(name)
    inconsistent = next(names for names in spellings.values() if len(names) > 1)
    for name in inconsistent:
        assert name in result.text
        identifiers = orders.loc[orders["Supplier"].astype(str).eq(name), "PO_ID"].astype(str)
        if len(identifiers) == 1:
            assert identifiers.iloc[0] in result.text
    assert "No duplicate PO_ID values." in result.text
    assert "Every Procurement.Product_ID value is present on Products." in result.text
    assert "multiplied by Unit_Cost_SAR on every row." in result.text
    assert "Cancelled orders excluded from outstanding commitments" in result.text
    assert result.metrics["po_value"] == pytest.approx(float(orders["PO_Value_SAR"].sum()))


CATALOG_QUESTION = (
    "Identify every worksheet in this workbook. For each worksheet, report the number of "
    "populated data rows excluding the header, number of columns, column names, and the "
    "primary business purpose of the sheet. Calculate the total number of populated data "
    "rows across all worksheets. Identify hidden worksheets, if any. Do not omit small "
    "worksheets."
)

RELATIONSHIP_QUESTION = (
    "Build a relationship map across all nine worksheets. Identify which columns can be "
    "used to connect the worksheets, what each relationship represents, and whether the "
    "relationship is one-to-one, one-to-many, or many-to-many. Distinguish verified "
    "relationships from assumptions. Identify any relationships that cannot safely be "
    "joined without additional checks."
)


def test_worksheet_census_includes_every_sheet(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, CATALOG_QUESTION)
    total = sum(0 if sheet.frame is None else len(sheet.frame) for sheet in book.sheets)
    hidden = [sheet.name for sheet in book.sheets if sheet.state != "visible"]
    assert result.failed is False
    assert result.sheets == book.names()
    assert result.metrics["rows"] == total
    assert "Analytical execution failed" not in result.text
    for sheet in book.sheets:
        frame = sheet.frame
        columns = [] if frame is None else [str(name) for name in frame.columns]
        assert f"{sheet.name}: visibility=" in result.text
        assert f"populated_rows={0 if frame is None else len(frame)}" in result.text
        assert f"columns={len(columns)}" in result.text
        for name in columns:
            assert name in result.text
    assert f"Total populated data rows across all worksheets: {total}." in result.text
    if hidden:
        assert "Hidden worksheets: " + ", ".join(hidden) in result.text
    else:
        assert "Hidden worksheets: none." in result.text


def test_a_column_named_sheet_does_not_match_the_word_worksheet(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    assert _best_sheet(book, "Identify every worksheet in this workbook.") is None


def test_relationship_map_keeps_unsafe_links_out_of_the_join(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    result = analyse_book(book, RELATIONSHIP_QUESTION)
    links = discover_links(book)
    verified = [link for link in links if link.approved]
    unsafe = [link for link in links if not link.approved]
    assert result.failed is False
    assert "Analytical execution failed" not in result.text
    assert "No approved relationship" not in result.text
    assert verified and unsafe
    for link in verified:
        assert (
            f"verified: {link.source_sheet}.{link.source_column} -> "
            f"{link.target_sheet}.{link.target_column}"
        ) in result.text
        assert "can be joined" in result.text
    for link in unsafe:
        assert (
            f"assumption: {link.source_sheet}.{link.source_column} -> "
            f"{link.target_sheet}.{link.target_column}"
        ) in result.text
        assert "cannot safely be joined" in result.text
    assert result.metrics["rows"] == len(links)
    assert result.metrics["groups"] == len(verified)
    for sheet in book.sheets:
        assert sheet.name in result.text


def test_branch_targets_are_not_treated_as_stock_shortfalls(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Compare actual completed sales against monthly targets for every branch "
        "from January through November 2026. Provide every branch-month combination, "
        "including actual revenue, target, variance and achievement percentage. "
        "Identify combinations above or below target."
    )
    result = analyse_book(book, question)
    sales = book.frame("Sales")
    assert sales is not None
    kept = _completed_sales(sales)
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept["Sale_Date"], errors="coerce", dayfirst=True))
    kept = kept[(parsed >= "2026-01-01") & (parsed < "2026-11-30")]
    targets = book.frame("Targets")
    assert targets is not None
    assert result.failed is False
    assert result.sheets[:2] == ["Sales", "Targets"]
    assert result.metrics["rows"] == len(targets)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["actual"] == pytest.approx(float(kept["Net_Revenue_SAR"].sum()))
    assert "Inventory" not in result.method


def test_channel_groups_do_not_include_the_profit_column(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Analyse completed sales by Channel and Category. Calculate transaction count, "
        "quantity, revenue, gross profit, average selling price and gross profit margin."
    )
    result = analyse_book(book, question)
    sales = book.frame("Sales")
    assert sales is not None
    kept = _completed_sales(sales)
    combinations = kept.groupby(["Channel", "Category"], dropna=False).ngroups
    assert result.failed is False
    assert result.metrics["groups"] == combinations
    assert result.metrics["groups"] < len(kept)
    assert "average_selling_price" in result.text
    assert "Gross_Profit_SAR" not in result.method
    selling_price = float(kept["Net_Revenue_SAR"].sum()) / float(kept["Quantity"].sum())
    assert f"average_selling_price={selling_price:,.2f}" in result.text


def test_representative_sales_are_grouped_before_the_hr_join(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Calculate sales representative productivity by grouping completed sales using "
        "Sales_Rep_ID and joining it to HR using Employee_ID. Include Active, Resigned and "
        "On Leave employees. Report employee name, department, employment status, transaction "
        "count, quantity sold, revenue and gross profit."
    )
    result = analyse_book(book, question)
    sales = book.frame("Sales")
    assert sales is not None
    kept = _completed_sales(sales)
    assert result.failed is False
    assert result.metrics["rows_read"] == len(sales)
    assert result.metrics["rows_kept"] == len(kept)
    assert result.metrics["rows"] == kept["Sales_Rep_ID"].nunique()
    assert sum(float(row["revenue"]) for row in result.rows) == pytest.approx(
        float(kept["Net_Revenue_SAR"].sum())
    )
    assert sum(int(row["transaction_count"]) for row in result.rows) == len(kept)
    assert "Every Sales_Rep_ID matched an employee." in result.text


def test_procurement_warehouse_breakdown_keeps_every_order(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Analyse the Procurement worksheet. Report total purchase order value, ordered quantity, "
        "received quantity and outstanding quantity, broken down by PO_Status and "
        "Delivery_Warehouse. Exclude Cancelled orders from expected future receipts."
    )
    result = analyse_book(book, question)
    orders = book.frame("Procurement")
    assert orders is not None
    assert result.failed is False
    assert result.metrics["rows_read"] == len(orders)
    assert f"Warehouse breakdown orders: {len(orders)}." in result.text
    assert result.metrics["po_value"] == pytest.approx(float(orders["PO_Value_SAR"].sum()))
    products = book.frame("Products")
    assert products is not None
    assert set(orders["Product_ID"].astype(str)).issubset(set(products["Product_ID"].astype(str)))
    assert "present on Products" in result.text


def test_budget_remaining_is_checked_against_the_stored_columns(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Explain how the workbook defines completed sales, gross profit, budget remaining, "
        "current headcount and inventory snapshot. Identify which metrics can be calculated "
        "directly from the available columns. Check whether the stored Budget_Remaining_SAR "
        "values reconcile with Budget_SAR minus Actual_Expense_SAR. Do not assume gross profit "
        "represents net profit."
    )
    result = analyse_book(book, question)
    finance = book.frame("Finance")
    assert finance is not None
    expected = (
        pd.to_numeric(finance["Budget_SAR"]) - pd.to_numeric(finance["Actual_Expense_SAR"])
    )
    stored = pd.to_numeric(finance["Budget_Remaining_SAR"])
    assert result.failed is False
    assert result.metrics["rows"] == len(finance)
    if (expected - stored).abs().max() <= 0.05:
        assert "matches budget minus actual" in result.text
    assert "net profit" in result.text.lower()
    assert "headcount" not in result.method.lower()


def test_executive_report_keeps_each_calculation_separate(workbook_bytes: bytes) -> None:
    book = read_workbook(FIXTURE.name, workbook_bytes)
    question = (
        "Prepare an executive report for the company covering January–November 2026. "
        "Include overall sales performance and branch rankings, monthly target achievement, "
        "product and channel profitability, inventory shortages and replenishment priorities, "
        "procurement outstanding orders, departmental budget utilisation, sales representative "
        "productivity, and data-quality risks."
    )
    result = analyse_book(book, question)
    assert result.failed is False
    for title in (
        "Sales by branch",
        "Monthly targets",
        "Channel and category",
        "Inventory",
        "Procurement",
        "Departments",
        "Representatives",
        "Data quality",
    ):
        assert f"Section: {title}." in result.text
    assert "not added together" in result.text
    assert result.metrics["rows"] == 8
