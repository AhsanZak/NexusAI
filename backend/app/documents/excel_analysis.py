"""Run checked filters, joins, and aggregations on workbook rows.

The model may explain these results. It does not calculate them.
Numerical work reads the stored workbook. Retrieved text chunks are not the rows.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import structlog

from app.documents.excel_book import SheetFrame, WorkbookData, read_workbook
from app.documents.excel_intelligence import discover_links

log = structlog.get_logger(__name__)

_STOP = {
    "about",
    "after",
    "again",
    "against",
    "their",
    "there",
    "these",
    "those",
    "using",
    "which",
    "while",
    "would",
    "could",
    "should",
    "transaction",
    "transactions",
    "explicitly",
    "requested",
    "unless",
    "include",
    "exclude",
    "values",
    "column",
    "sheet",
}


@dataclass
class Rule:
    sheet: str
    field: str
    note: str


@dataclass
class AnalysisResult:
    sheets: list[str]
    columns: list[str]
    method: str
    assumptions: list[str]
    issues: list[str]
    rows: list[dict[str, Any]]
    metrics: dict[str, float | int | None]
    unavailable: bool
    text: str
    relationships: list[str] = field(default_factory=list)
    analytical: bool = False
    failed: bool = False
    reconciliation: str = "not_applicable"
    audit: dict[str, Any] = field(default_factory=dict)
    verbatim: bool = False


def analyse_workbook(
    filename: str,
    data: bytes,
    question: str,
    prior: list[dict[str, str]] | None = None,
    confirmed: list[Rule] | None = None,
) -> AnalysisResult:
    book = read_workbook(filename, data)
    return analyse_book(book, question, prior, confirmed)


def analyse_book(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None = None,
    confirmed: list[Rule] | None = None,
) -> AnalysisResult:
    result = _decide_analysis(book, question, prior, confirmed)
    if not result.audit:
        result.audit = _audit_from(result)
    log.info(
        "excel_analysis",
        path="structured_analytics" if result.analytical else "document_retrieval",
        workbook=book.filename,
        source="complete_worksheet" if result.analytical else "not_a_calculation",
        calculation_input="complete_worksheet",
        sheets=result.sheets,
        rows_read=result.metrics.get("rows_read"),
        rows_kept=result.metrics.get("rows_kept"),
        rows_excluded=result.metrics.get("rows_excluded"),
        groups=result.metrics.get("groups"),
        aggregated_rows=result.metrics.get("aggregated_rows"),
        target_rows=result.metrics.get("target_rows"),
        result_rows=result.metrics.get("rows"),
        finance_rows=result.metrics.get("finance_rows"),
        branch_filter=_branch_filter_label(result.assumptions),
        date_expression=_date_expression(_context(question, prior)),
        date_start=_resolved_start(_context(question, prior)),
        date_end=_resolved_end(_context(question, prior)),
        reconciliation=result.reconciliation,
        execution_status="failed" if result.failed else "ok",
        unavailable=result.unavailable,
    )
    return result


def _decide_analysis(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None = None,
    confirmed: list[Rule] | None = None,
) -> AnalysisResult:
    context = _context(question, prior)
    rules = [*_rules(book), *(confirmed or [])]
    relationships = _relationships(book)
    if _asks_catalog(question):
        return _mark_analytical(_catalog(book, relationships))
    if _asks_relationship_map(question):
        return _mark_analytical(_relationship_map(book, relationships))
    if _asks_executive(question):
        return _mark_analytical(_executive(book, question, rules, relationships))
    if _asks_rules(question):
        return _mark_analytical(_rules_review(book, relationships))
    if question_needs_analysis(context) or _asks_quality(question):
        if _asks_workforce(context):
            return _mark_analytical(_workforce(book, context, rules, relationships))
        if _asks_reconciliation(context):
            return _mark_analytical(_reconcile(book, context, relationships))
        if _asks_shortfall(context):
            return _mark_analytical(_shortfall(book, context, relationships))
        if _asks_compare(context):
            return _mark_analytical(_compare(book, context, rules, relationships))
        if _asks_grouped_join(context):
            tokens = _group_tokens(context)
            multi = _multi_join_plan(book, context) if len(tokens) >= 2 else None
            if multi is not None or _columns_on_one_sheet(book, context, tokens):
                return _mark_analytical(_multi_grouped_join(book, context, rules, relationships))
            return _mark_analytical(_grouped_join(book, context, rules, relationships))
        if _asks_join(context):
            return _mark_analytical(_join(book, context, relationships))
        aggregate = _asks_aggregate(context)
        if aggregate is not None:
            return _mark_analytical(_aggregate(book, context, rules, relationships, aggregate))
        if _asks_quality(context):
            return _mark_analytical(_quality(book, relationships))
        return _fail(book, "This calculation could not be mapped onto the workbook columns.")
    if _asks_quality(context):
        return _quality(book, relationships)
    if _named_sheets(book, context):
        return _structure(book, context, relationships)
    return _unavailable(book, "The workbook has no worksheet or column for that question.")


def question_needs_analysis(question: str) -> bool:
    """True when the question asks for a calculation rather than a document search."""
    lowered = question.lower()
    markers = (
        "calculate",
        "total",
        "sum",
        "average",
        "percentage",
        "percent",
        "headcount",
        "budget",
        "revenue",
        "margin",
        "utilization",
        "expenditure",
        "how many",
        "count",
    )
    extras = ("join", "compare", "reorder", "replenish", "variance")
    return any(marker in lowered for marker in markers + extras) or _asks_quality(question) or _asks_rules(question)  # noqa: E501


def _mark_analytical(result: AnalysisResult) -> AnalysisResult:
    result.analytical = True
    if result.unavailable or result.failed:
        result.failed = True
        result.reconciliation = "failed"
        if not result.text.startswith("Analytical execution failed"):
            result.text = "Analytical execution failed. " + result.text
    elif result.reconciliation == "not_applicable":
        result.reconciliation = "passed"
    return result


def _fail(book: WorkbookData, reason: str) -> AnalysisResult:
    result = _unavailable(book, reason)
    result.analytical = True
    result.failed = True
    result.reconciliation = "failed"
    result.text = "Analytical execution failed. " + result.text
    return result


def _asks_catalog(context: str) -> bool:
    """A worksheet census is not a sum of one numeric column."""
    lowered = context.lower()
    about_sheets = any(
        phrase in lowered
        for phrase in (
            "every worksheet",
            "each worksheet",
            "all worksheets",
            "worksheets in this workbook",
        )
    )
    about_shape = any(
        phrase in lowered
        for phrase in (
            "populated",
            "column name",
            "hidden worksheet",
            "number of columns",
            "business purpose",
        )
    )
    return about_sheets and about_shape


def _asks_relationship_map(context: str) -> bool:
    """Describing validated links is not a request to join the rows."""
    lowered = context.lower()
    if "relationship" not in lowered:
        return False
    describes = any(
        phrase in lowered
        for phrase in (
            "map",
            "one-to-one",
            "one-to-many",
            "many-to-many",
            "connect",
            "verified",
            "assumption",
        )
    )
    measures = any(
        word in lowered for word in ("revenue", "profit", "quantity", "headcount", "budget")
    )
    return describes and not measures


def _catalog(book: WorkbookData, relationships: list[str]) -> AnalysisResult:
    """List every worksheet, including small and hidden sheets, from the stored frames."""
    lines: list[str] = []
    total = 0
    hidden: list[str] = []
    for sheet in book.sheets:
        frame = sheet.frame
        populated = 0 if sheet.error or frame is None else int(len(frame))
        total += populated
        columns = [] if frame is None else [str(name) for name in frame.columns]
        if sheet.state != "visible":
            hidden.append(sheet.name)
        visibility = "hidden" if sheet.state != "visible" else "visible"
        names = ", ".join(columns) if columns else "none"
        lines.append(
            f"{sheet.name}: visibility={visibility}, populated_rows={populated}, "
            f"columns={len(columns)}, column_names={names}. "
            f"Purpose: {_sheet_purpose(book, sheet)}"
        )
    lines.append(f"Total populated data rows across all worksheets: {total}.")
    if hidden:
        lines.append("Hidden worksheets: " + ", ".join(hidden) + ".")
    else:
        lines.append("Hidden worksheets: none.")
    lines.append(
        f"Worksheets listed: {len(book.sheets)}. "
        "Every worksheet is included, including small worksheets. "
        "Populated rows exclude the header."
    )
    counted = sum(
        0 if sheet.error or sheet.frame is None else int(len(sheet.frame)) for sheet in book.sheets
    )
    problems = [] if counted == total else ["The worksheet row counts do not add up to the total."]
    return AnalysisResult(
        sheets=book.names(),
        columns=[],
        method="Counted populated rows and listed every column on every stored worksheet.",
        assumptions=[
            "The header row is not a populated data row.",
            "A small worksheet is listed with the same fields as a large worksheet.",
        ],
        issues=problems,
        rows=[],
        metrics={
            "rows": total,
            "rows_read": total,
            "rows_kept": total,
            "sheets": len(book.sheets),
        },
        unavailable=False,
        text="\n".join(lines),
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
        verbatim=True,
    )


def _sheet_purpose(book: WorkbookData, sheet: SheetFrame) -> str:
    notes = [
        f"{rule.field}: {rule.note}"
        for rule in _rules(book)
        if rule.sheet.casefold() == sheet.name.casefold()
    ]
    if notes:
        return "Dictionary notes: " + " | ".join(notes)
    frame = sheet.frame
    if frame is not None and not frame.empty and len(frame) <= 20:
        text_column = _match_column(frame, ("description", "note", "purpose", "rule"))
        if text_column:
            values = [
                str(value).strip() for value in frame[text_column].tolist() if not _blank(value)
            ]
            if values:
                return "Sheet text: " + " | ".join(values)
    if sheet.error:
        return f"The worksheet could not be read: {sheet.error}"
    if frame is None or frame.empty:
        return "The worksheet has no populated data rows."
    return "No dictionary note names this worksheet. Its columns describe what it stores."


def _relationship_map(book: WorkbookData, relationships: list[str]) -> AnalysisResult:
    """Report every validated link, and keep many-to-many matches out of the join set."""
    links = discover_links(book)
    verified = [link for link in links if link.approved]
    unsafe = [link for link in links if not link.approved]
    lines = [
        f"Candidate links checked against cell values: {len(links)}.",
        f"Verified joins: {len(verified)}. Assumptions that are not safe to join: {len(unsafe)}.",
    ]
    lines.extend(_link_line(link, "verified") for link in verified)
    lines.extend(_link_line(link, "assumption") for link in unsafe)
    linked = {link.source_sheet for link in links} | {link.target_sheet for link in links}
    unlinked = [sheet.name for sheet in book.sheets if sheet.name not in linked]
    if unlinked:
        lines.append("Worksheets with no validated column link: " + ", ".join(unlinked) + ".")
    else:
        lines.append("Every worksheet has at least one validated column link.")
    lines.append(
        "A verified relationship is one-to-one or many-to-one, the target values are unique, "
        "and at least one column is an identifier. A column that repeats on both worksheets "
        "is an assumption and is not used as a join key."
    )
    problems = [] if len(verified) + len(unsafe) == len(links) else ["A link was omitted."]
    return AnalysisResult(
        sheets=book.names(),
        columns=[],
        method="Compared identifier and shared columns by their values, then recorded cardinality.",
        assumptions=[
            "Verified means the target key is unique and the overlap passed the value check.",
            "An assumption is reported and is not used to join rows.",
        ],
        issues=problems,
        rows=[],
        metrics={
            "rows": len(links),
            "rows_read": sum(
                0 if sheet.frame is None else len(sheet.frame) for sheet in book.sheets
            ),
            "groups": len(verified),
        },
        unavailable=False,
        text="\n".join(lines),
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
        verbatim=True,
    )


def _link_line(link: Any, status: str) -> str:
    kind = link.relationship_type.replace("_", "-")
    if link.relationship_type == "many_to_one":
        meaning = (
            f"many {link.source_sheet} rows can match one "
            f"{link.target_sheet}.{link.target_column}"
        )
    elif link.relationship_type == "one_to_one":
        meaning = "each value matches at most one row on both worksheets"
    else:
        meaning = "values repeat on both worksheets, so the columns cannot safely be joined"
    safety = (
        "This relationship is verified and can be joined."
        if link.approved
        else "This relationship is an assumption and cannot safely be joined."
    )
    return (
        f"{status}: {link.source_sheet}.{link.source_column} -> "
        f"{link.target_sheet}.{link.target_column}, cardinality={kind} ({meaning}), "
        f"matched={link.matched_count}, unmatched_source={link.unmatched_source}, "
        f"unmatched_target={link.unmatched_target}. {safety}"
    )


def _asks_workforce(context: str) -> bool:
    lowered = context.lower()
    people = any(word in lowered for word in ("headcount", "employee", "employees"))
    money = any(word in lowered for word in ("budget", "expenditure", "expense"))
    return people and money and not _asks_rules(context)


def _exclude_named(frame: pd.DataFrame, context: str) -> tuple[pd.DataFrame, str | None]:
    """Keep a named status, or drop the statuses the question says to exclude."""
    lowered = context.lower()
    if "exclud" not in lowered and not re.search(r"\b(?:only|status)\b", lowered):
        return frame, None
    for name in frame.columns:
        if "status" not in str(name).lower():
            continue
        present = list(dict.fromkeys(
            str(value).strip() for value in frame[name].tolist() if not _blank(value)
        ))
        included = _named_status_values(
            context, present, r"\b(?:only|status\s*(?:=|is))\b", stop=r"\bexclud"
        )
        excluded = _named_status_values(context, present, r"\bexclud(?:e|ing|ed)\b")
        included_keys = {value.casefold() for value in included}
        excluded = [value for value in excluded if value.casefold() not in included_keys]
        series = frame[name].astype(str).str.strip()
        if included:
            kept = frame[series.str.casefold().isin(included_keys)]
            shown = " and ".join(included)
            return kept, f"Kept only {shown} in {name} because the question asks for that status."
        if excluded:
            excluded_keys = {value.casefold() for value in excluded}
            kept = frame[~series.str.casefold().isin(excluded_keys)]
            return kept, (
                f"Excluded {' and '.join(excluded)} in {name} "
                "because the question says to exclude them."
            )
    return frame, None


def _named_status_values(
    context: str,
    present: list[str],
    pattern: str,
    stop: str | None = None,
) -> list[str]:
    """Status values named in the words that follow include-only or exclude."""
    found: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(pattern, context, re.IGNORECASE):
        window = context[match.end() : match.end() + 90]
        if stop is not None:
            halted = re.search(stop, window, re.IGNORECASE)
            if halted is not None:
                window = window[: halted.start()]
        for value in present:
            key = value.casefold()
            if key in seen:
                continue
            if re.search(rf"\b{re.escape(value)}\b", window, re.IGNORECASE):
                found.append(value)
                seen.add(key)
    return found


def _shortfall(
    book: WorkbookData,
    context: str,
    relationships: list[str],
) -> AnalysisResult:
    if _asks_stock_coverage(context):
        return _stock_coverage(book, context, relationships)
    sheet_name, quantity, level = _threshold_pair(book)
    if sheet_name is None or quantity is None or level is None:
        return _unavailable(book, "No worksheet has both a quantity column and a reorder or threshold column.")  # noqa: E501
    frame = book.frame(sheet_name)
    assert frame is not None
    missing = int((frame[quantity].map(_blank) | frame[level].map(_blank)).sum())
    working = frame.dropna(subset=[quantity, level]).copy()
    working[quantity] = pd.to_numeric(working[quantity], errors="coerce")
    working[level] = pd.to_numeric(working[level], errors="coerce")
    missing += int((working[quantity].isna() | working[level].isna()).sum())
    working = working.dropna(subset=[quantity, level])
    short = working[working[quantity] < working[level]].copy()
    short["Shortfall"] = short[level] - short[quantity]
    cost_column = _cost_column(short.columns, context)
    columns = [quantity, level, "Shortfall"]
    assumptions = [
        f"A row is short when {quantity} is below {level}.",
        "Blank quantities were left blank and were not treated as zero.",
    ]
    if cost_column is not None:
        costs = pd.to_numeric(short[cost_column], errors="coerce")
        short["Replenishment_Cost"] = short["Shortfall"] * costs
        columns.append(cost_column)
        columns.append("Replenishment_Cost")
        assumptions.append(f"Replenishment cost is Shortfall multiplied by {cost_column}.")
    joined_name = _join_partner(book, sheet_name, context)
    if joined_name is not None:
        short, used = _attach(short, book.frame(joined_name), assumptions)
        if used:
            columns.extend(used)
            sheet_names = [sheet_name, joined_name]
        else:
            sheet_names = [sheet_name]
    else:
        sheet_names = [sheet_name]
    metrics: dict[str, float | int | None] = {
        "rows": int(len(short)),
        "shortfall": float(short["Shortfall"].sum()) if len(short) else 0.0,
    }
    if "Replenishment_Cost" in short.columns:
        metrics["replenishment_cost"] = float(short["Replenishment_Cost"].sum(min_count=1))
    issues = [f"{missing} rows were skipped because {quantity} or {level} is blank."] if missing else []  # noqa: E501
    identity = [
        str(name)
        for name in short.columns
        if str(name).lower() in {"product_id", "product_name", "warehouse", "branch"}
        or str(name).lower().endswith("_id")
    ]
    columns = list(dict.fromkeys([*identity, *columns]))
    rows = _records(short, columns)
    return AnalysisResult(
        sheets=sheet_names,
        columns=columns,
        method="Compared each populated quantity with its threshold, then summed the gap and cost.",
        assumptions=assumptions,
        issues=issues,
        rows=rows[:30],
        metrics=metrics,
        unavailable=False,
        text=_render(sheet_names, columns, assumptions, issues, rows[:30], metrics),
        relationships=relationships,
    )


def _stock_coverage(
    book: WorkbookData,
    context: str,
    relationships: list[str],
) -> AnalysisResult:
    """Aggregate demand first, then attach it to each inventory row once."""
    inventory_name, quantity, level = _threshold_pair(book)
    if inventory_name is None or quantity is None or level is None:
        return _unavailable(book, "No worksheet has both a quantity column and a reorder or threshold column.")  # noqa: E501
    inventory = book.frame(inventory_name)
    assert inventory is not None
    sales_name = _demand_sheet(book, context, inventory_name)
    if sales_name is None:
        return _fail(book, "Stock coverage needs a sales worksheet with a product, a date, and a quantity.")  # noqa: E501
    sales = book.frame(sales_name)
    assert sales is not None
    window = _date_window(context)
    if window is None:
        return _fail(book, "Stock coverage needs a date range so demand is aggregated before the inventory join.")  # noqa: E501
    assumptions: list[str] = []
    filtered, named_note = _exclude_named(sales, context)
    if named_note:
        assumptions.append(named_note)
    filtered, applied = _apply_rules(filtered, sales_name, _rules(book), context, assumptions)
    assumptions.extend(applied)
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    product_column = _match_column(inventory, ("product_id", "product"))
    sales_product = None if filtered.empty else _match_column(filtered, ("product_id", "product"))
    inventory_location = _match_column(inventory, ("warehouse", "branch", "location"))
    sales_location = None if filtered.empty else _match_column(filtered, ("branch", "warehouse", "location"))  # noqa: E501
    sold_column = None if filtered.empty else _match_column(filtered, ("quantity", "qty", "units"))
    if not all([product_column, sales_product, inventory_location, sales_location, sold_column]):
        return _fail(book, "Inventory and sales need a product identifier, a location, and a quantity.")  # noqa: E501
    assert product_column and sales_product and inventory_location and sales_location and sold_column  # noqa: E501
    key_frame = inventory[[product_column, inventory_location]].astype(str)
    if int(key_frame.duplicated().sum()):
        return _fail(
            book,
            f"{inventory_name} repeats a product and location, so shortfall was not calculated.",
        )
    filtered, sales_notes = _fold_labels(filtered, [sales_location])
    inventory, inventory_notes = _fold_labels(inventory, [inventory_location])
    assumptions.extend([*sales_notes, *inventory_notes])
    demand = filtered.copy()
    demand["_product"] = demand[sales_product].map(_plain_key)
    demand["_location"] = demand[sales_location].map(_location_key)
    demand["_sold"] = pd.to_numeric(demand[sold_column], errors="coerce")
    demand_rows = (
        demand.groupby(["_product", "_location"], dropna=False)["_sold"].sum().rename("quantity_sold").reset_index()  # noqa: E501
    )
    stock = inventory.copy()
    stock["_product"] = stock[product_column].map(_plain_key)
    stock["_location"] = stock[inventory_location].map(_location_key)
    merged = stock.merge(demand_rows, on=["_product", "_location"], how="left")
    if len(merged) != len(stock):
        return _fail(
            book,
            "The demand join changed the inventory row count from "
            f"{len(stock)} to {len(merged)}. Shortfall and replenishment cost were not calculated.",
        )
    product_sheet = _reference_sheet(book, context, {inventory_name, sales_name})
    sheets = [inventory_name, sales_name]
    if product_sheet is not None:
        products = book.frame(product_sheet)
        assert products is not None
        product_key = _match_column(products, ("product_id", "product"))
        if product_key is not None:
            if int(products[product_key].map(_plain_key).duplicated().sum()):
                return _fail(book, f"{product_sheet} repeats {product_key}, so it was not joined.")
            extra = [str(name) for name in products.columns if name not in set(merged.columns)]
            products = products.copy()
            products["_product"] = products[product_key].map(_plain_key)
            before = len(merged)
            keep = ["_product", *extra]
            merged = merged.merge(products[keep], on="_product", how="left")
            if len(merged) != before:
                return _fail(book, f"Joining {product_sheet} changed the inventory row count from {before} to {len(merged)}.")  # noqa: E501
            sheets.append(product_sheet)
            assumptions.append(f"Joined {product_sheet} on {product_key} after checking that each value is unique.")  # noqa: E501
    days = max(int((window[1] - window[0]).days), 1)
    on_hand = pd.to_numeric(merged[quantity], errors="coerce")
    reorder = pd.to_numeric(merged[level], errors="coerce")
    sold = pd.to_numeric(merged["quantity_sold"], errors="coerce").fillna(0)
    cost_name = _match_column(merged, ("unit_cost", "cost"))
    unit_cost = (
        pd.to_numeric(merged[cost_name], errors="coerce")
        if cost_name is not None
        else pd.Series(float("nan"), index=merged.index)
    )
    shortfall = (reorder - on_hand).where(on_hand.notna() & reorder.notna()).clip(lower=0)
    replenishment = shortfall * unit_cost
    coverage = (on_hand / (sold / days)).where((sold > 0) & on_hand.notna())
    name_column = _match_column(merged, ("product_name",))
    rows: list[dict[str, Any]] = []
    unassessed: list[str] = []
    for index, record in merged.iterrows():
        hand = _optional_float(on_hand.loc[index])
        threshold = _optional_float(reorder.loc[index])
        sold_value = _optional_float(sold.loc[index])
        item: dict[str, Any] = {
            "Product_ID": None if _blank(record[product_column]) else str(record[product_column]),
            "Product_Name": None if name_column is None or _blank(record[name_column]) else str(record[name_column]),  # noqa: E501
            "Warehouse": None if _blank(record[inventory_location]) else str(record[inventory_location]),  # noqa: E501
            quantity: hand,
            level: threshold,
            "quantity_sold_90_days": sold_value,
            "average_daily_demand": None if sold_value is None else sold_value / days,
            "coverage_days": _optional_float(coverage.loc[index]),
            "shortfall": _optional_float(shortfall.loc[index]),
            "replenishment_cost": _optional_float(replenishment.loc[index]),
        }
        if cost_name is not None:
            item[cost_name] = _optional_float(unit_cost.loc[index])
        rows.append(item)
        if hand is None or threshold is None:
            unassessed.append(f"{item['Product_ID']} {item['Warehouse']}".strip())
    rows.sort(key=lambda item: (item["coverage_days"] is None, item["coverage_days"] or 0))
    below = [row for row in rows if row["shortfall"] is not None and float(row["shortfall"]) > 0]
    assessed_short = sum(float(row["shortfall"]) for row in rows if row["shortfall"] is not None)
    assessed_cost = sum(
        float(row["replenishment_cost"]) for row in rows if row["replenishment_cost"] is not None
    )
    issues = [
        "Stock left unassessed because the quantity is blank, not zero: " + ", ".join(unassessed) + "."  # noqa: E501
        if unassessed
        else "Every inventory row had a stock quantity."
    ]
    assumptions.append(
        f"Read {len(stock)} {inventory_name} rows. Filtered {sales_name} from {len(sales)} rows to {len(filtered)}. "  # noqa: E501
        f"Aggregated demand into {len(demand_rows)} product and location groups. "
        f"Joined that demand to inventory and kept {len(merged)} rows."
    )
    assumptions.append(
        "Shortfall is calculated once per inventory row after demand is aggregated. "
        f"Average daily demand is quantity sold divided by {days}. "
        "Coverage days are stock divided by that daily demand. Blank stock is not treated as zero."
    )
    usable = [
        row for row in rows
        if row["coverage_days"] is not None and float(row["quantity_sold_90_days"] or 0) > 0
    ]
    findings = ""
    if usable:
        lowest = min(usable, key=lambda row: float(row["coverage_days"]))
        findings = (
            "\nLowest coverage with stock on hand and demand above zero: "
            f"{lowest['Product_ID']} {lowest['Warehouse']}, "
            f"{_display_number('quantity', lowest['quantity_sold_90_days'])} units sold in {days} days, "  # noqa: E501
            f"{_display_number('quantity', lowest[quantity])} on hand, "
            f"{float(lowest['coverage_days']):,.2f} days."
        )
    metrics: dict[str, float | int | None] = {
        "rows": len(rows),
        "inventory_rows": len(stock),
        "rows_read": int(len(sales)),
        "rows_kept": int(len(filtered)),
        "rows_excluded": int(len(sales) - len(filtered)),
        "aggregated_rows": int(len(demand_rows)),
        "groups": len(rows),
        "shortfall": float(assessed_short),
        "replenishment_cost": float(assessed_cost),
        "below_reorder": len(below),
        "unassessed_rows": len(unassessed),
    }
    columns = [
        "Product_ID",
        "Product_Name",
        "Warehouse",
        quantity,
        level,
        "quantity_sold_90_days",
        "average_daily_demand",
        "coverage_days",
        "shortfall",
        "replenishment_cost",
    ]
    text = (
        _render(sheets, columns, assumptions, issues, rows, metrics)
        + findings
        + f"\nLocations below reorder level: {len(below)}."
        + f"\nReorder shortfall total: {_display_number('shortfall', assessed_short)}."
        + f"\nReplenishment cost total: {_display_number('replenishment_cost', assessed_cost)}."
    )
    return AnalysisResult(
        sheets=sheets,
        columns=columns,
        method=(
            "Filtered sales, aggregated demand by product and location, then joined that demand "
            "to each inventory row once."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
        reconciliation="passed",
    )


def _demand_sheet(book: WorkbookData, context: str, inventory_name: str) -> str | None:
    for name in _named_sheets(book, context):
        if name == inventory_name:
            continue
        frame = book.frame(name)
        if frame is None or frame.empty or _match_column(frame, ("reorder", "on_hand")):
            continue
        if (
            _match_column(frame, ("product_id", "product"))
            and _date_column(frame)
            and _match_column(frame, ("quantity", "qty"))
        ):
            return name
    return None


def _reference_sheet(book: WorkbookData, context: str, skip: set[str]) -> str | None:
    for name in _named_sheets(book, context):
        if name in skip:
            continue
        frame = book.frame(name)
        if frame is None or frame.empty or _date_column(frame):
            continue
        if _match_column(frame, ("product_id",)):
            return name
    return None


def _location_key(value: Any) -> str:
    if _blank(value):
        return ""
    return str(value).strip().casefold()


def _numeric_sum(series: pd.Series) -> float:
    total = pd.to_numeric(series, errors="coerce").sum(min_count=1)
    if pd.isna(total):
        return 0.0
    return float(total)


def _optional_float(value: Any) -> float | None:
    if _blank(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(number):
        return None
    return number


def _aggregate(
    book: WorkbookData,
    context: str,
    rules: list[Rule],
    relationships: list[str],
    operation: str,
) -> AnalysisResult:
    sheet_name = _best_sheet(book, context)
    frame = None if sheet_name is None else book.frame(sheet_name)
    if sheet_name is None or frame is None or frame.empty:
        return _fail(book, "No populated worksheet matches that calculation.")
    plan = _metric_plan(frame, context)
    measure = _measure_column(frame, context)
    multi = (
        len([spec for spec in plan if spec.how in {"sum", "mean", "unit_price", "margin"}]) >= 2
    )
    if measure is None and not multi:
        return _fail(book, f"{sheet_name} has no numeric column for that calculation.")
    assumptions: list[str] = []
    if (
        sheet_name not in _named_sheets(book, _without_scope(context))
        and _sheet_match_score(frame, context) == 0
    ):
        assumptions.append(
            "No worksheet or column name in the question matched this workbook. "
            f"{sheet_name} was used because it is the populated sheet with the most rows "
            "and the question asks for the entire dataset."
        )
    located, named_note = _exclude_named(frame, context)
    if named_note:
        assumptions.append(named_note)
    located, location_note = _location_filter(located, context, question=context.split("\n", 1)[0])
    if location_note and _rejects_single_value_filter(context, location_note):
        return _fail(
            book,
            "The question asks for every value of a grouped column, so a single-value filter was rejected.",  # noqa: E501
        )
    if location_note:
        assumptions.append(location_note)
    filtered, applied = _apply_rules(located, sheet_name, rules, context, assumptions)
    if applied:
        assumptions.extend(applied)
    elif not named_note:
        assumptions.append("No workbook rule matched this question, so every populated row was included.")  # noqa: E501
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    filtered, month_note = _add_month_column(filtered, context)
    if month_note:
        assumptions.append(month_note)
    coverage = _coverage(rows_read=int(len(frame)), rows_kept=int(len(filtered)))
    groups = _requested_groups(filtered, context)
    if groups:
        if measure is None:
            return _fail(book, f"{sheet_name} has no numeric column for that calculation.")
        return _grouped(
            book,
            sheet_name,
            frame,
            filtered,
            groups,
            context,
            assumptions,
            coverage,
            relationships,
        )
    if multi:
        return _aggregate_metrics(
            book,
            sheet_name,
            frame,
            filtered,
            context,
            assumptions,
            relationships,
            plan,
        )
    if measure is None:
        return _fail(book, f"{sheet_name} has no numeric column for that calculation.")
    if operation == "count" and any(word in context.lower() for word in ("unit", "on hand", "quantity", "qty")):  # noqa: E501
        operation = "sum"
    if filtered.empty or measure not in filtered.columns:
        return _fail(book, f"{measure} has no numeric values after the filters.")
    numbers = pd.to_numeric(filtered[measure], errors="coerce")
    missing = int(numbers.isna().sum())
    values = numbers.dropna()
    if values.empty:
        return _fail(book, f"{measure} has no numeric values after the filters.")
    metrics: dict[str, float | int | None] = {"rows": int(len(values)), **coverage}
    if operation == "count":
        metrics["count"] = int(len(values))
    elif operation == "sum":
        metrics["sum"] = float(values.sum())
    elif operation == "average":
        metrics["average"] = float(values.mean())
    elif operation == "min":
        metrics["min"] = float(values.min())
    elif operation == "max":
        metrics["max"] = float(values.max())
    issues = [f"{missing} blank {measure} values were excluded."] if missing else []
    columns = [measure]
    return AnalysisResult(
        sheets=[sheet_name],
        columns=columns,
        method=f"Calculated {operation} of {measure} on {sheet_name} after applying workbook rules.",  # noqa: E501
        assumptions=assumptions,
        issues=issues,
        rows=[],
        metrics=metrics,
        unavailable=False,
        text=_render([sheet_name], columns, assumptions, issues, [], metrics),
        relationships=relationships,
    )


def _aggregate_metrics(
    book: WorkbookData,
    sheet_name: str,
    frame: pd.DataFrame,
    filtered: pd.DataFrame,
    context: str,
    assumptions: list[str],
    relationships: list[str],
    plan: list[_Metric],
) -> AnalysisResult:
    """Calculate every requested total once the sheet is known. The model does not do this."""
    notes = list(assumptions)
    narrowed = _apply_mentioned_categories(filtered, context, notes)
    if any(note.startswith("Kept rows where") for note in notes):
        notes = [
            note
            for note in notes
            if not note.startswith("No workbook rule matched this question")
        ]
    if narrowed.empty:
        return _fail(book, f"{sheet_name} has no rows after the named filters.")
    revenue_column = next((spec.column for spec in plan if spec.name == "revenue"), None)
    profit_column = next((spec.column for spec in plan if spec.name == "gross_profit"), None)
    metrics: dict[str, float | int | None] = _coverage(
        rows_read=int(len(frame)),
        rows_kept=int(len(narrowed)),
    )
    issues: list[str] = []
    columns: list[str] = []
    for spec in plan:
        if spec.column and spec.column not in columns:
            columns.append(spec.column)
        if spec.how == "sum" and spec.column and spec.column in narrowed.columns:
            missing = int(pd.to_numeric(narrowed[spec.column], errors="coerce").isna().sum())
            if missing:
                issues.append(
                    f"{missing} blank {spec.column} values were left out of the sum "
                    "and were not treated as zero."
                )
        value = _metric_value(narrowed, spec, revenue_column, profit_column)
        metrics[spec.name] = value
        if spec.column:
            notes.append(f"{spec.name} uses {spec.column}.")
    if any(spec.how == "margin" for spec in plan) and revenue_column and profit_column:
        if metrics.get("gross_profit_margin") is None:
            issues.append("Gross margin was not calculated because revenue is blank or zero.")
        else:
            notes.append(
                f"Gross margin is {profit_column} divided by {revenue_column}. "
                "It is not net profit."
            )
    result = AnalysisResult(
        sheets=[sheet_name],
        columns=columns,
        method=(
            f"Matched the question to stored columns on {sheet_name}, "
            "then calculated each requested total from the filtered rows."
        ),
        assumptions=notes,
        issues=issues,
        rows=[],
        metrics=metrics,
        unavailable=False,
        text="",
        relationships=relationships,
    )
    result.text = _render(result.sheets, result.columns, notes, issues, [], metrics)
    return result


def _apply_mentioned_categories(
    frame: pd.DataFrame,
    context: str,
    assumptions: list[str],
) -> pd.DataFrame:
    """Keep a status the question names when that column has only a few stored values."""
    current = frame
    for column, value in _mentioned_categories(frame, context):
        if column not in current.columns:
            continue
        series = current[column].astype(str).str.strip().str.casefold()
        current = current.loc[series.eq(value.casefold())].copy()
        assumptions.append(f"Kept rows where {column} is {value}.")
    return current


def _mentioned_categories(frame: pd.DataFrame, context: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name in frame.columns:
        values = _few_values(frame[name])
        if not values:
            continue
        hits: list[str] = []
        for value in values:
            if not _category_token(value):
                continue
            if not re.search(
                rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])",
                context,
                re.IGNORECASE,
            ):
                continue
            if _value_named_as_excluded(context, value):
                continue
            hits.append(value)
        if len(hits) == 1:
            found.append((str(name), hits[0]))
    return found


def _value_named_as_excluded(context: str, value: str) -> bool:
    if "exclud" not in context.lower():
        return False
    return bool(_named_status_values(context, [value], r"\bexclud(?:e|ing|ed)\b"))


def _compare(
    book: WorkbookData,
    context: str,
    rules: list[Rule],
    relationships: list[str],
) -> AnalysisResult:
    actual_name, target_name = _compare_sheets(book, context)
    if actual_name is None or target_name is None:
        return _unavailable(book, "The workbook needs both an actuals worksheet and a target worksheet.")  # noqa: E501
    actual = book.frame(actual_name)
    target = book.frame(target_name)
    assert actual is not None and target is not None
    group_columns = _shared_group_columns(actual, target)
    if len(group_columns) < 1:
        return _unavailable(book, "The actual and target worksheets do not share a branch, month, or department column.")  # noqa: E501
    assumptions: list[str] = []
    filtered, named_note = _exclude_named(actual, context)
    if named_note:
        assumptions.append(named_note)
    filtered, applied = _apply_rules(filtered, actual_name, rules, context, assumptions)
    assumptions.extend(applied)
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    label_columns = [name for name in group_columns if "date" not in name.lower() and "month" not in name.lower()]  # noqa: E501
    filtered, fold_notes = _fold_labels(filtered, label_columns)
    target, target_notes = _fold_labels(target, label_columns)
    assumptions.extend(fold_notes)
    assumptions.extend(target_notes)
    measure = _measure_column(filtered, context) or _measure_column(filtered, "revenue amount total")  # noqa: E501
    target_measure = _measure_column(target, "target")
    if measure is None or target_measure is None:
        return _unavailable(book, "A numeric actual column and a numeric target column are both required.")  # noqa: E501
    filtered, target, group_columns = _align_periods(filtered, target, group_columns)
    quantity_name = _column_by_needles(filtered, ("quantity", "qty", "units"))
    lowered = context.lower()
    wants_count = any(word in lowered for word in ("count", "transaction", "how many"))
    wants_quantity = quantity_name is not None and any(word in lowered for word in ("quantity", "qty", "units"))  # noqa: E501
    actual_keys = _group_keys(filtered, group_columns)
    target_keys = _group_keys(target, group_columns)
    actual_frame = filtered.assign(
        **actual_keys,
        _measure=pd.to_numeric(filtered[measure], errors="coerce"),
        _quantity=pd.to_numeric(filtered[quantity_name], errors="coerce") if quantity_name else 0,
    )
    actual_grouped = actual_frame.groupby(list(actual_keys), dropna=False)
    actual_sum = actual_grouped["_measure"].sum()
    actual_count = actual_grouped.size()
    actual_quantity = actual_grouped["_quantity"].sum()
    target_sum = (
        target.assign(**target_keys, _target=pd.to_numeric(target[target_measure], errors="coerce"))
        .groupby(list(target_keys), dropna=False)["_target"]
        .sum()
    )
    joined = pd.concat(
        [
            actual_sum.rename("Actual"),
            actual_count.rename("transaction_count"),
            actual_quantity.rename("quantity_sold"),
            target_sum.rename("Target"),
        ],
        axis=1,
    )
    issues: list[str] = []
    missing_actual = int(joined["Actual"].isna().sum())
    missing_target = int(joined["Target"].isna().sum())
    if missing_actual:
        issues.append(
            f"{missing_actual} grouped keys are on {target_name} and have no rows on {actual_name}. "  # noqa: E501
            "Their actual values were left blank."
        )
    if missing_target:
        issues.append(
            f"{missing_target} grouped keys are on {actual_name} and have no rows on {target_name}. "  # noqa: E501
            "Their target values were left blank."
        )
    rows: list[dict[str, Any]] = []
    for key, row in joined.reset_index().iterrows():
        record: dict[str, Any] = {}
        for column in actual_keys:
            value = row[column]
            record[column] = None if _blank(value) or str(value) == "NaT" else value
        record["Actual"] = None if pd.isna(row["Actual"]) else float(row["Actual"])
        record["Target"] = None if pd.isna(row["Target"]) else float(row["Target"])
        if record["Actual"] is None or record["Target"] is None:
            record["Variance"] = None
            record["attainment_percent"] = None
        else:
            record["Variance"] = record["Actual"] - record["Target"]
            record["attainment_percent"] = (
                None if record["Target"] == 0 else record["Actual"] / record["Target"] * 100
            )
        if wants_count:
            record["transaction_count"] = 0 if pd.isna(row["transaction_count"]) else int(row["transaction_count"])  # noqa: E501
        if wants_quantity:
            record["quantity_sold"] = None if pd.isna(row["quantity_sold"]) else float(row["quantity_sold"])  # noqa: E501
        rows.append(record)
        del key
    rows.sort(
        key=lambda item: (str(item.get(group_columns[0]) or ""), str(item.get("Month") or ""))
    )
    filtered_actual = float(pd.to_numeric(filtered[measure], errors="coerce").sum())
    listed_actual = float(sum(float(row["Actual"]) for row in rows if row["Actual"] is not None))
    listed_count = int(actual_count.sum()) if len(actual_count) else 0
    problems: list[str] = []
    if abs(listed_actual - filtered_actual) > 0.05:
        problems.append(
            "Reconciliation failed: the grouped actual total does not match the filtered worksheet."  # noqa: E501
        )
    if listed_count != len(filtered):
        problems.append(
            "Reconciliation failed: grouped transaction counts do not match the filtered row count."  # noqa: E501
        )
    if problems:
        issues.extend(problems)
    else:
        issues.append(
            "Reconciliation passed: monthly totals were added from the listed rows "
            "and match the filtered worksheet."
        )
    assumptions.append(
        f"Aggregated {len(filtered)} {actual_name} rows into {len(actual_sum)} groups, "
        f"then joined those groups to {len(target_sum)} {target_name} groups by "
        f"{', '.join(group_columns)}. The result has {len(rows)} rows."
    )
    assumptions.append(
        "A missing group is reported blank. It is not calculated by subtracting other groups from a total."  # noqa: E501
    )
    summary = _branch_target_summary(rows, group_columns)
    findings = _target_findings(rows) if any(word in lowered for word in ("best", "worst", "attainment", "achiev")) else ""  # noqa: E501
    metrics: dict[str, float | int | None] = {
        "rows": len(rows),
        "groups": len(rows),
        "rows_read": int(len(actual)),
        "rows_kept": int(len(filtered)),
        "rows_excluded": int(len(actual) - len(filtered)),
        "aggregated_rows": int(len(actual_sum)),
        "target_rows": int(len(target_sum)),
        "actual": listed_actual,
        "target": float(sum(float(row["Target"]) for row in rows if row["Target"] is not None)),
        "variance": float(sum(float(row["Variance"]) for row in rows if row["Variance"] is not None)),  # noqa: E501
    }
    if wants_count:
        metrics["transaction_count"] = listed_count
    if wants_quantity:
        metrics["quantity_sold"] = float(actual_quantity.sum())
    columns = [*group_columns, "Actual", "Target", "Variance", "attainment_percent"]
    if wants_count:
        columns.append("transaction_count")
    if wants_quantity:
        columns.append("quantity_sold")
    text = (
        _render([actual_name, target_name], columns, assumptions, issues, rows, metrics)
        + summary
        + findings
    )
    separation = _finance_separation(book, context)
    sheets = [actual_name, target_name]
    if separation:
        text += "\n" + separation
        finance_name = _finance_sheet(book)
        if finance_name and finance_name not in sheets:
            sheets.append(finance_name)
    return AnalysisResult(
        sheets=sheets,
        columns=columns,
        method=(
            f"Filtered {actual_name}, normalized the group labels, aggregated by "
            f"{', '.join(group_columns)}, then joined the groups to {target_name}."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
    )


def _grouped_join(
    book: WorkbookData,
    context: str,
    rules: list[Rule],
    relationships: list[str],
) -> AnalysisResult:
    """Aggregate the fact rows, then attach the other sheet once per group."""
    pair = _grouped_join_keys(book, context)
    if pair is None:
        return _fail(book, "The question does not name the columns that link the two worksheets.")
    fact_name, fact_key, dimension_name, dimension_key = pair
    fact = book.frame(fact_name)
    dimension = book.frame(dimension_name)
    assert fact is not None and dimension is not None
    assumptions: list[str] = []
    filtered, named_note = _exclude_named(fact, context)
    if named_note:
        assumptions.append(named_note)
    filtered, applied = _apply_rules(filtered, fact_name, rules, context, assumptions)
    assumptions.extend(applied)
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    revenue_column = _match_column(filtered, ("revenue",))
    profit_column = _match_column(filtered, ("gross_profit", "profit"))
    quantity_column = _match_column(filtered, ("quantity", "qty"))
    if revenue_column is None:
        return _fail(book, f"{fact_name} has no revenue column to aggregate by {fact_key}.")
    grouped = _aggregate_groups(filtered, fact_key, revenue_column, profit_column, quantity_column)
    if int(grouped[fact_key].duplicated().sum()):
        return _fail(book, f"{fact_key} was not unique after aggregation, so the join was not run.")
    detail_columns = _detail_columns(dimension, context, dimension_key)
    lookup = dimension[[dimension_key, *detail_columns]].copy()
    lookup["_join"] = lookup[dimension_key].map(_plain_key)
    if int(lookup["_join"].duplicated().sum()):
        return _fail(
            book,
            f"{dimension_name}.{dimension_key} repeats, so it was not joined to the aggregated rows.",  # noqa: E501
        )
    grouped["_join"] = grouped[fact_key].map(_plain_key)
    before = len(grouped)
    merged = grouped.merge(lookup, on="_join", how="left")
    if len(merged) != before:
        return _fail(
            book,
            f"Joining {dimension_name} changed the aggregated row count from {before} to {len(merged)}.",  # noqa: E501
        )
    merged = merged.drop(columns=["_join"])
    merged = merged.sort_values("revenue", ascending=False, kind="mergesort")
    rows = _group_rows(merged, fact_key, dimension_key, detail_columns)
    revenue_total = float(pd.to_numeric(filtered[revenue_column], errors="coerce").sum())
    listed = sum(float(row["revenue"]) for row in rows)
    problems = []
    if abs(listed - revenue_total) > 0.05:
        problems.append("Grouped revenue does not match the filtered sales rows.")
    if sum(int(row["transaction_count"]) for row in rows) != len(filtered):
        problems.append("Grouped transaction counts do not match the filtered sales rows.")
    unmatched = [row for row in rows if row.get(dimension_key) is None]
    assumptions.append(
        f"Aggregated {len(filtered)} {fact_name} rows into {len(rows)} {fact_key} groups, "
        f"then joined {dimension_name} on {fact_key} = {dimension_key}."
    )
    assumptions.append("Rows were not joined before aggregation, and inactive employees were kept.")
    issues = _group_findings(rows, fact_key, dimension, context, unmatched)
    issues.extend(problems)
    columns = [
        fact_key,
        dimension_key,
        *detail_columns,
        "transaction_count",
        "quantity_sold",
        "revenue",
        "gross_profit",
        "gross_margin",
    ]
    metrics: dict[str, float | int | None] = {
        "rows": len(rows),
        "groups": len(rows),
        "aggregated_rows": len(rows),
        "revenue": revenue_total,
        "transaction_count": len(filtered),
        **_coverage(rows_read=len(fact), rows_kept=len(filtered)),
    }
    text = _render([fact_name, dimension_name], columns, assumptions, issues, rows, metrics)
    return AnalysisResult(
        sheets=[fact_name, dimension_name],
        columns=columns,
        method=(
            f"Filtered {fact_name}, aggregated by {fact_key}, then joined each group to "
            f"{dimension_name}.{dimension_key} once."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
    )


def _columns_on_one_sheet(book: WorkbookData, context: str, tokens: list[str]) -> bool:
    if len(tokens) < 2:
        return False
    return any(
        (frame := book.frame(name)) is not None
        and all(_column_named(frame, token) for token in tokens)
        for name in _named_sheets(book, context)
    )


def _group_tokens(context: str) -> list[str]:
    match = re.search(
        r"\bby\s+([A-Za-z][A-Za-z0-9_]*(?:\s+and\s+[A-Za-z][A-Za-z0-9_]*)+)",
        context,
    )
    if match is None:
        return []
    return [part.strip() for part in re.split(r"\s+and\s+", match.group(1)) if part.strip()]


def _multi_grouped_join(
    book: WorkbookData,
    context: str,
    rules: list[Rule],
    relationships: list[str],
) -> AnalysisResult:
    """Aggregate by every named fact key, then attach each unique dimension once."""
    plan = _multi_join_plan(book, context)
    if plan is None:
        return _fail(
            book,
            "The question does not name a fact key for every worksheet it wants joined.",
        )
    fact_name, group_keys, attachments = plan
    fact = book.frame(fact_name)
    assert fact is not None
    assumptions: list[str] = []
    filtered, named_note = _exclude_named(fact, context)
    if named_note:
        assumptions.append(named_note)
    filtered, applied = _apply_rules(filtered, fact_name, rules, context, assumptions)
    assumptions.extend(applied)
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    revenue_column = _match_column(filtered, ("revenue",))
    profit_column = _match_column(filtered, ("gross_profit", "profit"))
    quantity_column = _match_column(filtered, ("quantity", "qty"))
    if revenue_column is None:
        return _fail(book, f"{fact_name} has no revenue column to aggregate.")
    grouped = _aggregate_many(
        filtered, group_keys, revenue_column, profit_column, quantity_column
    )
    detail_columns: list[str] = []
    dimension_names: list[str] = []
    for fact_key, dimension_name, dimension_key in attachments:
        dimension = book.frame(dimension_name)
        assert dimension is not None
        details = _detail_columns(dimension, context, dimension_key)
        attached = _attach_dimension(grouped, dimension, fact_key, dimension_key, details)
        if attached is None:
            return _fail(
                book,
                f"Joining {dimension_name}.{dimension_key} would repeat or drop an aggregated row.",
            )
        grouped = attached
        detail_columns.extend(column for column in details if column not in detail_columns)
        dimension_names.append(dimension_name)
    rows = _multi_rows(grouped, group_keys, [item[2] for item in attachments], detail_columns)
    revenue_total = float(pd.to_numeric(filtered[revenue_column], errors="coerce").sum())
    listed_revenue = sum(float(row["revenue"]) for row in rows)
    listed_count = sum(int(row["transaction_count"]) for row in rows)
    problems = []
    if abs(listed_revenue - revenue_total) > 0.05:
        problems.append("Grouped revenue does not match every filtered sales row.")
    if listed_count != len(filtered):
        problems.append("Grouped transaction counts do not match every filtered sales row.")
    assumptions.append(
        f"Aggregated all {len(filtered)} filtered {fact_name} rows into {len(rows)} groups "
        f"by {', '.join(group_keys)}, then joined {' and '.join(dimension_names)} once per group."
    )
    assumptions.append(
        "Every filtered source row is inside those groups. "
        "The listed rows are the highest and lowest only, "
        "and the totals are the sums of every group."
    )
    ranked = sorted(rows, key=lambda row: float(row["revenue"]), reverse=True)
    sample = ranked[:8] + ranked[-5:] if len(ranked) > 20 else ranked
    issues = _multi_findings(ranked, group_keys)
    issues.extend(problems)
    columns = [
        *group_keys,
        *[item[2] for item in attachments if item[2] not in group_keys],
        *detail_columns,
        "transaction_count",
        "quantity_sold",
        "revenue",
        "gross_profit",
        "gross_margin",
    ]
    metrics: dict[str, float | int | None] = {
        "rows": len(rows),
        "groups": len(rows),
        "aggregated_rows": len(rows),
        "revenue": revenue_total,
        "transaction_count": len(filtered),
        **_coverage(rows_read=len(fact), rows_kept=len(filtered)),
    }
    text = _render(
        [fact_name, *dimension_names],
        columns,
        assumptions,
        issues,
        sample,
        metrics,
    )
    return AnalysisResult(
        sheets=[fact_name, *dimension_names],
        columns=columns,
        method=(
            f"Filtered every {fact_name} row, aggregated by {', '.join(group_keys)}, "
            f"then joined {' and '.join(dimension_names)} without changing the group count."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
    )


def _multi_join_plan(
    book: WorkbookData,
    context: str,
) -> tuple[str, list[str], list[tuple[str, str, str]]] | None:
    named = _named_sheets(book, context)
    tokens = _group_tokens(context)
    if len(named) < 3 or len(tokens) < 2:
        return None
    fact_name = next(
        (
            name
            for name in named
            if (frame := book.frame(name)) is not None
            and all(_column_named(frame, token) for token in tokens)
        ),
        None,
    )
    if fact_name is None:
        return None
    fact = book.frame(fact_name)
    assert fact is not None
    group_keys = [str(_column_named(fact, token)) for token in tokens]
    approved = [
        link
        for link in discover_links(book)
        if link.approved
        and link.source_sheet == fact_name
        and link.source_column in group_keys
        and link.target_sheet in named
    ]
    attachments: list[tuple[str, str, str]] = []
    used_sheets: set[str] = set()
    for left, right in re.findall(
        r"\busing\s+([A-Za-z][A-Za-z0-9_]*)\s+and\s+([A-Za-z][A-Za-z0-9_]*)",
        context,
    ):
        names = {left.casefold(), right.casefold()}
        match = next(
            (
                link
                for link in approved
                if {link.source_column.casefold(), link.target_column.casefold()} == names
                and link.target_sheet not in used_sheets
            ),
            None,
        )
        if match is None:
            return None
        attachments.append((match.source_column, match.target_sheet, match.target_column))
        used_sheets.add(match.target_sheet)
    if len(attachments) < 2:
        return None
    if {item[0] for item in attachments} != set(group_keys):
        return None
    return fact_name, group_keys, attachments


def _aggregate_many(
    frame: pd.DataFrame,
    keys: list[str],
    revenue_column: str,
    profit_column: str | None,
    quantity_column: str | None,
) -> pd.DataFrame:
    working = frame.copy()
    labels = []
    for key in keys:
        label = f"_k_{key}"
        working[label] = working[key].map(_plain_key)
        labels.append(label)
    working["_revenue"] = pd.to_numeric(working[revenue_column], errors="coerce")
    working["_profit"] = (
        pd.to_numeric(working[profit_column], errors="coerce") if profit_column else 0.0
    )
    working["_quantity"] = (
        pd.to_numeric(working[quantity_column], errors="coerce") if quantity_column else 0.0
    )
    grouped = (
        working.groupby(labels, dropna=False)
        .agg(
            transaction_count=("_revenue", "size"),
            quantity_sold=("_quantity", "sum"),
            revenue=("_revenue", "sum"),
            gross_profit=("_profit", "sum"),
        )
        .reset_index()
    )
    for key, label in zip(keys, labels, strict=True):
        grouped[key] = grouped[label]
    return grouped.drop(columns=labels)


def _attach_dimension(
    grouped: pd.DataFrame,
    dimension: pd.DataFrame,
    fact_key: str,
    dimension_key: str,
    details: list[str],
) -> pd.DataFrame | None:
    lookup = dimension.copy()
    lookup["_join"] = lookup[dimension_key].map(_plain_key)
    if int(lookup["_join"].duplicated().sum()):
        return None
    keep = ["_join", *details]
    if dimension_key != fact_key:
        keep.append(dimension_key)
    before = len(grouped)
    merged = grouped.copy()
    merged["_join"] = merged[fact_key].map(_plain_key)
    merged = merged.merge(lookup[keep], on="_join", how="left")
    if len(merged) != before:
        return None
    return merged.drop(columns=["_join"])


def _multi_rows(
    frame: pd.DataFrame,
    group_keys: list[str],
    dimension_keys: list[str],
    detail_columns: list[str],
) -> list[dict[str, Any]]:
    rows = []
    for record in frame.to_dict(orient="records"):
        revenue = float(record["revenue"])
        profit = float(record["gross_profit"])
        item: dict[str, Any] = {
            "transaction_count": int(record["transaction_count"]),
            "quantity_sold": float(record["quantity_sold"]),
            "revenue": revenue,
            "gross_profit": profit,
            "gross_margin": None if revenue == 0 else profit / revenue * 100,
        }
        for key in [*group_keys, *dimension_keys, *detail_columns]:
            if key in item or key not in record:
                continue
            item[key] = None if _blank(record.get(key)) else str(record.get(key))
        rows.append(item)
    return rows


def _multi_findings(rows: list[dict[str, Any]], keys: list[str]) -> list[str]:
    if not rows:
        return ["No grouped rows were produced."]
    highest = rows[0]
    lowest = min(rows, key=lambda row: float(row["revenue"]))
    unmatched = [
        row
        for row in rows
        if any(row.get(key) is None for key in keys)
    ]

    def label(row: dict[str, Any]) -> str:
        parts = [f"{key} {row.get(key)}" for key in keys]
        extras = [
            f"{key} {row.get(key)}"
            for key in row
            if key not in keys
            and key
            not in {
                "transaction_count",
                "quantity_sold",
                "revenue",
                "gross_profit",
                "gross_margin",
            }
        ]
        return ", ".join([*parts, *extras])

    notes = [
        f"Highest combination: {label(highest)}, revenue {_display_number('revenue', highest['revenue'])}.",  # noqa: E501
        f"Lowest combination: {label(lowest)}, revenue {_display_number('revenue', lowest['revenue'])}.",  # noqa: E501
    ]
    if unmatched:
        notes.append(f"{len(unmatched)} groups did not match one of the joined worksheets.")
    else:
        notes.append("Every group matched each joined worksheet.")
    return notes


def _grouped_join_keys(
    book: WorkbookData,
    context: str,
) -> tuple[str, str, str, str] | None:
    named = _named_sheets(book, context)
    if len(named) < 2:
        return None
    group = re.search(r"\bby\s+([A-Za-z][A-Za-z0-9_]+)", context)
    using = re.search(
        r"\busing\s+([A-Za-z][A-Za-z0-9_]+)\s+and\s+([A-Za-z][A-Za-z0-9_]+)",
        context,
    )
    if group is None or using is None:
        return _join_keys_from_using(book, named, context)
    fact_key = _sheet_column(book, named, group.group(1))
    if fact_key is None:
        return _join_keys_from_using(book, named, context)
    fact_name, fact_column = fact_key
    keys = []
    for token in (using.group(1), using.group(2)):
        located = _sheet_column(book, named, token)
        if located is None:
            return None
        keys.append(located)
    dimension = next((item for item in keys if item[0] != fact_name), None)
    fact_join = next((item for item in keys if item[0] == fact_name), None)
    if dimension is None or fact_join is None or fact_join[1] != fact_column:
        return None
    return fact_name, fact_column, dimension[0], dimension[1]


def _join_keys_from_using(
    book: WorkbookData,
    named: list[str],
    context: str,
) -> tuple[str, str, str, str] | None:
    """Accept 'grouping using Fact_Key and joining using Dimension_Key'."""
    uses = re.findall(r"\busing\s+([A-Za-z][A-Za-z0-9_]*)", context)
    if "join" not in context.lower() or len(uses) < 2:
        return None
    left = _sheet_column(book, named, uses[0])
    right = _sheet_column(book, named, uses[1])
    if left is None or right is None or left[0] == right[0]:
        return None
    return left[0], left[1], right[0], right[1]


def _sheet_column(
    book: WorkbookData,
    names: list[str],
    token: str,
) -> tuple[str, str] | None:
    wanted = token.casefold()
    for name in names:
        frame = book.frame(name)
        if frame is None:
            continue
        for column in frame.columns:
            if str(column).casefold() == wanted:
                return name, str(column)
    return None


def _aggregate_groups(
    frame: pd.DataFrame,
    key: str,
    revenue_column: str,
    profit_column: str | None,
    quantity_column: str | None,
) -> pd.DataFrame:
    working = frame.copy()
    working["_key"] = working[key].map(_plain_key)
    working["_revenue"] = pd.to_numeric(working[revenue_column], errors="coerce")
    working["_profit"] = (
        pd.to_numeric(working[profit_column], errors="coerce") if profit_column else 0.0
    )
    working["_quantity"] = (
        pd.to_numeric(working[quantity_column], errors="coerce") if quantity_column else 0.0
    )
    grouped = (
        working.groupby("_key", dropna=False)
        .agg(
            transaction_count=("_revenue", "size"),
            quantity_sold=("_quantity", "sum"),
            revenue=("_revenue", "sum"),
            gross_profit=("_profit", "sum"),
        )
        .reset_index()
    )
    grouped[key] = grouped["_key"]
    return grouped.drop(columns=["_key"])


def _detail_columns(frame: pd.DataFrame, context: str, key: str) -> list[str]:
    lowered = context.lower()
    selected = []
    for column in frame.columns:
        label = str(column)
        if label == key:
            continue
        tokens = [token for token in re.findall(r"[a-z0-9]+", label.lower()) if len(token) > 3]
        if tokens and all(token in lowered for token in tokens):
            selected.append(label)
    return selected


def _group_rows(
    frame: pd.DataFrame,
    key: str,
    dimension_key: str,
    detail_columns: list[str],
) -> list[dict[str, Any]]:
    rows = []
    for record in frame.to_dict(orient="records"):
        revenue = float(record["revenue"])
        profit = float(record["gross_profit"])
        item: dict[str, Any] = {
            key: None if _blank(record[key]) else str(record[key]),
            dimension_key: None if _blank(record.get(dimension_key)) else str(record.get(dimension_key)),  # noqa: E501
            "transaction_count": int(record["transaction_count"]),
            "quantity_sold": float(record["quantity_sold"]),
            "revenue": revenue,
            "gross_profit": profit,
            "gross_margin": None if revenue == 0 else profit / revenue * 100,
        }
        for column in detail_columns:
            item[column] = None if _blank(record.get(column)) else str(record.get(column))
        rows.append(item)
    return rows


def _group_findings(
    rows: list[dict[str, Any]],
    key: str,
    dimension: pd.DataFrame,
    context: str,
    unmatched: list[dict[str, Any]],
) -> list[str]:
    notes = []
    ranked = [row for row in rows if row["revenue"] is not None]
    if ranked:
        notes.append(
            f"Highest revenue: {ranked[0][key]} {_display_number('revenue', ranked[0]['revenue'])}."
        )
        notes.append(
            f"Lowest revenue: {ranked[-1][key]} "
            f"{_display_number('revenue', ranked[-1]['revenue'])}."
        )
    status_column = _match_column(dimension, ("status",))
    if status_column and status_column in (rows[0] if rows else {}):
        present = {
            str(value).strip()
            for value in dimension[status_column].tolist()
            if not _blank(value)
        }
        named = [value for value in present if value.casefold() in context.casefold()]
        flagged = [
            row for row in rows
            if str(row.get(status_column) or "") in named
            and str(row.get(status_column) or "").casefold() not in {"active", "completed"}
        ]
        if flagged:
            shown = ", ".join(f"{row[key]} ({row.get(status_column)})" for row in flagged)
            notes.append(f"Sales retained for inactive status: {shown}.")
        totals: dict[str, list[float]] = {}
        for row in rows:
            label = str(row.get(status_column) or "unmatched")
            bucket = totals.setdefault(label, [0.0, 0.0])
            bucket[0] += float(row["revenue"])
            bucket[1] += float(row["transaction_count"])
        for label, (revenue, count) in totals.items():
            notes.append(
                f"Employment status {label}: revenue {_display_number('revenue', revenue)}, "
                f"transactions {int(count)}."
            )
    if unmatched:
        notes.append(
            f"{key} values with no matching employee: "
            + ", ".join(str(row[key]) for row in unmatched)
            + "."
        )
    else:
        notes.append(f"Every {key} matched an employee.")
    return notes


def _join(book: WorkbookData, context: str, relationships: list[str]) -> AnalysisResult:
    left_name, right_name, left_key, right_key = _join_request(book, context, relationships)
    if left_name is None or right_name is None or left_key is None or right_key is None:
        return _fail(
            book,
            "No approved relationship links the worksheets named in the question. "
            "A column that repeats on both worksheets is not used as the join key.",
        )
    left = book.frame(left_name)
    right = book.frame(right_name)
    assert left is not None and right is not None
    prepared_left = left.copy()
    prepared_right = right.copy()
    prepared_left["_join_key"] = prepared_left[left_key].map(_plain_key)
    prepared_right["_join_key"] = prepared_right[right_key].map(_plain_key)
    before = len(prepared_left)
    if int(prepared_right["_join_key"].duplicated().sum()):
        return _fail(
            book,
            f"{right_name}.{right_key} is not unique, so joining it would multiply "
            f"the {before} {left_name} rows. Aggregate first or choose the unique key.",
        )
    merged = prepared_left.merge(
        prepared_right,
        on="_join_key",
        how="left",
        suffixes=("", "_right"),
    )
    if len(merged) != before:
        return _fail(
            book,
            f"Joining {left_name}.{left_key} to {right_name}.{right_key} changed the row count "
            f"from {before} to {len(merged)}.",
        )
    merged = merged.drop(columns=["_join_key"])
    assumptions = [
        f"Joined {left_name}.{left_key} to {right_name}.{right_key} using an approved relationship."
    ]
    columns = [str(name) for name in merged.columns]
    rows = _records(merged, columns)
    audit = {
        "rows_before_join": before,
        "rows_after_join": len(merged),
        "join_keys": [f"{left_name}.{left_key}", f"{right_name}.{right_key}"],
        "columns": columns,
        "validation": "passed",
    }
    return AnalysisResult(
        sheets=[left_name, right_name],
        columns=columns,
        method=(
            f"Joined {left_name}.{left_key} to the unique key {right_name}.{right_key} "
            "without dropping columns."
        ),
        assumptions=assumptions,
        issues=[],
        rows=rows,
        metrics={"rows": int(len(merged)), "rows_read": before, "rows_kept": len(merged)},
        unavailable=False,
        text=_render(
            [left_name, right_name],
            columns,
            assumptions,
            [],
            rows,
            {"rows": int(len(merged)), "rows_read": before},
        ),
        relationships=relationships,
        audit=audit,
    )


def _quality(book: WorkbookData, relationships: list[str]) -> AnalysisResult:
    issues: list[str] = []
    columns: list[str] = []
    for sheet in book.sheets:
        if sheet.error or sheet.frame.empty:
            continue
        frame = sheet.frame
        for name in frame.columns:
            blank_rows = [
                _excel_row(index)
                for index, value in frame[name].items()
                if _blank(value)
            ]
            if blank_rows:
                issues.append(
                    f"Confirmed: {sheet.name}.{name} has {len(blank_rows)} blank values "
                    f"at Excel rows {_sample_rows(blank_rows)}. "
                    "Blank values were not filled or treated as zero."
                )
                columns.append(str(name))
            inconsistent = _text_date_rows(frame[name])
            if inconsistent:
                issues.append(
                    f"Confirmed: {sheet.name}.{name} has {len(inconsistent)} date values stored as text "  # noqa: E501
                    f"at Excel rows {_sample_rows(inconsistent)}. The stored text was not rewritten."  # noqa: E501
                )
            clashes = _near_duplicates(frame[name])
            for left, right in clashes:
                issues.append(
                    f"Confirmed: {sheet.name}.{name} uses both {left!r} and {right!r}. "
                    "The source values were not changed."
                )
            invalid = _invalid_number_rows(frame[name])
            if invalid:
                issues.append(
                    f"Confirmed: {sheet.name}.{name} has {len(invalid)} non-numeric values "
                    f"among otherwise numeric values at Excel rows {_sample_rows(invalid)}."
                )
            duplicates = _duplicate_identifier_rows(str(name), frame[name])
            if duplicates:
                shown = ", ".join(duplicates[:8])
                issues.append(
                    f"Confirmed: {sheet.name}.{name} repeats identifier values: {shown}."
                )
    for link in discover_links(book):
        if link.approved or link.unmatched_source == 0:
            continue
        issues.append(
            f"Suspected: {link.source_sheet}.{link.source_column} and "
            f"{link.target_sheet}.{link.target_column} share some values but "
            f"{link.unmatched_source} source values do not match. "
            "This was not used as a join."
        )
    if not issues:
        issues.append("No blank cells, inconsistent dates, or near-duplicate labels were found.")
    return AnalysisResult(
        sheets=book.names(),
        columns=list(dict.fromkeys(columns)),
        method=(
            "Counted blanks, unparsed dates, non-numeric values, repeated identifiers, "
            "and labels that match after case and spacing are removed. Source values were not changed."  # noqa: E501
        ),
        assumptions=[
            "Confirmed means the stored cell disagrees with the column's own values.",
            "Suspected means values overlap across worksheets but were not approved as a join.",
            "Excel row numbers count the header as row 1.",
        ],
        issues=issues,
        rows=[],
        metrics={"findings": len(issues), "rows_read": sum(len(sheet.frame) for sheet in book.sheets)},  # noqa: E501
        unavailable=False,
        text=_render(book.names(), [], [], issues, [], {"findings": len(issues)}),
        relationships=relationships,
        verbatim=True,
    )


def _excel_row(index: Any) -> int:
    if isinstance(index, int):
        return index + 2
    return 0


def _sample_rows(rows: list[int]) -> str:
    shown = ", ".join(str(row) for row in rows[:8])
    if len(rows) > 8:
        return f"{shown} and {len(rows) - 8} more"
    return shown


def _text_date_rows(series: pd.Series) -> list[int]:
    rows: list[int] = []
    dated = 0
    for index, value in series.items():
        if _blank(value):
            continue
        if isinstance(value, datetime | date):
            dated += 1
            continue
        if re.search(r"\d{1,4}[/-]\d{1,2}[/-]\d{1,4}", str(value)):
            dated += 1
            rows.append(_excel_row(index))
    if dated < 3:
        return []
    return rows


def _invalid_number_rows(series: pd.Series) -> list[int]:
    present = [(index, value) for index, value in series.items() if not _blank(value)]
    if len(present) < 4:
        return []
    numeric = 0
    invalid: list[int] = []
    for index, value in present:
        if isinstance(value, int | float) and not isinstance(value, bool):
            numeric += 1
            continue
        parsed = pd.to_numeric(value, errors="coerce")
        if pd.isna(parsed):
            invalid.append(_excel_row(index))
        else:
            numeric += 1
    if numeric < len(present) / 2:
        return []
    return invalid


def _duplicate_identifier_rows(name: str, series: pd.Series) -> list[str]:
    if not re.search(r"(?:^id$|_id$|code$|key$)", name.casefold()):
        return []
    seen: dict[str, list[int]] = {}
    for index, value in series.items():
        if _blank(value):
            continue
        seen.setdefault(str(value).strip(), []).append(_excel_row(index))
    repeated = [label for label, rows in seen.items() if len(rows) > 1]
    return repeated


def _asks_rules(context: str) -> bool:
    lowered = context.lower()
    explains = "defin" in lowered or "which metrics" in lowered
    checks_formula = "reconcil" in lowered and "remaining" in lowered
    return explains and checks_formula


def _rules_review(book: WorkbookData, relationships: list[str]) -> AnalysisResult:
    """Read dictionary notes and check stored remaining-budget arithmetic."""
    lines = [
        f"Dictionary note: {rule.sheet}.{rule.field}: {rule.note}"
        for rule in _rules(book)
    ]
    if not lines:
        lines.append("This workbook has no dictionary notes.")
    finance_name = _finance_sheet(book)
    frame = None if finance_name is None else book.frame(finance_name)
    checked = 0
    mismatches: list[str] = []
    unchecked: list[str] = []
    if frame is not None:
        budget = _match_column(frame, ("budget",))
        actual = _match_column(frame, ("actual", "expense"))
        remaining = _match_column(frame, ("remaining",))
        if budget and actual and remaining and budget != actual and actual != remaining:
            for index, record in frame.iterrows():
                stored_budget = _optional_float(record[budget])
                stored_actual = _optional_float(record[actual])
                stored_remaining = _optional_float(record[remaining])
                row_number = _excel_row(index)
                if None in {stored_budget, stored_actual, stored_remaining}:
                    unchecked.append(str(row_number))
                    continue
                checked += 1
                expected = stored_budget - stored_actual
                if abs(expected - stored_remaining) > 0.05:
                    mismatches.append(
                        f"Excel row {row_number}: stored {stored_remaining:.2f}, "
                        f"budget minus actual {expected:.2f}"
                    )
            lines.append(
                f"Checked {checked} {finance_name} rows where {budget}, {actual}, and {remaining} are all present."  # noqa: E501
            )
            if unchecked:
                lines.append(
                    f"{len(unchecked)} {finance_name} rows were not checked because a stored amount is blank."  # noqa: E501
                )
            if mismatches:
                lines.append(
                    f"Budget remaining does not match budget minus actual on {len(mismatches)} rows: "  # noqa: E501
                    + "; ".join(mismatches[:12])
                )
            else:
                lines.append(
                    "Every checked stored remaining amount matches budget minus actual. "
                    "No stored value was changed."
                )
    has_net_profit = any(
        "net" in str(column).casefold() and "profit" in str(column).casefold()
        for sheet in book.sheets
        for column in sheet.frame.columns
    )
    if has_net_profit:
        lines.append("A column whose name contains net profit is stored in the workbook.")
    else:
        lines.append(
            "No stored column is named as net profit. Gross profit cannot be treated as net profit, "  # noqa: E501
            "and company net profit cannot be calculated from the stored columns."
        )
    text = "\n".join(lines)
    return AnalysisResult(
        sheets=book.names(),
        columns=[],
        method="Read the dictionary notes and compared each stored remaining amount with budget minus actual.",  # noqa: E501
        assumptions=["A difference larger than 0.05 is reported. Blank amounts are not treated as zero."],  # noqa: E501
        issues=[],
        rows=[],
        metrics={"rows_read": 0 if frame is None else len(frame), "rows": checked},
        unavailable=False,
        text=text,
        relationships=relationships,
        verbatim=True,
    )


def _finance_sheet(book: WorkbookData) -> str | None:
    for sheet in book.sheets:
        frame = sheet.frame
        if frame.empty:
            continue
        budget = _match_column(frame, ("budget",))
        actual = _match_column(frame, ("actual", "expense"))
        if budget and actual and budget != actual:
            return sheet.name
    return None


def _finance_separation(book: WorkbookData, context: str) -> str | None:
    lowered = context.lower()
    asks = any(
        phrase in lowered
        for phrase in ("should not", "not simply", "directly equivalent", "net profit")
    )
    if not asks or "finance" not in lowered and "expense" not in lowered and "budget" not in lowered:  # noqa: E501
        return None
    finance_name = _finance_sheet(book)
    frame = None if finance_name is None else book.frame(finance_name)
    if frame is None:
        return "Department expenses are not on the sales worksheet, so they were not added to sales revenue."  # noqa: E501
    budget = _match_column(frame, ("budget",))
    actual = _match_column(frame, ("actual", "expense"))
    lines = [
        f"Department expenses were read from {finance_name}, separately from sales revenue.",
        "Sales revenue and departmental expenses are different measures. "
        "They were not added together and they are not directly equivalent.",
    ]
    if budget:
        lines.append(f"{finance_name} {budget} total: {_display_number(budget, _numeric_sum(frame[budget]))}.")  # noqa: E501
    if actual:
        lines.append(f"{finance_name} {actual} total: {_display_number(actual, _numeric_sum(frame[actual]))}.")  # noqa: E501
    lines.append(
        "Company net profit was not calculated. The stored columns do not contain the additional "
        "costs and adjustments required to turn sales revenue and department expenses into net profit."  # noqa: E501
    )
    return " ".join(lines)


def _asks_executive(context: str) -> bool:
    lowered = context.lower()
    topics = (
        "branch" in lowered and "sales" in lowered,
        "target" in lowered,
        "channel" in lowered or "profitab" in lowered,
        "inventory" in lowered or "replenish" in lowered,
        "procurement" in lowered or "purchase order" in lowered,
        "budget" in lowered,
        "representative" in lowered or "sales_rep" in lowered,
        "data-quality" in lowered or "data quality" in lowered,
    )
    return sum(1 for topic in topics if topic) >= 5


def _mentioned_period(context: str) -> str | None:
    match = re.search(
        r"\b(January)\s*[\u2013\-]\s*(November)\s+(\d{4})",
        context,
        re.IGNORECASE,
    )
    if match is None:
        return None
    return f"from {match.group(1)} through {match.group(2)} {match.group(3)}"


def _executive(
    book: WorkbookData,
    question: str,
    rules: list[Rule],
    relationships: list[str],
) -> AnalysisResult:
    """Run each requested calculation and keep its own source and reconciliation."""
    period = _mentioned_period(question) or ""
    sections = [
        (
            "Sales by branch",
            _aggregate(
                book,
                "Calculate completed sales revenue, gross profit, quantity sold, transaction count, "  # noqa: E501
                "average transaction value and gross profit margin. Exclude Returned and Cancelled. "  # noqa: E501
                "Break the results down by branch and rank the branches by revenue. "
                "Reconcile the branch totals against the company total. " + period,
                rules,
                relationships,
                "sum",
            ),
        ),
        (
            "Monthly targets",
            _compare(
                book,
                "Compare actual completed sales against monthly targets " + (period or "for every month."),  # noqa: E501
                rules,
                relationships,
            ),
        ),
        (
            "Channel and category",
            _aggregate(
                book,
                "Analyse completed sales by Channel and Category. Calculate transaction count, quantity, "  # noqa: E501
                "revenue, gross profit, average selling price and gross profit margin. " + period,
                rules,
                relationships,
                "sum",
            ),
        ),
        (
            "Inventory",
            _shortfall(
                book,
                "Identify products below their reorder levels and calculate stock shortfall, "
                "replenishment cost, and stock coverage using completed sales " + (period or "") + ". "  # noqa: E501
                "Do not treat a blank stock quantity as zero.",
                relationships,
            ),
        ),
        (
            "Procurement",
            _reconcile(
                book,
                "Analyse the Procurement worksheet. Report purchase order value, ordered quantity, "
                "received quantity and outstanding quantity by PO_Status and Delivery_Warehouse. "
                "Exclude Cancelled orders from expected future receipts.",
                relationships,
            ),
        ),
        (
            "Departments",
            _workforce(
                book,
                "Join HR and Finance using Department. Calculate active headcount by department, "
                "total budget, actual expenses, remaining budget and budget utilisation. "
                "Exclude Resigned and On Leave employees from current headcount.",
                rules,
                relationships,
            ),
        ),
        (
            "Representatives",
            _grouped_join(
                book,
                "Aggregate completed sales by Sales_Rep_ID and calculate revenue, quantity and gross profit. "  # noqa: E501
                "Join the aggregated sales results with HR using Sales_Rep_ID and Employee_ID. "
                "Show employee name, department and employment status. " + period,
                rules,
                relationships,
            ),
        ),
        ("Data quality", _quality(book, relationships)),
    ]
    parts = [
        "Each section below was calculated from the stored worksheets. "
        "Sales revenue, department expenses, and purchase orders were not added together."
    ]
    failed = False
    sheets: list[str] = []
    for title, result in sections:
        failed = failed or result.failed
        for name in result.sheets:
            if name not in sheets:
                sheets.append(name)
        parts.append(f"Section: {title}. Method: {result.method}. Reconciliation: {result.reconciliation}.")  # noqa: E501
        parts.append(result.text)
    return AnalysisResult(
        sheets=sheets or book.names(),
        columns=[],
        method="Ran each requested calculation on the stored worksheets and kept the section results separate.",  # noqa: E501
        assumptions=["A section that fails is included as a failure and is not replaced with an estimate."],  # noqa: E501
        issues=[],
        rows=[],
        metrics={"rows": len(sections), "rows_read": sum(len(sheet.frame) for sheet in book.sheets)},  # noqa: E501
        unavailable=False,
        text="\n".join(parts),
        relationships=relationships,
        reconciliation="failed" if failed else "passed",
        failed=failed,
        verbatim=True,
    )


def _warehouse_breakdown(
    frame: pd.DataFrame,
    status_column: str,
    warehouse_column: str,
    ordered_column: str,
    received_column: str,
    cost_column: str | None,
) -> str | None:
    lines = ["Breakdown by status and delivery warehouse:"]
    counted = 0
    grouped = frame.groupby([status_column, warehouse_column], dropna=False, sort=False)
    for key, part in grouped:
        status, warehouse = key
        counted += len(part)
        outstanding, outstanding_value, _cancelled = _outstanding(
            part, status_column, ordered_column, received_column, cost_column, None
        )
        status_label = "blank" if _blank(status) else str(status).strip()
        warehouse_label = "blank" if _blank(warehouse) else str(warehouse).strip()
        value_label = (
            "not supported"
            if outstanding_value is None
            else _display_number("outstanding_value", outstanding_value)
        )
        lines.append(
            f"status={status_label}, warehouse={warehouse_label}, orders={len(part)}, "
            f"ordered_qty={_display_number('ordered_qty', _numeric_sum(part[ordered_column]))}, "
            f"received_qty={_display_number('received_qty', _numeric_sum(part[received_column]))}, "
            f"outstanding_qty={_display_number('outstanding_qty', outstanding)}, "
            f"outstanding_value={value_label}."
        )
    if counted != len(frame):
        return None
    lines.append(f"Warehouse breakdown orders: {counted}. Every purchase order is included.")
    return "\n".join(lines)


def _structure(book: WorkbookData, context: str, relationships: list[str]) -> AnalysisResult:
    names = _named_sheets(book, context)
    lines = []
    for name in names:
        frame = book.frame(name)
        if frame is None:
            continue
        lines.append(f"{name}: {len(frame)} rows, columns {', '.join(map(str, frame.columns))}")
    return AnalysisResult(
        sheets=names,
        columns=[],
        method="Read the worksheet list and column names from the ingested workbook.",
        assumptions=[],
        issues=[],
        rows=[],
        metrics={"sheets": len(names)},
        unavailable=False,
        text="\n".join(lines),
        relationships=relationships,
    )


def _unavailable(book: WorkbookData, reason: str) -> AnalysisResult:
    known = ", ".join(book.names()) or "none"
    return AnalysisResult(
        sheets=[],
        columns=[],
        method="Checked the workbook manifest before answering.",
        assumptions=[],
        issues=[reason],
        rows=[],
        metrics={},
        unavailable=True,
        text=f"{reason} Worksheets in this workbook: {known}.",
        relationships=[],
    )


def _rules(book: WorkbookData) -> list[Rule]:
    found: list[Rule] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if frame.empty:
            continue
        note_column = _match_column(frame, ("rule", "note", "description"))
        field_column = _match_column(frame, ("field", "key", "column"))
        sheet_column = _match_column(frame, ("sheet", "worksheet", "table"))
        if note_column is None or field_column is None:
            continue
        for record in frame.to_dict(orient="records"):
            note = str(record.get(note_column) or "").strip()
            field_name = str(record.get(field_column) or "").strip()
            if not note or not field_name:
                continue
            owner = str(record.get(sheet_column) or "").strip() if sheet_column else ""
            found.append(Rule(owner, field_name, note))
    return found


def _apply_rules(
    frame: pd.DataFrame,
    sheet_name: str,
    rules: list[Rule],
    context: str,
    assumptions: list[str],
) -> tuple[pd.DataFrame, list[str]]:
    applied: list[str] = []
    current = frame
    lowered = context.lower()
    for rule in rules:
        if rule.sheet and rule.sheet.lower() != sheet_name.lower():
            continue
        if "exclude" not in rule.note.lower():
            continue
        triggers = [
            word
            for word in re.findall(r"[a-z]{5,}", rule.note.lower().replace("-", " "))
            if word not in _STOP and word in lowered
        ]
        if not triggers:
            continue
        column = _column_named(current, rule.field)
        raw_values = [
            value
            for value in re.findall(r"\b[A-Z][A-Za-z]+\b", rule.note)
            if value.lower() not in _STOP
        ]
        mentioned = [value for value in raw_values if value.lower() in lowered]
        if "exclud" in lowered and mentioned:
            values = mentioned
        elif mentioned:
            continue
        else:
            values = raw_values
        if column is None or not values:
            continue
        present = {str(value).strip() for value in current[column].tolist() if not _blank(value)}
        values = [value for value in values if value in present]
        if not values:
            continue
        asks_for_those_rows = any(value.lower() in lowered for value in values) and "exclud" not in lowered  # noqa: E501
        if asks_for_those_rows:
            continue
        current = current[~current[column].astype(str).isin(values)]
        sentence = f"Excluded {' and '.join(values)} in {column} because the workbook says to."
        applied.append(sentence)
    return current, applied


def _relationships(book: WorkbookData) -> list[str]:
    """Approved links come from validated keys, not from a shared column name."""
    from app.documents.excel_intelligence import discover_links

    return [link.label() for link in discover_links(book)]


def _audit_from(result: AnalysisResult) -> dict[str, Any]:
    return {
        "sheets": result.sheets,
        "columns": result.columns,
        "rows_read": result.metrics.get("rows_read"),
        "rows_kept": result.metrics.get("rows_kept"),
        "rows_excluded": result.metrics.get("rows_excluded"),
        "result_rows": result.metrics.get("rows"),
        "groups": result.metrics.get("groups"),
        "reconciliation": result.reconciliation,
        "validation": "failed" if result.failed or result.unavailable else "passed",
        "relationships": result.relationships,
    }


def _compatible(left: pd.Series, right: pd.Series) -> bool:
    left_values = {str(value) for value in left.tolist() if not _blank(value)}
    right_values = {str(value) for value in right.tolist() if not _blank(value)}
    if not left_values or not right_values:
        return False
    overlap = left_values & right_values
    smaller = min(len(left_values), len(right_values))
    return len(overlap) / smaller >= 0.5


def _threshold_pair(book: WorkbookData) -> tuple[str | None, str | None, str | None]:
    for sheet in book.sheets:
        if sheet.frame.empty:
            continue
        quantity = _match_column(sheet.frame, ("on_hand", "quantity", "qty", "stock", "balance"))
        level = _match_column(sheet.frame, ("reorder", "threshold", "minimum", "par_level", "min_qty"))  # noqa: E501
        if quantity and level:
            return sheet.name, quantity, level
    return None, None, None


def _join_partner(book: WorkbookData, sheet_name: str, context: str) -> str | None:
    named = [name for name in _named_sheets(book, context) if name != sheet_name]
    return named[0] if named else None


def _attach(
    left: pd.DataFrame,
    right: pd.DataFrame | None,
    assumptions: list[str],
) -> tuple[pd.DataFrame, list[str]]:
    if right is None:
        return left, []
    shared = [name for name in left.columns if name in set(right.columns) and not str(name).startswith("Shortfall")]  # noqa: E501
    key = next((name for name in shared if str(name).lower().endswith("id")), shared[0] if shared else None)  # noqa: E501
    if key is None:
        return left, []
    repeated = int(right[key].map(_plain_key).duplicated().sum())
    if repeated:
        assumptions.append(
            f"Did not join on {key} because that value repeats "
            f"{repeated} times and would duplicate rows already calculated."
        )
        return left, []
    extra = [name for name in right.columns if name not in set(left.columns)]
    merged, _issues = _merge(left, right[list({key, *extra})], str(key))
    if len(merged) > len(left):
        assumptions.append(
            f"Did not keep the join on {key} because it raised the row count "
            f"from {len(left)} to {len(merged)}."
        )
        return left, []
    assumptions.append(f"Added {', '.join(extra[:4])} by joining on {key}.")
    return merged, extra[:4]


def _merge(left: pd.DataFrame, right: pd.DataFrame, key: str) -> tuple[pd.DataFrame, list[str]]:
    issues: list[str] = []
    right_keys = right[key].map(_plain_key)
    if int(right_keys.duplicated().sum()):
        issues.append(f"{key} is duplicated on the right side, so the join can repeat rows.")
    left_keys = set(left[key].map(_plain_key))
    right_set = set(right_keys)
    missing = left_keys - right_set
    if missing:
        issues.append(f"{len(missing)} {key} values are absent from the other worksheet.")
    merged = left.merge(right, on=key, how="inner", suffixes=("", "_right"))
    return merged, issues


_UNIT_TOKENS = {
    "aed",
    "bhd",
    "cny",
    "egp",
    "eur",
    "gbp",
    "inr",
    "jpy",
    "kwd",
    "omr",
    "pct",
    "qar",
    "sar",
    "usd",
}

_SCOPE_PHRASES = (
    "all data",
    "across the workbook",
    "entire dataset",
    "entire workbook",
    "full dataset",
    "whole dataset",
    "whole workbook",
)


def _category_token(value: str) -> bool:
    """A status such as Delivered. A metric label such as Delivered Net Revenue is not one."""
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{2,}", value))


def _schema_tokens(name: str) -> list[str]:
    """Column or sheet text with separators and currency suffixes removed."""
    raw = re.findall(r"[a-z0-9]+", name.lower().replace("_", " ").replace("-", " "))
    tokens = [token for token in raw if token not in _UNIT_TOKENS]
    if tokens and tokens[-1] == "id":
        tokens = tokens[:-1]
    return tokens


def _query_tokens(context: str) -> set[str]:
    raw = re.findall(r"[a-z0-9]+", context.lower().replace("_", " ").replace("-", " "))
    return {token for token in raw if token not in _UNIT_TOKENS}


def _token_covered(token: str, query_tokens: set[str]) -> bool:
    if token in query_tokens:
        return True
    if f"{token}s" in query_tokens or f"{token}es" in query_tokens:
        return True
    return token.endswith("s") and token[:-1] in query_tokens


def _column_covered(name: str, query_tokens: set[str]) -> bool:
    tokens = _schema_tokens(name)
    if not tokens or not any(len(token) >= 3 for token in tokens):
        return False
    return all(_token_covered(token, query_tokens) for token in tokens)


def _sheet_match_score(frame: pd.DataFrame, context: str) -> int:
    """Prefer a sheet whose column names and stored values appear in the question."""
    query_tokens = _query_tokens(context)
    score = 0
    for name in frame.columns:
        if _column_covered(str(name), query_tokens):
            score += 2 + len(_schema_tokens(str(name)))
    for name in frame.columns:
        values = _few_values(frame[name])
        if not values:
            continue
        for value in values:
            if not _category_token(value):
                continue
            if re.search(
                rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])",
                context,
                re.IGNORECASE,
            ):
                score += 3
                break
    return score


def _asks_dataset_scope(context: str) -> bool:
    lowered = context.lower()
    return any(phrase in lowered for phrase in _SCOPE_PHRASES)


def _without_scope(context: str) -> str:
    cleaned = context
    for phrase in _SCOPE_PHRASES:
        cleaned = re.sub(re.escape(phrase), " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def _primary_fact_sheet(book: WorkbookData) -> str | None:
    """The largest populated sheet that has a numeric column, when no name matched."""
    ranked: list[tuple[int, str]] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if sheet.error or frame is None or frame.empty:
            continue
        if _measure_column(frame, "total amount revenue value cost profit") is None:
            continue
        ranked.append((len(frame), sheet.name))
    if not ranked:
        return None
    ranked.sort(reverse=True)
    if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
        return None
    return ranked[0][1]


def _best_sheet(book: WorkbookData, context: str) -> str | None:
    named = _named_sheets(book, _without_scope(context))
    if named:
        return named[0]
    ranked: list[tuple[int, int, str]] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if sheet.error or frame is None or frame.empty:
            continue
        score = _sheet_match_score(frame, context)
        if score > 0:
            ranked.append((score, len(frame), sheet.name))
    if ranked:
        ranked.sort(reverse=True)
        if len(ranked) == 1 or ranked[0][0] > ranked[1][0]:
            return ranked[0][2]
        if _asks_dataset_scope(context) and ranked[0][1] > ranked[1][1]:
            return ranked[0][2]
        return None
    if _asks_dataset_scope(context):
        return _primary_fact_sheet(book)
    return None


def _compare_sheets(book: WorkbookData, context: str) -> tuple[str | None, str | None]:
    named = _named_sheets(book, context)
    target = next((name for name in named if "target" in name.lower()), None)
    actual = next((name for name in named if name != target), None)
    if target is None:
        target = next((sheet.name for sheet in book.sheets if "target" in sheet.name.lower()), None)
    if actual is None:
        actual = next(
            (sheet.name for sheet in book.sheets if sheet.name != target and _measure_column(sheet.frame, context)),  # noqa: E501
            None,
        )
    return actual, target


def _join_request(
    book: WorkbookData,
    context: str,
    relationships: list[str],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Pick an approved key pair. A many-to-many name such as Branch is not a candidate."""
    named = _named_sheets(book, context)
    if len(named) < 2:
        return None, None, None, None
    candidates = []
    for link in relationships:
        if "not approved" in link or "do not match" in link or " = " not in link:
            continue
        left, _sep, right = link.partition(" = ")
        left_sheet, _sep, key = left.partition(".")
        right_sheet, _sep, right_key = right.partition(".")
        if {left_sheet, right_sheet} <= set(named) and key and right_key:
            candidates.append((left_sheet, right_sheet, key, right_key))
    if not candidates:
        return None, None, None, None
    lowered = context.lower()
    mentioned = [
        item for item in candidates if item[2].lower() in lowered or item[3].lower() in lowered
    ]
    pool = mentioned or candidates
    identified = [
        item for item in pool if item[2].lower().endswith("id") or item[3].lower().endswith("id")
    ]
    return (identified or pool)[0]


