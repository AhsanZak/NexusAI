"""Workbook knowledge is derived from the sheets, not from column position or a shared name."""

from pathlib import Path

import pandas as pd

from app.documents.excel_analysis import analyse_book
from app.documents.excel_book import read_workbook
from app.documents.excel_intelligence import (
    build_manifest,
    compare_manifests,
    dictionary_rules,
    discover_links,
)

FIXTURE = Path(__file__).parent / "fixtures" / "complex_erp_rag_test_workbook.xlsx"


def _book():
    return read_workbook(FIXTURE.name, FIXTURE.read_bytes())


def _pair(links, source: str, target: str):
    for link in links:
        left = f"{link.source_sheet}.{link.source_column}"
        right = f"{link.target_sheet}.{link.target_column}"
        if {left, right} == {source, target}:
            return link
    raise AssertionError(f"{source} to {target} was not discovered")


def test_manifest_keeps_every_sales_column_including_a_late_identifier() -> None:
    book = _book()
    manifest = build_manifest(book, FIXTURE.read_bytes())
    sales = next(sheet for sheet in manifest["sheets"] if sheet["name"] == "Sales")
    names = [column["name"] for column in sales["columns"]]
    assert "Sales_Rep_ID" in names
    assert "Gross_Profit_SAR" in names
    assert "Transaction_Status" in names
    assert len(names) == len(book.frame("Sales").columns)
    moved = book.frame("Sales").columns.tolist()
    moved.append(moved.pop(moved.index("Sales_Rep_ID")))
    book.frame("Sales").columns = moved
    rebuilt = build_manifest(book, FIXTURE.read_bytes())
    again = next(sheet for sheet in rebuilt["sheets"] if sheet["name"] == "Sales")
    assert again["columns"][-1]["name"] == "Sales_Rep_ID"
    assert again["columns"][-1]["position"] == len(again["columns"])


def test_representative_link_is_approved_and_branch_is_not() -> None:
    links = discover_links(_book())
    people = _pair(links, "Sales.Sales_Rep_ID", "HR.Employee_ID")
    branch = _pair(links, "Sales.Branch", "HR.Branch")
    assert people.relationship_type == "many_to_one"
    assert people.approved is True
    assert people.target_unique is True
    assert branch.relationship_type == "many_to_many"
    assert branch.approved is False
    assert all(rule["confirmation_status"] == "proposed" for rule in dictionary_rules(_book()))


def test_reordering_columns_does_not_change_the_approved_key() -> None:
    book = _book()
    sales = book.frame("Sales")
    assert sales is not None
    ordered = [name for name in sales.columns if name != "Sales_Rep_ID"] + ["Sales_Rep_ID"]
    sheet = next(item for item in book.sheets if item.name == "Sales")
    sheet.frame = sales.loc[:, ordered]
    link = _pair(discover_links(book), "Sales.Sales_Rep_ID", "HR.Employee_ID")
    assert link.approved is True


def test_an_extra_shared_column_is_not_approved_for_joins() -> None:
    book = _book()
    book.frame("Sales")["Shared_Label"] = "same"
    book.frame("HR")["Shared_Label"] = "same"
    link = _pair(discover_links(book), "Sales.Shared_Label", "HR.Shared_Label")
    assert link.approved is False
    people = _pair(discover_links(book), "Sales.Sales_Rep_ID", "HR.Employee_ID")
    assert people.approved is True


def test_duplicate_and_unmatched_employee_keys_are_visible() -> None:
    book = _book()
    hr = book.frame("HR")
    assert hr is not None
    hr.loc[hr.index[1], "Employee_ID"] = hr.loc[hr.index[0], "Employee_ID"]
    duplicated = _pair(discover_links(book), "Sales.Sales_Rep_ID", "HR.Employee_ID")
    assert duplicated.approved is False
    fresh = _book()
    sales = fresh.frame("Sales")
    assert sales is not None
    sales.loc[sales.index[0], "Sales_Rep_ID"] = "NO-SUCH-REP"
    unmatched = _pair(discover_links(fresh), "Sales.Sales_Rep_ID", "HR.Employee_ID")
    assert unmatched.unmatched_source >= 1
    assert unmatched.target_unique is True


def test_a_new_or_renamed_worksheet_is_profiled_without_a_hardcoded_answer() -> None:
    book = _book()
    book.sheets.append(
        type(book.sheets[0])("Audit", "visible", pd.DataFrame({"Audit_ID": ["A1"]}))
    )
    manifest = build_manifest(book, FIXTURE.read_bytes())
    assert "Audit" in [sheet["name"] for sheet in manifest["sheets"]]
    book.sheets = [sheet for sheet in book.sheets if sheet.name != "Audit"]
    hr = next(sheet for sheet in book.sheets if sheet.name == "HR")
    hr.name = "People"
    link = _pair(discover_links(book), "Sales.Sales_Rep_ID", "People.Employee_ID")
    assert link.approved is True
    previous = build_manifest(_book(), FIXTURE.read_bytes())
    current = build_manifest(book, b"different-bytes")
    diff = compare_manifests(previous, current)
    assert any("People" in change or "HR" in change for change in diff["changes"])


def test_joining_sales_to_hr_does_not_multiply_rows_on_branch() -> None:
    book = _book()
    result = analyse_book(
        book,
        "Join the Sales worksheet with the HR worksheet and calculate revenue.",
    )
    assert result.metrics.get("rows") != 24002
    assert "Sales_Rep_ID" in result.columns
    assert "Employee_ID" in result.columns
    assert result.failed is False
    assert result.audit["rows_before_join"] == result.audit["rows_after_join"]
