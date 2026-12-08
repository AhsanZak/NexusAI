"""The ERP workbook is indexed sheet by sheet and calculated from its rows."""

import inspect
import re
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook

from app.documents.excel_book import ingest_excel, select_excel_chunks
from app.documents.extract import extract_upload
from app.models.upload import UploadedDocument
from app.models.user import User
from app.services import library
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












def _completed_sales(sales: pd.DataFrame) -> pd.DataFrame:
    kept = sales[~sales["Transaction_Status"].isin(["Returned", "Cancelled"])].copy()
    parsed = pd.to_datetime(kept["Sale_Date"], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(kept["Sale_Date"], errors="coerce", dayfirst=True))
    return kept.loc[(parsed >= "2026-01-01") & (parsed < "2026-12-01")].copy()






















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
    assert "_answer_document" in inspect.getsource(ask_document)
    source = inspect.getsource(library._answer_document)
    assert source.find("ensure_can_view") < source.find("_excel_answer")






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



















