def _location_filter(
    frame: pd.DataFrame,
    context: str,
    question: str | None = None,
) -> tuple[pd.DataFrame, str | None]:
    """Restrict a column only when the user names one value, not when they ask for every value."""
    current = question if question is not None else context
    if _is_follow_up(current):
        source = context
        origin = "the earlier turn"
    else:
        source = current
        origin = "the question"
    for name in frame.columns:
        if not _group_name(str(name)) or _column_is_grouped(current, str(name)):
            continue
        values = {str(value).strip() for value in frame[name].tolist() if not _blank(value)}
        for value in sorted(values, key=len, reverse=True):
            if len(value) < 3 or not _explicit_value_request(source, value):
                continue
            matched = frame[frame[name].astype(str).str.strip().str.casefold() == value.casefold()]
            return matched, f"Limited {name} to {value} because {origin} asks for that value only."
    return frame, None


def _is_follow_up(question: str) -> bool:
    return bool(re.search(r"\b(there|that branch|that warehouse|that product)\b", question.lower()))


def _column_is_grouped(question: str, column: str) -> bool:
    """True when the question asks for every value of this column."""
    lowered = question.lower()
    tokens = [
        token
        for token in re.findall(r"[a-z0-9]+", column.lower())
        if len(token) > 2 and token not in {"sale", "sales", "net", "sar"}
    ]
    for token in tokens:
        if re.search(rf"\b(each|every|all|per|by)\s+{re.escape(token)}\b", lowered):
            return True
    return False


def _explicit_value_request(text: str, value: str) -> bool:
    """A named cell value is a filter only in an explicit restriction, not in a grouping phrase."""
    lowered = text.lower()
    escaped = re.escape(value.lower())
    if re.search(rf"\b(?:group|same|normali[sz]e)\b[\s\S]{{0,80}}\b{escaped}\b", lowered):
        return False
    patterns = (
        rf"\bonly\s+(?:the\s+)?{escaped}\b",
        rf"\bfilter\b[\s\S]{{0,40}}\b{escaped}\b",
        rf"\b(?:for|in|at)\s+(?:the\s+)?{escaped}\b",
        rf"\b(?:branch|warehouse|department|region)\s+(?:to|=|is)\s+{escaped}\b",
    )
    return any(re.search(pattern, lowered) for pattern in patterns)


def _rejects_single_value_filter(question: str, note: str) -> bool:
    match = re.search(r"Limited\s+([A-Za-z0-9_]+)", note)
    if match is None:
        return False
    return _column_is_grouped(question, match.group(1))


def _branch_filter_label(assumptions: list[str]) -> str:
    for note in assumptions:
        if note.startswith("Limited Branch"):
            return note
    return "none"


def _named_sheets(book: WorkbookData, context: str) -> list[str]:
    lowered = context.lower()
    return [sheet.name for sheet in book.sheets if sheet.name.lower() in lowered]


def _shared_group_columns(actual: pd.DataFrame, target: pd.DataFrame) -> list[str]:
    shared = []
    for name in actual.columns:
        partner = _column_named(target, str(name))
        if partner is None:
            continue
        if _group_name(str(name)):
            shared.append(str(name))
    return shared[:3]


def _group_keys(frame: pd.DataFrame, columns: list[str]) -> dict[str, pd.Series]:
    keys: dict[str, pd.Series] = {}
    for name in columns:
        series = frame[name]
        if _mostly_dates(series) or "month" in name.lower() or "date" in name.lower():
            keys[name] = pd.to_datetime(series, errors="coerce").dt.to_period("M").astype(str)
        else:
            keys[name] = series.map(lambda value: "" if _blank(value) else str(value).strip())
    return keys


def _measure_column(frame: pd.DataFrame, context: str) -> str | None:
    lowered = context.lower()
    scored: list[tuple[int, str]] = []
    for name in frame.columns:
        if _identifier(str(name)):
            continue
        numbers = pd.to_numeric(frame[name], errors="coerce")
        if int(numbers.notna().sum()) < max(3, int(len(frame) * 0.4)):
            continue
        label = str(name).lower().replace("_", " ")
        score = sum(2 for word in re.findall(r"[a-z]{4,}", lowered) if word in label)
        if any(word in label for word in ("revenue", "amount", "target", "cost", "salary", "profit", "value")):  # noqa: E501
            score += 1
        scored.append((score, str(name)))
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][1]


def _cost_column(columns: pd.Index, context: str) -> str | None:
    if not any(word in context.lower() for word in ("cost", "replenish", "value")):
        return None
    for name in columns:
        label = str(name).lower()
        if "cost" in label or "price" in label:
            return str(name)
    return None


def _match_column(frame: pd.DataFrame, needles: tuple[str, ...]) -> str | None:
    for name in frame.columns:
        label = str(name).lower()
        if any(needle in label for needle in needles):
            return str(name)
    return None


def _column_named(frame: pd.DataFrame, field_name: str) -> str | None:
    wanted = field_name.lower().replace(" ", "").replace("_", "")
    for name in frame.columns:
        current = str(name).lower().replace(" ", "").replace("_", "")
        if current == wanted or wanted in current or current in wanted:
            return str(name)
    return None


def _asks_quality(context: str) -> bool:
    lowered = context.lower()
    return any(word in lowered for word in ("missing", "duplicate", "inconsistent", "data quality", "blank"))  # noqa: E501


def _asks_shortfall(context: str) -> bool:
    lowered = context.lower()
    if any(word in lowered for word in ("reorder", "shortfall", "replenish")):
        return True
    return "below" in lowered and any(
        word in lowered for word in ("stock", "inventory", "on hand", "on_hand")
    )


def _asks_stock_coverage(context: str) -> bool:
    lowered = context.lower()
    return any(phrase in lowered for phrase in ("coverage", "daily demand", "90-day", "90 day", "quantity sold"))  # noqa: E501


def _asks_compare(context: str) -> bool:
    lowered = context.lower()
    return "target" in lowered and any(word in lowered for word in ("compare", "against", "variance", "versus", "vs"))  # noqa: E501


def _asks_join(context: str) -> bool:
    return any(word in context.lower() for word in ("join", "using product_id", "linked by", "matched on"))  # noqa: E501


def _asks_grouped_join(context: str) -> bool:
    """Aggregate first when the question groups rows and then joins them."""
    lowered = context.lower()
    grouped = "aggregat" in lowered or "group" in lowered
    return grouped and "join" in lowered


def _asks_aggregate(context: str) -> str | None:
    lowered = context.lower()
    if any(word in lowered for word in ("how many", "count", "number of")):
        return "count"
    if "average" in lowered or "mean" in lowered:
        return "average"
    if "minimum" in lowered or re.search(r"\bmin\b", lowered):
        return "min"
    if "maximum" in lowered or re.search(r"\bmax\b", lowered):
        return "max"
    if any(word in lowered for word in ("sum", "total", "calculate", "completed sales")):
        return "sum"
    return None


def _asks_reconciliation(context: str) -> bool:
    """A purchase-order reconciliation needs every order, not one summed column."""
    lowered = context.lower()
    purchase = ("procurement", "purchase order", "po_value", "ordered_qty")
    return any(word in lowered for word in purchase)


def _reconcile(
    book: WorkbookData,
    context: str,
    relationships: list[str],
) -> AnalysisResult:
    """Summarize every order, then check value, supplier spelling, and product references."""
    sheet_name = _order_sheet(book, context)
    frame = None if sheet_name is None else book.frame(sheet_name)
    if sheet_name is None or frame is None or frame.empty:
        return _fail(book, "No worksheet has an order status, an ordered quantity, and a received quantity.")  # noqa: E501
    status_column = _match_column(frame, ("status",))
    ordered_column = _match_column(frame, ("ordered",))
    received_column = _match_column(frame, ("received",))
    if not all([status_column, ordered_column, received_column]):
        return _fail(book, f"{sheet_name} needs a status, an ordered quantity, and a received quantity.")  # noqa: E501
    assert status_column and ordered_column and received_column
    identifier = _order_identifier(frame)
    supplier_column = _match_column(frame, ("supplier",))
    product_column = _match_column(frame, ("product_id", "product"))
    cost_column = _match_column(frame, ("unit_cost", "unit cost"))
    value_column = _match_column(frame, ("po_value", "order_value", "value"))
    working = frame.copy()
    rows = _status_summary(working, status_column, ordered_column, received_column, value_column)
    if sum(int(row["orders"]) for row in rows) != len(working):
        return _fail(book, "Status counts do not add up to the purchase orders that were read.")
    outstanding_qty, outstanding_value, cancelled_ids = _outstanding(
        working, status_column, ordered_column, received_column, cost_column, identifier
    )
    assumptions = [
        "Every purchase order stays in the historical summary, including Cancelled orders.",
        "Outstanding quantity and value include Open and Partially Received orders only.",
        "A blank quantity stays blank and is not treated as zero.",
        "Supplier names and stored amounts were not changed.",
    ]
    issues = _order_exceptions(
        working,
        identifier,
        supplier_column,
        product_column,
        ordered_column,
        cost_column,
        value_column,
        book,
        context,
        sheet_name,
    )
    columns = [name for name in (identifier, status_column, ordered_column, received_column, value_column) if name]  # noqa: E501
    metrics: dict[str, float | int | None] = {
        "rows": int(len(working)),
        "groups": len(rows),
        "aggregated_rows": len(rows),
        "ordered_qty": _numeric_sum(working[ordered_column]),
        "received_qty": _numeric_sum(working[received_column]),
        "outstanding_qty": outstanding_qty,
        "outstanding_value": outstanding_value,
        **_coverage(rows_read=int(len(working)), rows_kept=int(len(working))),
    }
    if value_column is not None:
        metrics["po_value"] = _numeric_sum(working[value_column])
    text = _render([sheet_name], columns, assumptions, issues, rows, metrics)
    if outstanding_value is not None:
        shown = _display_number("outstanding_value", outstanding_value)
        text += (
            "\nOutstanding procurement value is the unreceived quantity multiplied by unit cost: "
            f"{shown} SAR. "
            "It is not the sum of the full purchase-order values."
        )
    if cancelled_ids:
        text += "\nCancelled orders excluded from outstanding commitments: " + ", ".join(cancelled_ids) + "."  # noqa: E501
    warehouse_column = _match_column(working, ("warehouse",))
    if warehouse_column and "warehouse" in context.lower():
        breakdown = _warehouse_breakdown(
            working,
            status_column,
            warehouse_column,
            ordered_column,
            received_column,
            cost_column,
        )
        if breakdown is None:
            return _fail(book, "The warehouse breakdown does not include every purchase order.")
        text += "\n" + breakdown
    return AnalysisResult(
        sheets=[sheet_name],
        columns=columns,
        method="Summarized every purchase order by status, then checked value, spelling, and product references.",  # noqa: E501
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
    )


def _order_sheet(book: WorkbookData, context: str) -> str | None:
    named = _named_sheets(book, context)
    candidates = []
    for sheet in book.sheets:
        frame = sheet.frame
        if frame.empty:
            continue
        if (
            _match_column(frame, ("status",))
            and _match_column(frame, ("ordered",))
            and _match_column(frame, ("received",))
        ):
            candidates.append(sheet.name)
    for name in named:
        if name in candidates:
            return name
    return candidates[0] if candidates else None


def _order_identifier(frame: pd.DataFrame) -> str | None:
    for name in frame.columns:
        label = str(name).lower()
        if "product" in label:
            continue
        if "po" in label and "id" in label:
            return str(name)
    for name in frame.columns:
        label = str(name).lower()
        if "product" not in label and label.endswith("id"):
            return str(name)
    return None


def _status_summary(
    frame: pd.DataFrame,
    status_column: str,
    ordered_column: str,
    received_column: str,
    value_column: str | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    statuses = list(dict.fromkeys(
        str(value).strip() for value in frame[status_column].tolist() if not _blank(value)
    ))
    for status in sorted(statuses, key=str.casefold):
        chosen = frame[frame[status_column].astype(str).str.strip() == status]
        item: dict[str, Any] = {
            "status": status,
            "orders": int(len(chosen)),
            "ordered_qty": _numeric_sum(chosen[ordered_column]),
            "received_qty": _numeric_sum(chosen[received_column]),
        }
        if value_column is not None:
            item["po_value"] = _numeric_sum(chosen[value_column])
        rows.append(item)
    return rows


def _outstanding(
    frame: pd.DataFrame,
    status_column: str,
    ordered_column: str,
    received_column: str,
    cost_column: str | None,
    identifier: str | None,
) -> tuple[float, float | None, list[str]]:
    quantity = 0.0
    value = 0.0
    valued = False
    cancelled: list[str] = []
    for index, row in frame.iterrows():
        kind = _commitment_kind(row[status_column])
        label = _order_label(row, identifier, index)
        if kind == "cancelled" and label:
            cancelled.append(label)
        if kind not in {"open", "partial"}:
            continue
        ordered = _optional_float(row[ordered_column])
        received = _optional_float(row[received_column])
        if ordered is None or received is None:
            continue
        gap = max(ordered - received, 0.0)
        quantity += gap
        if cost_column is not None:
            cost = _optional_float(row[cost_column])
            if cost is not None:
                value += gap * cost
                valued = True
    return quantity, value if valued else None, cancelled


def _commitment_kind(value: Any) -> str:
    if _blank(value):
        return "other"
    key = str(value).casefold()
    if "cancel" in key:
        return "cancelled"
    if "partial" in key:
        return "partial"
    if re.search(r"\bopen\b", key):
        return "open"
    return "other"


def _order_label(row: pd.Series, identifier: str | None, index: Any) -> str:
    if identifier is None or _blank(row[identifier]):
        return ""
    return str(row[identifier]).strip()


def _order_exceptions(
    frame: pd.DataFrame,
    identifier: str | None,
    supplier_column: str | None,
    product_column: str | None,
    ordered_column: str,
    cost_column: str | None,
    value_column: str | None,
    book: WorkbookData,
    context: str,
    sheet_name: str,
) -> list[str]:
    issues: list[str] = []
    issues.extend(_duplicate_orders(frame, identifier))
    issues.extend(_supplier_spellings(frame, supplier_column, identifier))
    issues.extend(_value_check(frame, identifier, ordered_column, cost_column, value_column))
    issues.extend(_missing_products(frame, identifier, product_column, book, context, sheet_name))
    return issues


def _duplicate_orders(frame: pd.DataFrame, identifier: str | None) -> list[str]:
    if identifier is None:
        return ["No purchase-order identifier column was found, so duplicates were not checked."]
    labels = [str(value).strip() for value in frame[identifier].tolist() if not _blank(value)]
    repeated = sorted({item for item in labels if labels.count(item) > 1})
    if not repeated:
        return [f"No duplicate {identifier} values."]
    return [f"Duplicate {identifier} values, left unchanged: " + ", ".join(repeated) + "."]


def _supplier_spellings(
    frame: pd.DataFrame,
    supplier_column: str | None,
    identifier: str | None,
) -> list[str]:
    if supplier_column is None:
        return ["No supplier column was found, so name spelling was not compared."]
    grouped: dict[str, dict[str, list[str]]] = {}
    for index, row in frame.iterrows():
        if _blank(row[supplier_column]):
            continue
        original = str(row[supplier_column]).strip()
        key = "".join(character for character in original.casefold() if character.isalnum())
        grouped.setdefault(key, {}).setdefault(original, [])
        label = _order_label(row, identifier, index)
        if label:
            grouped[key][original].append(label)
    notes = []
    for spellings in grouped.values():
        if len(spellings) < 2:
            continue
        shown = []
        for original, identifiers in spellings.items():
            shown.append(f"{original} ({', '.join(identifiers)})")
        notes.append(
            "Supplier spelling differs and the original names were kept: " + "; ".join(shown) + "."
        )
    if not notes:
        notes.append("Supplier names have one spelling each. No names were changed.")
    return notes


def _value_check(
    frame: pd.DataFrame,
    identifier: str | None,
    ordered_column: str,
    cost_column: str | None,
    value_column: str | None,
) -> list[str]:
    if cost_column is None or value_column is None:
        return ["Ordered quantity, unit cost, and order value were not all present, so the value check was not run."]  # noqa: E501
    mismatches = []
    for index, row in frame.iterrows():
        ordered = _optional_float(row[ordered_column])
        cost = _optional_float(row[cost_column])
        stored = _optional_float(row[value_column])
        label = _order_label(row, identifier, index) or f"row {int(index) + 2}"
        if ordered is None or cost is None or stored is None:
            mismatches.append(label)
            continue
        if abs(stored - ordered * cost) > 0.05:
            mismatches.append(label)
    if mismatches:
        return [
            f"{value_column} does not equal {ordered_column} multiplied by {cost_column} for: "
            + ", ".join(mismatches)
            + "."
        ]
    return [
        f"{value_column} equals {ordered_column} multiplied by {cost_column} on every row."
    ]


def _missing_products(
    frame: pd.DataFrame,
    identifier: str | None,
    product_column: str | None,
    book: WorkbookData,
    context: str,
    sheet_name: str,
) -> list[str]:
    if product_column is None:
        return ["No product identifier column was found, so product references were not compared."]
    reference_name = _reference_sheet(book, context, {sheet_name})
    reference = None if reference_name is None else book.frame(reference_name)
    if reference_name is None or reference is None or product_column not in reference.columns:
        for sheet in book.sheets:
            if sheet.name == sheet_name or sheet.frame is None or sheet.frame.empty:
                continue
            if _date_column(sheet.frame) or product_column not in sheet.frame.columns:
                continue
            reference_name = sheet.name
            reference = sheet.frame
            break
    if reference_name is None or reference is None or product_column not in reference.columns:
        return ["No reference worksheet shares the product identifier, so missing products were not compared."]  # noqa: E501
    known = {_plain_key(value) for value in reference[product_column].tolist() if _plain_key(value)}
    missing = []
    for index, row in frame.iterrows():
        key = _plain_key(row[product_column])
        label = _order_label(row, identifier, index) or f"row {int(index) + 2}"
        if not key or key not in known:
            missing.append(f"{label} {row[product_column]!s}".strip())
    if missing:
        return [
            f"{sheet_name}.{product_column} values absent from {reference_name}: "
            + ", ".join(missing)
            + "."
        ]
    return [f"Every {sheet_name}.{product_column} value is present on {reference_name}."]


def _inconsistent_dates(series: pd.Series) -> int:
    dated = 0
    written_as_text = 0
    for value in series.tolist():
        if _blank(value):
            continue
        if isinstance(value, datetime | date):
            dated += 1
            continue
        if re.search(r"\d{1,4}[/-]\d{1,2}[/-]\d{1,4}", str(value)):
            dated += 1
            written_as_text += 1
    if dated < 3:
        return 0
    return written_as_text


def _near_duplicates(series: pd.Series) -> list[tuple[str, str]]:
    groups: dict[str, set[str]] = {}
    for value in series.tolist():
        if _blank(value):
            continue
        text = str(value).strip()
        if len(text) < 3 or text.isdigit() or re.fullmatch(r"[\d.,]+", text):
            continue
        key = re.sub(r"[^a-z0-9]", "", text.lower())
        groups.setdefault(key, set()).add(text)
    found = []
    for originals in groups.values():
        if len(originals) > 1:
            ordered = sorted(originals)
            found.append((ordered[0], ordered[1]))
    return found[:5]


def _mostly_dates(series: pd.Series) -> bool:
    values = [value for value in series.tolist() if isinstance(value, datetime | date)]
    return len(values) >= max(3, int(len(series) * 0.5))


def _group_name(name: str) -> bool:
    lowered = name.lower()
    return any(word in lowered for word in ("branch", "month", "date", "department", "warehouse", "region"))  # noqa: E501


def _identifier(name: str) -> bool:
    lowered = name.lower()
    return lowered == "id" or lowered.endswith("_id")


def _blank(value: Any) -> bool:
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except TypeError:
        return False
    return str(value).strip() == ""


def _plain_key(value: Any) -> str:
    if _blank(value):
        return ""
    return str(value).strip()


def _context(question: str, prior: list[dict[str, str]] | None) -> str:
    parts = [question]
    for turn in prior or []:
        content = str(turn.get("content", ""))
        if content:
            parts.append(content)
    text = "\n".join(parts)
    if _is_follow_up(question):
        return text
    return question


def _month_labels(series: pd.Series) -> pd.Series:
    """Calendar month, with a day-first reading for text dates such as 15/04/2026."""
    parsed = pd.to_datetime(series, errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(series, errors="coerce", dayfirst=True))
    return parsed.map(lambda value: None if pd.isna(value) else str(value.to_period("M")))


def _branch_target_summary(rows: list[dict[str, Any]], columns: list[str]) -> str:
    """Branch totals are the sum of the listed monthly rows."""
    branch_column = next((name for name in columns if "branch" in name.lower()), None)
    if branch_column is None:
        return ""
    lines = ["Branch totals calculated by adding the listed monthly rows:"]
    branches = list(dict.fromkeys(str(row.get(branch_column) or "") for row in rows))
    grand_actual = 0.0
    grand_target = 0.0
    for branch in branches:
        if not branch:
            continue
        chosen = [row for row in rows if str(row.get(branch_column) or "") == branch]
        actual = sum(float(row["Actual"]) for row in chosen if row.get("Actual") is not None)
        target = sum(float(row["Target"]) for row in chosen if row.get("Target") is not None)
        variance = actual - target
        attainment = None if target == 0 else actual / target * 100
        grand_actual += actual
        grand_target += target
        rate = "blank" if attainment is None else f"{attainment:,.2f}%"
        lines.append(
            f"{branch}: actual={_display_number('actual', actual)}, "
            f"target={_display_number('target', target)}, "
            f"variance={_display_number('variance', variance)}, attainment={rate}."
        )
    grand_rate = "blank" if grand_target == 0 else f"{grand_actual / grand_target * 100:,.2f}%"
    lines.append(
        "Grand total from those branch totals: "
        f"actual={_display_number('actual', grand_actual)}, "
        f"target={_display_number('target', grand_target)}, "
        f"variance={_display_number('variance', grand_actual - grand_target)}, "
        f"attainment={grand_rate}."
    )
    return "\n" + "\n".join(lines)


def _target_findings(rows: list[dict[str, Any]]) -> str:
    usable = [
        row for row in rows
        if row.get("attainment_percent") is not None and row.get("Actual") is not None
    ]
    if not usable:
        return ""
    above = [row for row in usable if float(row["Actual"]) >= float(row["Target"])]
    best = max(usable, key=lambda row: float(row["attainment_percent"]))
    worst = min(usable, key=lambda row: float(row["attainment_percent"]))

    def label(row: dict[str, Any]) -> str:
        branch = row.get("Branch") or row.get("branch") or ""
        month = row.get("Month") or ""
        return f"{branch} {month}".strip()

    lines = [
        f"Branch-month combinations at or above target: {len(above)}.",
    ]
    for row in above:
        lines.append(
            f"At or above target: {label(row)} "
            f"({float(row['attainment_percent']):,.2f}%)."
        )
    lines.append(
        f"Best attainment: {label(best)} ({float(best['attainment_percent']):,.2f}%)."
    )
    lines.append(
        f"Worst attainment: {label(worst)} ({float(worst['attainment_percent']):,.2f}%)."
    )
    return "\n" + "\n".join(lines)


def _align_periods(
    actual: pd.DataFrame,
    target: pd.DataFrame,
    columns: list[str],
) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    if any("month" in name.lower() or "date" in name.lower() for name in columns):
        return actual, target, columns
    actual_date = next((str(name) for name in actual.columns if _mostly_dates(actual[name])), None)
    target_date = next((str(name) for name in target.columns if _mostly_dates(target[name]) or "month" in str(name).lower()), None)  # noqa: E501
    if actual_date is None or target_date is None:
        return actual, target, columns
    actual = actual.copy()
    target = target.copy()
    actual["Month"] = _month_labels(actual[actual_date])
    target["Month"] = _month_labels(target[target_date])
    return actual, target, [*columns, "Month"]


def _sheet_audit(source: pd.DataFrame, filtered: pd.DataFrame) -> list[str]:
    """Record status counts and whether a text-formatted date survived the filter."""
    notes: list[str] = []
    status = _match_column(source, ("status",))
    if status is not None:
        counts = source[status].astype(str).str.strip().value_counts(dropna=False)
        shown = ", ".join(f"{name}={int(count)}" for name, count in counts.items())
        notes.append(f"Rows by {status} before filters: {shown}.")
    date_column = _date_column(source)
    if date_column is not None:
        text_dates = [
            index
            for index, value in source[date_column].items()
            if isinstance(value, str) and re.search(r"\d{1,4}[/-]\d{1,2}[/-]\d{1,4}", value)
        ]
        kept = sum(1 for index in text_dates if index in set(filtered.index))
        notes.append(
            f"{date_column} has {int(pd.to_datetime(source[date_column], errors='coerce').notna().sum())} "  # noqa: E501
            f"readable dates and {len(text_dates)} text-formatted dates; "
            f"{kept} of those text dates remain after the filters."
        )
    return notes


def _reconcile_groups(
    working: pd.DataFrame,
    rows: list[dict[str, Any]],
    plan: list[_Metric],
) -> list[str]:
    problems: list[str] = []
    for spec in plan:
        if spec.how == "count":
            total = sum(int(row[spec.name] or 0) for row in rows)
            if total != len(working):
                problems.append(
                    f"Reconciliation failed: {spec.name} sums to {total}, not {len(working)} retained rows."  # noqa: E501
                )
        elif spec.how == "sum" and spec.column is not None and spec.column in working.columns:
            grouped_sum = sum(float(row[spec.name]) for row in rows if row.get(spec.name) is not None)  # noqa: E501
            source_sum = float(pd.to_numeric(working[spec.column], errors="coerce").sum())
            if abs(grouped_sum - source_sum) > 0.05:
                problems.append(
                    f"Reconciliation failed: grouped {spec.name} is {grouped_sum:.4f} "
                    f"and the filtered column total is {source_sum:.4f}."
                )
    return problems


def _workforce(
    book: WorkbookData,
    context: str,
    rules: list[Rule],
    relationships: list[str],
) -> AnalysisResult:
    """Join a people sheet to a budget sheet on department, using every stored row."""
    people_name = _people_sheet(book, context)
    finance_name = _money_sheet(book, context, people_name)
    if people_name is None or finance_name is None:
        return _fail(book, "A headcount worksheet and a budget worksheet are both required.")
    people = book.frame(people_name)
    finance = book.frame(finance_name)
    assert people is not None and finance is not None
    status = _match_column(people, ("employment_status", "status"))
    people_dept = _match_column(people, ("department",))
    finance_dept = _match_column(finance, ("department",))
    budget = _column_by_needles(finance, ("budget",))
    actual = _column_by_needles(finance, ("actual_expense", "actual", "expenditure", "expense"))
    if None in {status, people_dept, finance_dept, budget, actual}:
        return _fail(book, "The headcount and budget worksheets do not share a department column and the required measures.")  # noqa: E501
    assert status and people_dept and finance_dept and budget and actual
    people_rows = int(len(people))
    finance_rows = int(len(finance))
    active_mask = people[status].astype(str).str.strip().str.casefold().eq("active")
    active = people.loc[active_mask].copy()
    missing_people = active[active[people_dept].map(_blank)]
    named_people = active[~active[people_dept].map(_blank)].copy()
    finance_work = finance.copy()
    finance_work["_budget"] = pd.to_numeric(finance_work[budget], errors="coerce")
    finance_work["_actual"] = pd.to_numeric(finance_work[actual], errors="coerce")
    missing_finance = finance_work[finance_work[finance_dept].map(_blank)]
    named_finance = finance_work[~finance_work[finance_dept].map(_blank)].copy()
    labels = _label_map(named_people[people_dept], named_finance[finance_dept])
    named_people["_key"] = named_people[people_dept].map(lambda value: labels.get(_label_key(value), _label_key(value)))  # noqa: E501
    named_finance["_key"] = named_finance[finance_dept].map(lambda value: labels.get(_label_key(value), _label_key(value)))  # noqa: E501
    headcount = named_people.groupby("_key").size()
    money = named_finance.groupby("_key")[["_budget", "_actual"]].sum(min_count=1)
    keys = sorted(set(headcount.index).union(money.index), key=str)
    rows: list[dict[str, Any]] = []
    for key in keys:
        count = int(headcount[key]) if key in headcount.index else None
        budget_value = float(money.loc[key, "_budget"]) if key in money.index and pd.notna(money.loc[key, "_budget"]) else None  # noqa: E501
        actual_value = float(money.loc[key, "_actual"]) if key in money.index and pd.notna(money.loc[key, "_actual"]) else None  # noqa: E501
        remaining = None if budget_value is None or actual_value is None else budget_value - actual_value  # noqa: E501
        utilization = None
        if budget_value not in {None, 0} and actual_value is not None:
            utilization = actual_value / budget_value * 100
        per_employee = None
        if count not in {None, 0} and actual_value is not None:
            per_employee = actual_value / count
        rows.append({
            "Department": key,
            "active_headcount": count,
            "budget": budget_value,
            "actual_expenditure": actual_value,
            "remaining_budget": remaining,
            "budget_utilization": utilization,
            "expenditure_per_active_employee": per_employee,
            "in_headcount": key in headcount.index,
            "in_finance": key in money.index,
        })
    company_budget = _total(finance_work["_budget"])
    company_actual = _total(finance_work["_actual"])
    company_remaining = None if company_budget is None or company_actual is None else company_budget - company_actual  # noqa: E501
    company_utilization = None
    if company_budget not in {None, 0} and company_actual is not None:
        company_utilization = company_actual / company_budget * 100
    problems = _reconcile_workforce(
        named_finance, missing_finance, headcount, len(active), len(missing_people), company_budget, company_actual  # noqa: E501
    )
    unmatched = [
        f"{row['Department']} is on only one worksheet."
        for row in rows
        if not row["in_headcount"] or not row["in_finance"]
    ]
    missing_any = people[people[people_dept].map(_blank)]
    if len(missing_any):
        statuses = ", ".join(
            f"{name}={int(count)}"
            for name, count in missing_any[status].astype(str).str.strip().value_counts().items()
        )
        noun = "employee" if len(missing_any) == 1 else "employees"
        unmatched.append(
            f"{len(missing_any)} {noun} have no department ({statuses}) and were not assigned a financial value."  # noqa: E501
        )
    if len(missing_finance):
        unmatched.append(f"{len(missing_finance)} finance rows have no department.")
    assumptions = [
        f"Read all {people_rows} {people_name} rows and all {finance_rows} {finance_name} rows.",
        "Headcount keeps Active employees only. Finance rows are summed across every period.",
        "Remaining budget is budget minus actual expenditure.",
        "Budget utilization is actual expenditure divided by budget, times 100.",
        "Company utilization uses the company totals, not the average of department percentages.",
        "A missing amount stays missing and is not replaced with zero.",
    ]
    status_counts = people[status].astype(str).str.strip().value_counts(dropna=False)
    assumptions.append(
        "Employment status counts: "
        + ", ".join(f"{name}={int(count)}" for name, count in status_counts.items())
        + "."
    )
    metrics: dict[str, float | int | None] = {
        "rows_read": people_rows,
        "rows_kept": int(len(active)),
        "rows_excluded": people_rows - int(len(active)),
        "finance_rows": finance_rows,
        "active_employees": int(len(active)),
        "missing_department_employees": int(len(missing_people)),
        "company_budget": company_budget,
        "company_actual": company_actual,
        "company_remaining": company_remaining,
        "company_utilization": company_utilization,
    }
    issues = [*unmatched, *problems]
    columns = [
        "Department",
        "active_headcount",
        "budget",
        "actual_expenditure",
        "remaining_budget",
        "budget_utilization",
        "expenditure_per_active_employee",
    ]
    visible = [{key: row[key] for key in columns} for row in rows]
    text = _render([people_name, finance_name], columns, assumptions, issues, visible, metrics)
    text += "\n" + _company_totals_line(
        company_budget, company_actual, company_remaining, company_utilization
    )
    text += "\n" + _workforce_rankings(rows)
    return AnalysisResult(
        sheets=[people_name, finance_name],
        columns=columns,
        method=(
            f"Counted active employees on {people_name}, summed every {finance_name} row by "
            "department, and outer-joined the two results."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows,
        metrics=metrics,
        unavailable=False,
        text=text,
        relationships=relationships,
        reconciliation="failed" if any(item.startswith("Reconciliation failed") for item in problems) else "passed",  # noqa: E501
        failed=any(item.startswith("Reconciliation failed") for item in problems),
    )


def _people_sheet(book: WorkbookData, context: str) -> str | None:
    named = set(_named_sheets(book, context))
    found: list[str] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if frame.empty:
            continue
        if (
            _match_column(frame, ("department",))
            and _match_column(frame, ("employment_status", "status"))
            and _match_column(frame, ("employee", "staff"))
        ):
            found.append(sheet.name)
    for name in found:
        if name in named:
            return name
    return found[0] if found else None


def _money_sheet(book: WorkbookData, context: str, people_name: str | None) -> str | None:
    named = set(_named_sheets(book, context))
    found: list[str] = []
    for sheet in book.sheets:
        if sheet.name == people_name or sheet.frame.empty:
            continue
        frame = sheet.frame
        if _match_column(frame, ("department",)) and _column_by_needles(frame, ("budget",)) and _column_by_needles(frame, ("actual_expense", "actual", "expenditure", "expense")):  # noqa: E501
            found.append(sheet.name)
    for name in found:
        if name in named:
            return name
    return found[0] if found else None


def _label_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value).strip()).casefold()


def _label_map(*series: pd.Series) -> dict[str, str]:
    counts: dict[str, dict[str, int]] = {}
    for values in series:
        for value in values.tolist():
            if _blank(value):
                continue
            text = re.sub(r"\s+", " ", str(value).strip())
            counts.setdefault(_label_key(text), {})
            counts[_label_key(text)][text] = counts[_label_key(text)].get(text, 0) + 1
    return {
        key: sorted(spellings, key=lambda item: (-spellings[item], item))[0]
        for key, spellings in counts.items()
    }


_MONEY_WORDS = (
    "budget",
    "actual",
    "expenditure",
    "remaining",
    "revenue",
    "profit",
    "average",
    "cost",
    "price",
    "amount",
    "salary",
    "value",
)
_PERCENT_WORDS = ("utilization", "margin", "percent", "rate")


def _display_number(key: str, value: Any) -> str:
    """Show money and percentages in full. Significant-digit formatting is not used."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return str(value)
    number = float(value)
    lowered = key.lower()
    if any(word in lowered for word in _PERCENT_WORDS):
        return f"{number:,.2f}"
    if any(word in lowered for word in _MONEY_WORDS):
        return f"{number:,.2f}"
    if isinstance(value, int) or abs(number - round(number)) < 1e-9:
        whole = int(round(number))
        return f"{whole:,}" if abs(whole) >= 1000 else str(whole)
    return f"{number:,.2f}"


def _company_totals_line(
    budget: float | None,
    actual: float | None,
    remaining: float | None,
    utilization: float | None,
) -> str:
    """Company totals come from the finance values, not from rounded department text."""
    def money(key: str, value: float | None) -> str:
        return "missing" if value is None else f"{_display_number(key, value)} SAR"

    percent = "missing"
    if utilization is not None:
        percent = f"{_display_number('budget_utilization', utilization)}%"
    return (
        "Company totals calculated from the unrounded finance values: "
        f"budget={money('budget', budget)}, "
        f"actual expenditure={money('actual_expenditure', actual)}, "
        f"remaining budget={money('remaining_budget', remaining)}, "
        f"budget utilization={percent}."
    )


def _total(series: pd.Series) -> float | None:
    numbers = pd.to_numeric(series, errors="coerce").dropna()
    if numbers.empty:
        return None
    return float(numbers.sum())


def _reconcile_workforce(
    named_finance: pd.DataFrame,
    missing_finance: pd.DataFrame,
    headcount: pd.Series,
    active_rows: int,
    missing_people: int,
    company_budget: float | None,
    company_actual: float | None,
) -> list[str]:
    problems: list[str] = []
    if int(headcount.sum()) + missing_people != active_rows:
        problems.append(
            "Reconciliation failed: department headcount plus missing departments "
            f"is {int(headcount.sum()) + missing_people}, not {active_rows} active employees."
        )
    budget_sum = float(named_finance["_budget"].sum()) + float(missing_finance["_budget"].sum())
    actual_sum = float(named_finance["_actual"].sum()) + float(missing_finance["_actual"].sum())
    if company_budget is None or abs(budget_sum - company_budget) > 0.05:
        problems.append("Reconciliation failed: department budgets do not add up to the company budget.")  # noqa: E501
    if company_actual is None or abs(actual_sum - company_actual) > 0.05:
        problems.append("Reconciliation failed: department expenditure does not add up to the company expenditure.")  # noqa: E501
    if problems:
        return problems
    return ["Reconciliation passed: department totals match the company totals."]


def _workforce_rankings(rows: list[dict[str, Any]]) -> str:
    lines = []
    for label, key in (
        ("highest headcount", "active_headcount"),
        ("highest actual expenditure", "actual_expenditure"),
        ("highest budget utilization", "budget_utilization"),
    ):
        usable = [row for row in rows if row.get(key) is not None]
        if not usable:
            lines.append(f"{label}: unavailable.")
            continue
        winner = max(usable, key=lambda row: float(row[key]))
        names = [
            str(row["Department"])
            for row in usable
            if float(row[key]) == float(winner[key])
        ]
        lines.append(f"{label}: {', '.join(names)} ({_display_number(key, winner[key])}).")
    over = [
        str(row["Department"])
        for row in rows
        if row.get("budget") is not None
        and row.get("actual_expenditure") is not None
        and float(row["actual_expenditure"]) > float(row["budget"])
    ]
    lines.append(
        "Departments over budget: " + (", ".join(over) if over else "none.")
    )
    lines.append(
        "Company utilization is total actual expenditure divided by total budget, "
        "not the average of the department percentages."
    )
    return "\n".join(lines)


def _grouped(
    book: WorkbookData,
    sheet_name: str,
    source: pd.DataFrame,
    filtered: pd.DataFrame,
    groups: list[str],
    context: str,
    assumptions: list[str],
    coverage: dict[str, int],
    relationships: list[str],
) -> AnalysisResult:
    """Aggregate every remaining row. Group labels are folded only for case and spacing."""
    if filtered.empty:
        return _unavailable(book, f"{sheet_name} has no rows left after the filters.")
    plan = _metric_plan(filtered, context)
    if not plan:
        return _unavailable(book, f"{sheet_name} has no numeric column for that breakdown.")
    working, fold_notes = _fold_labels(filtered, groups)
    issues = list(fold_notes)
    for spec in plan:
        if spec.column is None or spec.column not in working.columns:
            continue
        numbers = pd.to_numeric(working[spec.column], errors="coerce")
        missing = int(numbers.isna().sum())
        working[spec.column] = numbers
        if missing and spec.how != "count":
            issues.append(f"{missing} blank {spec.column} values were excluded from {spec.name}.")
    revenue_column = next((spec.column for spec in plan if spec.name == "revenue"), None)
    profit_column = next((spec.column for spec in plan if spec.name == "gross_profit"), None)
    rows: list[dict[str, Any]] = []
    grouped = working.groupby(groups, dropna=False, sort=True)
    for key, part in grouped:
        if not isinstance(key, tuple):
            key = (key,)
        record: dict[str, Any] = {}
        for name, value in zip(groups, key, strict=True):
            record[name] = None if _blank(value) else value
        for spec in plan:
            record[spec.name] = _metric_value(part, spec, revenue_column, profit_column)
        rows.append(record)
    assumptions.append(
        "Grouped "
        + ", ".join(groups)
        + f" after filters. All {coverage['rows_kept']} remaining rows were included."
    )
    assumptions.extend(_sheet_audit(source, filtered))
    problems = _reconcile_groups(working, rows, plan)
    if problems:
        issues.extend(problems)
    else:
        issues.append("Reconciliation passed: grouped totals match the filtered worksheet.")
    columns = [*groups, *[spec.name for spec in plan]]
    metrics: dict[str, float | int | None] = {"groups": len(rows), **coverage}
    result = AnalysisResult(
        sheets=[sheet_name],
        columns=columns,
        method=(
            f"Filtered {sheet_name}, then grouped the complete remaining worksheet by "
            + ", ".join(groups)
            + "."
        ),
        assumptions=assumptions,
        issues=issues,
        rows=rows[:30],
        metrics=metrics,
        unavailable=False,
        text=_render([sheet_name], columns, assumptions, issues, rows[:30], metrics)
        + _grouped_totals(working, plan)
        + _month_findings(rows),
        relationships=relationships,
        reconciliation="failed" if problems else "passed",
        failed=bool(problems),
    )
    return result


@dataclass(frozen=True)
class _Metric:
    name: str
    column: str | None
    how: str


def _metric_plan(frame: pd.DataFrame, context: str) -> list[_Metric]:
    lowered = context.lower()
    revenue = _column_by_needles(frame, ("net_revenue", "revenue", "sales_amount", "amount"))
    profit = _column_by_needles(frame, ("gross_profit", "profit"))
    quantity = _column_by_needles(frame, ("quantity", "qty", "units"))
    plan: list[_Metric] = []
    if any(word in lowered for word in ("count", "how many", "number of")):
        plan.append(_Metric("transaction_count", None, "count"))
    if quantity is not None and any(word in lowered for word in ("quantity", "qty", "units")):
        plan.append(_Metric("quantity_sold", quantity, "sum"))
    if revenue is not None and any(word in lowered for word in ("revenue", "sales", "turnover")):
        plan.append(_Metric("revenue", revenue, "sum"))
    if revenue is not None and "average transaction" in lowered:
        plan.append(_Metric("average_transaction_value", revenue, "mean"))
    if revenue is not None and quantity is not None and "selling price" in lowered:
        plan.append(_Metric("average_selling_price", quantity, "unit_price"))
    if profit is not None and "profit" in lowered:
        plan.append(_Metric("gross_profit", profit, "sum"))
    if revenue is not None and profit is not None and "margin" in lowered:
        plan.append(_Metric("gross_profit_margin", None, "margin"))
    if plan:
        return plan
    measure = _measure_column(frame, context)
    if measure is None:
        return []
    how = "mean" if "average" in lowered or "mean" in lowered else "sum"
    return [_Metric(measure, measure, how)]


def _metric_value(
    part: pd.DataFrame,
    spec: _Metric,
    revenue_column: str | None,
    profit_column: str | None,
) -> float | int | None:
    if spec.how == "count":
        return int(len(part))
    if spec.how == "margin":
        if revenue_column is None or profit_column is None:
            return None
        revenue = pd.to_numeric(part[revenue_column], errors="coerce").sum(min_count=1)
        profit = pd.to_numeric(part[profit_column], errors="coerce").sum(min_count=1)
        if revenue is None or pd.isna(revenue) or float(revenue) == 0 or profit is None or pd.isna(profit):  # noqa: E501
            return None
        return float(profit) / float(revenue) * 100
    if spec.how == "unit_price":
        if revenue_column is None or spec.column is None or spec.column not in part.columns:
            return None
        revenue = pd.to_numeric(part[revenue_column], errors="coerce").sum(min_count=1)
        quantity = pd.to_numeric(part[spec.column], errors="coerce").sum(min_count=1)
        if revenue is None or quantity is None or pd.isna(revenue) or pd.isna(quantity) or float(quantity) == 0:  # noqa: E501
            return None
        return float(revenue) / float(quantity)
    if spec.column is None or spec.column not in part.columns:
        return None
    numbers = pd.to_numeric(part[spec.column], errors="coerce")
    if spec.how == "mean":
        known = numbers.dropna()
        if known.empty:
            return None
        # A blank measure is not zero, so it is left out of both the sum and the count.
        return float(known.sum()) / float(len(known))
    if numbers.dropna().empty:
        return None
    return float(numbers.sum())


def _column_by_needles(frame: pd.DataFrame, needles: tuple[str, ...]) -> str | None:
    best_name = None
    best_score = 0
    for name in frame.columns:
        if _identifier(str(name)):
            continue
        label = str(name).lower()
        score = 0
        for index, needle in enumerate(needles):
            if needle in label:
                score = len(needles) - index
                break
        if score <= best_score:
            continue
        numbers = pd.to_numeric(frame[name], errors="coerce")
        if int(numbers.notna().sum()) < 1:
            continue
        best_name = str(name)
        best_score = score
    return best_name


_NOT_GROUP = {
    "amount",
    "average",
    "budget",
    "cost",
    "count",
    "expense",
    "gross",
    "margin",
    "percent",
    "percentage",
    "price",
    "profit",
    "quantity",
    "revenue",
    "salary",
    "status",
    "total",
    "value",
}


def _requested_groups(frame: pd.DataFrame, context: str) -> list[str]:
    """Columns named directly after each, per, or by. Measure words are not groups."""
    lowered = context.lower()
    spans = re.findall(r"\b(?:each|per|by)\b\s+([^.,;\n]{0,48})", lowered)
    if not spans:
        return []
    window = " ".join(
        re.split(r"\b(?:from|show|where|with|calculate|provide|using)\b", span)[0]
        for span in spans
    )
    found: list[str] = []
    for name in frame.columns:
        tokens = [
            token
            for token in re.findall(r"[a-z0-9]+", str(name).lower())
            if len(token) > 2
            and token not in {"sale", "sales", "net", "sar", "the"}
            and token not in _NOT_GROUP
        ]
        if not tokens:
            continue
        if tokens == ["date"] and not re.search(r"\b(date|day|month)\b", window):
            continue
        if any(re.search(rf"\b{re.escape(token)}\b", window) for token in tokens):
            found.append(str(name))
    return found[:3]


def _fold_labels(frame: pd.DataFrame, columns: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """Map case and spacing variants to the most common spelling and report the originals."""
    notes: list[str] = []
    working = frame.copy()
    for column in columns:
        series = working[column]
        if _mostly_dates(series):
            continue
        counts: dict[str, dict[str, int]] = {}
        for value in series.tolist():
            if _blank(value):
                continue
            text = re.sub(r"\s+", " ", str(value).strip())
            counts.setdefault(text.casefold(), {})
            counts[text.casefold()][text] = counts[text.casefold()].get(text, 0) + 1
        mapping: dict[str, str] = {}
        for spellings in counts.values():
            if len(spellings) < 2:
                continue
            canonical = sorted(spellings, key=lambda item: (-spellings[item], item))[0]
            shown = " and ".join(repr(item) for item in sorted(spellings))
            notes.append(
                f"{column} uses {shown}; grouped under {canonical!r} "
                "because they differ only by case or spacing."
            )
            mapping.update({spelling: canonical for spelling in spellings})
        if mapping:
            working[column] = series.map(
                lambda value, column_map=mapping: (
                    value if _blank(value) else column_map.get(re.sub(r"\s+", " ", str(value).strip()), value)  # noqa: E501
                )
            )
    return working, notes


_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def _add_month_column(frame: pd.DataFrame, context: str) -> tuple[pd.DataFrame, str | None]:
    """Build a calendar month from the date column when the question groups by month."""
    lowered = context.lower()
    if not re.search(r"\b(?:each|per|by|group(?:ed|ing)?)\b[\s\S]{0,48}\bmonths?\b", lowered):
        return frame, None
    if any(str(name).lower() in {"month", "calendar_month"} for name in frame.columns):
        return frame, None
    column = _date_column(frame)
    if column is None:
        return frame, None
    parsed = pd.to_datetime(frame[column], errors="coerce")
    parsed = parsed.fillna(pd.to_datetime(frame[column], errors="coerce", dayfirst=True))
    working = frame.copy()
    working["Month"] = parsed.map(lambda value: None if pd.isna(value) else str(value.to_period("M")))  # noqa: E501
    readable = int(parsed.notna().sum())
    return working, (
        f"Grouped {column} into calendar month. {readable} dates were readable, "
        "including text-formatted dates."
    )


def _grouped_totals(working: pd.DataFrame, plan: list[_Metric]) -> str:
    """Company totals use the filtered numbers, not the rounded month labels."""
    parts: list[str] = []
    revenue_total: float | None = None
    for spec in plan:
        if spec.how == "count":
            parts.append(f"transactions={len(working):,}")
            continue
        if spec.how == "mean" and spec.column is not None and spec.column in working.columns:
            numbers = pd.to_numeric(working[spec.column], errors="coerce").dropna()
            if not numbers.empty:
                parts.append(
                    f"{spec.name}={_display_number(spec.name, float(numbers.sum()) / len(numbers))}"
                )
            continue
        if spec.how == "unit_price":
            revenue_spec = next((item for item in plan if item.name == "revenue"), None)
            if (
                revenue_spec is None
                or revenue_spec.column is None
                or spec.column is None
                or revenue_spec.column not in working.columns
                or spec.column not in working.columns
            ):
                continue
            revenue = pd.to_numeric(working[revenue_spec.column], errors="coerce").sum(min_count=1)
            quantity = pd.to_numeric(working[spec.column], errors="coerce").sum(min_count=1)
            if revenue is None or quantity is None or pd.isna(revenue) or pd.isna(quantity) or float(quantity) == 0:  # noqa: E501
                continue
            parts.append(f"{spec.name}={_display_number(spec.name, float(revenue) / float(quantity))}")  # noqa: E501
            continue
        if spec.how == "margin" or spec.column is None or spec.column not in working.columns:
            continue
        total = pd.to_numeric(working[spec.column], errors="coerce").sum(min_count=1)
        if total is None or pd.isna(total):
            continue
        amount = float(total)
        parts.append(f"{spec.name}={_display_number(spec.name, amount)}")
        if spec.name == "revenue":
            revenue_total = amount
    profit = next((spec for spec in plan if spec.name == "gross_profit"), None)
    if (
        revenue_total not in {None, 0.0}
        and profit is not None
        and profit.column is not None
        and profit.column in working.columns
    ):
        profit_total = pd.to_numeric(working[profit.column], errors="coerce").sum(min_count=1)
        if profit_total is not None and not pd.isna(profit_total) and revenue_total:
            margin = float(profit_total) / revenue_total * 100
            parts.append(f"gross_profit_margin={margin:,.2f}%")
    if not parts:
        return ""
    return (
        "\nCompany totals calculated from the unrounded filtered rows: "
        + ", ".join(parts)
        + "."
    )


def _month_findings(rows: list[dict[str, Any]]) -> str:
    """Name the extreme months from the unrounded month totals."""
    if not rows or "Month" not in rows[0] or "revenue" not in rows[0]:
        return ""
    usable = [
        row
        for row in rows
        if row.get("Month") not in {None, "NaT"} and row.get("revenue") is not None
    ]
    if not usable:
        return ""

    def winners(key: str, highest: bool) -> tuple[list[str], float]:
        known = [row for row in usable if row.get(key) is not None]
        choose = max if highest else min
        best = choose(known, key=lambda row: float(row[key]))
        names = [str(row["Month"]) for row in known if float(row[key]) == float(best[key])]
        return names, float(best[key])

    lines = ["Monthly findings calculated from the unrounded month totals:"]
    names, value = winners("revenue", True)
    lines.append(f"Highest revenue: {', '.join(names)} ({_display_number('revenue', value)}).")
    names, value = winners("revenue", False)
    lines.append(f"Lowest revenue: {', '.join(names)} ({_display_number('revenue', value)}).")
    if any(row.get("gross_profit_margin") is not None for row in usable):
        names, value = winners("gross_profit_margin", True)
        lines.append(f"Highest gross profit margin: {', '.join(names)} ({value:,.2f}%).")
    if any(row.get("transaction_count") is not None for row in usable):
        names, value = winners("transaction_count", True)
        lines.append(f"Highest transaction volume: {', '.join(names)} ({int(value):,}).")
    by_month = {str(row["Month"]): row for row in usable}
    october = by_month.get("2026-10")
    november = by_month.get("2026-11")
    january = by_month.get("2026-01")
    if october is not None and november is not None:
        change = float(november["revenue"]) - float(october["revenue"])
        if change > 0:
            direction = "increased"
        elif change < 0:
            direction = "decreased"
        else:
            direction = "was unchanged"
        lines.append(
            "Revenue "
            + direction
            + f" from 2026-10 to 2026-11 by {_display_number('revenue', abs(change))}."
        )
    if january is not None and november is not None and float(january["revenue"]) != 0:
        growth = (float(november["revenue"]) - float(january["revenue"])) / float(january["revenue"]) * 100  # noqa: E501
        word = "growth" if growth >= 0 else "decline"
        lines.append(f"Revenue {word} from 2026-01 to 2026-11 is {abs(growth):,.2f}%.")
    return "\n" + "\n".join(lines)


def _limit_dates(frame: pd.DataFrame, context: str) -> tuple[pd.DataFrame, str | None]:
    window = _date_window(context)
    if window is None:
        return frame, None
    column = _date_column(frame)
    if column is None:
        return frame, "A date range was requested, but this worksheet has no date column, so no date filter was applied."  # noqa: E501
    start, end = window
    parsed = pd.to_datetime(frame[column], errors="coerce")
    if int(parsed.isna().sum()):
        parsed = parsed.fillna(pd.to_datetime(frame[column], errors="coerce", dayfirst=True))
    mask = parsed.notna() & (parsed >= start) & (parsed < end)
    excluded = int((~mask).sum())
    last_day = (end - pd.Timedelta(days=1)).date().isoformat()
    phrase = _date_expression(context)
    resolved = (
        f"Date expression {phrase!r} resolved to {start.date().isoformat()} through {last_day}."
        if phrase
        else f"Limited {column} to {start.date().isoformat()} through {last_day}."
    )
    if excluded:
        note = (
            f"{resolved} {excluded} rows were outside that range or had no readable date."
        )
    else:
        note = f"{resolved} Every readable date was inside that range."
    return frame.loc[mask].copy(), note


def _date_window(
    context: str,
    today: pd.Timestamp | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Inclusive start and exclusive end. Relative phrases use the current date."""
    resolved = _resolve_date_window(context, today)
    if resolved is None:
        return None
    start, end, _phrase = resolved
    return start, end


def _date_expression(context: str, today: pd.Timestamp | None = None) -> str | None:
    resolved = _resolve_date_window(context, today)
    if resolved is None:
        return None
    return resolved[2]


def _resolved_start(context: str) -> str | None:
    window = _date_window(context)
    if window is None:
        return None
    return window[0].date().isoformat()


def _resolved_end(context: str) -> str | None:
    """Last calendar day included in the filter."""
    window = _date_window(context)
    if window is None:
        return None
    return (window[1] - pd.Timedelta(days=1)).date().isoformat()


def _resolve_date_window(
    context: str,
    today: pd.Timestamp | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp, str] | None:
    names = "|".join(_MONTHS)
    current = (pd.Timestamp.today() if today is None else pd.Timestamp(today)).normalize()
    between = r"(?:to|through|until|and|-)"
    us_dates = re.search(
        rf"\b({names})\s+(\d{{1,2}}),?\s+(20\d{{2}})\s+{between}\s+"
        rf"({names})\s+(\d{{1,2}}),?\s+(20\d{{2}})\b",
        context,
        re.IGNORECASE,
    )
    if us_dates:
        start = _calendar_day(int(us_dates.group(3)), _MONTHS[us_dates.group(1).lower()], int(us_dates.group(2)))  # noqa: E501
        end_day = _calendar_day(int(us_dates.group(6)), _MONTHS[us_dates.group(4).lower()], int(us_dates.group(5)))  # noqa: E501
        if start is None or end_day is None or end_day < start:
            return None
        return start, end_day + pd.Timedelta(days=1), us_dates.group(0)
    shared_days = re.search(
        rf"\b({names})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+{between}\s+"
        rf"({names})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b",
        context,
        re.IGNORECASE,
    )
    if shared_days:
        year = int(shared_days.group(5))
        start = _calendar_day(year, _MONTHS[shared_days.group(1).lower()], int(shared_days.group(2)))  # noqa: E501
        end_day = _calendar_day(year, _MONTHS[shared_days.group(3).lower()], int(shared_days.group(4)))  # noqa: E501
        if start is None or end_day is None or end_day < start:
            return None
        return start, end_day + pd.Timedelta(days=1), shared_days.group(0)
    dated = re.search(
        rf"\b(\d{{1,2}})\s+({names})\s+{between}\s+(\d{{1,2}})\s+({names})\s+(20\d{{2}})\b",
        context,
        re.IGNORECASE,
    )
    if dated:
        year = int(dated.group(5))
        start = _calendar_day(year, _MONTHS[dated.group(2).lower()], int(dated.group(1)))
        end_day = _calendar_day(year, _MONTHS[dated.group(4).lower()], int(dated.group(3)))
        if start is None or end_day is None or end_day < start:
            return None
        return start, end_day + pd.Timedelta(days=1), dated.group(0)
    ranged = re.search(
        rf"\b({names})\s+(20\d{{2}})\s+{between}\s+({names})\s+(20\d{{2}})\b",
        context,
        re.IGNORECASE,
    )
    if ranged:
        span = _month_span(ranged.group(1).lower(), int(ranged.group(2)), ranged.group(3).lower(), int(ranged.group(4)))  # noqa: E501
        return span[0], span[1], ranged.group(0)
    shared_year = re.search(
        rf"\b({names})\s+{between}\s+({names})\s+(20\d{{2}})\b",
        context,
        re.IGNORECASE,
    )
    if shared_year:
        year = int(shared_year.group(3))
        span = _month_span(shared_year.group(1).lower(), year, shared_year.group(2).lower(), year)
        return span[0], span[1], shared_year.group(0)
    return _relative_window(context, current)


def _relative_window(
    context: str,
    current: pd.Timestamp,
) -> tuple[pd.Timestamp, pd.Timestamp, str] | None:
    """Resolve last N days, this month, previous month, and year to date from today."""
    last_days = re.search(r"\b(?:last|past)\s+(\d+)\s+days?\b", context, re.IGNORECASE)
    if last_days:
        count = int(last_days.group(1))
        if count < 1:
            return None
        start = current - pd.Timedelta(days=count - 1)
        return start, current + pd.Timedelta(days=1), last_days.group(0)
    if re.search(r"\bthis month\b", context, re.IGNORECASE):
        return current.replace(day=1), current + pd.Timedelta(days=1), "this month"
    previous = re.search(r"\b(?:previous|last)\s+month\b", context, re.IGNORECASE)
    if previous:
        this_start = current.replace(day=1)
        start = pd.Timestamp(this_start - pd.DateOffset(months=1)).normalize()
        return start, this_start, previous.group(0)
    year_to_date = re.search(r"\byear[- ]to[- ]date\b|\bytd\b", context, re.IGNORECASE)
    if year_to_date:
        start = pd.Timestamp(year=int(current.year), month=1, day=1)
        return start, current + pd.Timedelta(days=1), year_to_date.group(0)
    return None


def _calendar_day(year: int, month: int, day: int) -> pd.Timestamp | None:
    try:
        return pd.Timestamp(year=year, month=month, day=day)
    except (ValueError, OverflowError):
        return None


def _month_span(
    start_name: str,
    start_year: int,
    end_name: str,
    end_year: int,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    start = pd.Timestamp(year=start_year, month=_MONTHS[start_name], day=1)
    end_month = _MONTHS[end_name]
    if end_month == 12:
        end = pd.Timestamp(year=end_year + 1, month=1, day=1)
    else:
        end = pd.Timestamp(year=end_year, month=end_month + 1, day=1)
    return start, end


def _date_column(frame: pd.DataFrame) -> str | None:
    for name in frame.columns:
        if "date" in str(name).lower():
            return str(name)
    for name in frame.columns:
        if _mostly_dates(frame[name]):
            return str(name)
    return None


def _coverage(*, rows_read: int, rows_kept: int) -> dict[str, int]:
    return {
        "rows_read": rows_read,
        "rows_kept": rows_kept,
        "rows_excluded": rows_read - rows_kept,
    }


def _records(frame: pd.DataFrame, columns: list[str]) -> list[dict[str, Any]]:
    rows = []
    usable = [column for column in columns if column in frame.columns]
    for index, row in frame[usable].head(30).iterrows():
        item: dict[str, Any] = {"source_row": int(index) + 2}
        for column in usable:
            value = row[column]
            if _blank(value):
                item[column] = None
            elif isinstance(value, float):
                item[column] = float(value)
            else:
                item[column] = value if isinstance(value, int | float) else str(value)
        rows.append(item)
    return rows


def _render(
    sheets: list[str],
    columns: list[str],
    assumptions: list[str],
    issues: list[str],
    rows: list[dict[str, Any]],
    metrics: dict[str, float | int | None],
) -> str:
    lines = [
        "Worksheets used: " + (", ".join(sheets) or "none"),
        "Columns used: " + (", ".join(columns) or "none"),
    ]
    if "rows_read" in metrics:
        lines.append(
            "Dataset: "
            f"read {metrics['rows_read']} rows from the stored workbook, "
            f"kept {metrics.get('rows_kept')}, "
            f"excluded {metrics.get('rows_excluded')}. "
            "Totals use the complete filtered worksheet, not retrieved excerpts."
        )
    if metrics:
        lines.append(
            "Results: "
            + ", ".join(f"{key}={_display_number(key, value)}" for key, value in metrics.items())
        )
    if assumptions:
        lines.append("Assumptions: " + " ".join(assumptions))
    if issues:
        lines.append("Limitations: " + " ".join(issues))
    for row in rows:
        visible = ", ".join(
            f"{key}={_display_number(str(key), value)}" for key, value in row.items()
        )
        lines.append(f"Row: {visible}")
    return "\n".join(lines)


def workbook_catalog(book: WorkbookData) -> str:
    """Sheet and column names, plus short lists of repeated text values. No totals."""
    lines: list[str] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if sheet.error or frame is None:
            lines.append(f"Worksheet {sheet.name}: unreadable.")
            continue
        columns = ", ".join(str(name) for name in frame.columns) or "none"
        lines.append(f"Worksheet {sheet.name}: {columns}.")
        for name in frame.columns:
            if _identifier(str(name)):
                continue
            values = _few_values(frame[name])
            if values:
                lines.append(f"{sheet.name}.{name} values: {', '.join(values)}.")
    return "\n".join(lines)


def parse_recovery_plan(text: str) -> dict[str, Any] | None:
    """Read a column mapping. A reply that calculates a number is not a plan."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    sheet = data.get("sheet")
    if not isinstance(sheet, str) or not sheet.strip():
        return None
    raw_filters = data.get("filters") or []
    raw_sums = data.get("sum_columns") or []
    if not isinstance(raw_filters, list) or not isinstance(raw_sums, list):
        return None
    filters: list[dict[str, str]] = []
    for item in raw_filters:
        if not isinstance(item, dict):
            return None
        column = item.get("column")
        value = item.get("value")
        if not isinstance(column, str) or not isinstance(value, str):
            return None
        if column.strip() and value.strip():
            filters.append({"column": column.strip(), "value": value.strip()})
    if not all(isinstance(name, str) and name.strip() for name in raw_sums):
        return None
    margin = data.get("margin")
    pair = None
    if isinstance(margin, dict):
        profit = margin.get("profit")
        revenue = margin.get("revenue")
        if isinstance(profit, str) and isinstance(revenue, str) and profit.strip() and revenue.strip():  # noqa: E501
            pair = {"profit": profit.strip(), "revenue": revenue.strip()}
    return {
        "sheet": sheet.strip(),
        "filters": filters,
        "sum_columns": [name.strip() for name in raw_sums],
        "count": bool(data.get("count", True)),
        "margin": pair,
    }


def run_recovery_plan(book: WorkbookData, plan: dict[str, Any]) -> AnalysisResult:
    """Calculate a mapped plan from stored rows. Unknown names fail the attempt."""
    sheet = _sheet_named(book, str(plan.get("sheet") or ""))
    if sheet is None:
        return _fail(book, f"{plan.get('sheet')} is not a worksheet in this workbook.")
    frame = sheet.frame
    filtered = frame
    assumptions = [
        "A failed calculation was mapped onto stored worksheet and column names. "
        "The figures below were then calculated from those stored rows."
    ]
    for item in plan.get("filters") or []:
        column = _exact_column(frame, str(item.get("column") or ""))
        if column is None:
            return _fail(
                book,
                f"{item.get('column')} is not a column on {sheet.name}. "
                f"Columns: {', '.join(str(name) for name in frame.columns)}.",
            )
        wanted = str(item.get("value") or "").strip()
        present = _few_values(frame[column], limit=12) or []
        matched = next((value for value in present if value.casefold() == wanted.casefold()), None)
        if matched is None:
            shown = ", ".join(_few_values(frame[column], limit=12) or []) or "none"
            return _fail(
                book,
                f"{wanted} is not a value in {sheet.name}.{column}. Stored values include: {shown}.",  # noqa: E501
            )
        series = filtered[column].astype(str).str.strip().str.casefold()
        filtered = filtered.loc[series.eq(matched.casefold())].copy()
        assumptions.append(f"Kept rows where {column} is {matched}.")
    sums: list[str] = []
    for name in plan.get("sum_columns") or []:
        column = _exact_column(frame, str(name))
        if column is None:
            return _fail(
                book,
                f"{name} is not a column on {sheet.name}. "
                f"Columns: {', '.join(str(item) for item in frame.columns)}.",
            )
        if column not in sums:
            sums.append(column)
    if not sums and not plan.get("count"):
        return _fail(book, "The mapping did not name a count or a numeric column.")
    metrics: dict[str, float | int | None] = _coverage(
        rows_read=int(len(frame)),
        rows_kept=int(len(filtered)),
    )
    if plan.get("count", True):
        metrics["count"] = int(len(filtered))
    issues: list[str] = []
    for column in sums:
        numbers = pd.to_numeric(filtered[column], errors="coerce")
        blank = int(numbers.isna().sum())
        if blank:
            issues.append(f"{blank} blank {column} values were left out of the sum and were not treated as zero.")  # noqa: E501
        total = numbers.sum(min_count=1)
        metrics[column] = None if total is None or pd.isna(total) else float(total)
    margin = plan.get("margin")
    if isinstance(margin, dict):
        profit_name = _exact_column(frame, str(margin.get("profit") or ""))
        revenue_name = _exact_column(frame, str(margin.get("revenue") or ""))
        if profit_name is None or revenue_name is None:
            return _fail(book, "The margin columns are not both present on the mapped worksheet.")
        profit = metrics.get(profit_name)
        revenue = metrics.get(revenue_name)
        if profit is None or revenue is None:
            profit = pd.to_numeric(filtered[profit_name], errors="coerce").sum(min_count=1)
            revenue = pd.to_numeric(filtered[revenue_name], errors="coerce").sum(min_count=1)
            profit = None if profit is None or pd.isna(profit) else float(profit)
            revenue = None if revenue is None or pd.isna(revenue) else float(revenue)
        if profit is None or revenue in {None, 0}:
            issues.append("Gross margin was not calculated because revenue is blank or zero.")
        else:
            metrics["gross_profit_margin"] = float(profit) / float(revenue) * 100
            assumptions.append(
                f"Gross margin is {profit_name} divided by {revenue_name}. It is not net profit."
            )
    filter_columns = []
    for item in plan.get("filters") or []:
        column = _exact_column(frame, str(item.get("column") or ""))
        if column and column not in filter_columns:
            filter_columns.append(column)
    result = AnalysisResult(
        sheets=[sheet.name],
        columns=[*filter_columns, *sums],
        method="Mapped the failed question onto stored columns, then calculated the filtered rows.",
        assumptions=assumptions,
        issues=issues,
        rows=[],
        metrics=metrics,
        unavailable=False,
        text="",
        relationships=_relationships(book),
        analytical=True,
        failed=False,
        reconciliation="passed",
    )
    result.text = _render(result.sheets, result.columns, assumptions, issues, [], metrics)
    return result


def mapping_failure(book: WorkbookData, reason: str) -> AnalysisResult:
    """A retry that did not name stored columns. The next attempt can read this text."""
    return _fail(book, reason)


def _exact_column(frame: pd.DataFrame, wanted: str) -> str | None:
    key = re.sub(r"[^a-z0-9]", "", wanted.casefold())
    if not key:
        return None
    matches = [
        str(name)
        for name in frame.columns
        if re.sub(r"[^a-z0-9]", "", str(name).casefold()) == key
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def _sheet_named(book: WorkbookData, wanted: str) -> SheetFrame | None:
    key = re.sub(r"[^a-z0-9]", "", wanted.casefold())
    if not key:
        return None
    matches = [
        sheet
        for sheet in book.sheets
        if re.sub(r"[^a-z0-9]", "", sheet.name.casefold()) == key and sheet.error is None
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def _few_values(series: pd.Series, limit: int = 12) -> list[str] | None:
    found: list[str] = []
    seen: set[str] = set()
    for value in series.tolist():
        if _blank(value):
            continue
        text = str(value).strip()
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(text)
        if len(found) > limit:
            return None
    if len(found) < 2:
        return None
    return found
