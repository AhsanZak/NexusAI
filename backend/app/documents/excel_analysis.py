"""Run checked filters, joins, and aggregations on workbook rows.

The model may explain these results. It does not calculate them.
Numerical work reads the stored workbook. Retrieved text chunks are not the rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import structlog

from app.documents.excel_book import WorkbookData, read_workbook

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


def analyse_workbook(
    filename: str,
    data: bytes,
    question: str,
    prior: list[dict[str, str]] | None = None,
) -> AnalysisResult:
    book = read_workbook(filename, data)
    return analyse_book(book, question, prior)


def analyse_book(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None = None,
) -> AnalysisResult:
    result = _decide_analysis(book, question, prior)
    log.info(
        "excel_analysis",
        workbook=book.filename,
        source="stored_workbook",
        calculation_input="complete_worksheet",
        sheets=result.sheets,
        rows_read=result.metrics.get("rows_read"),
        rows_kept=result.metrics.get("rows_kept"),
        rows_excluded=result.metrics.get("rows_excluded"),
        unavailable=result.unavailable,
    )
    return result


def _decide_analysis(
    book: WorkbookData,
    question: str,
    prior: list[dict[str, str]] | None = None,
) -> AnalysisResult:
    context = _context(question, prior)
    rules = _rules(book)
    relationships = _relationships(book)
    if _asks_quality(context):
        return _quality(book, relationships)
    if _asks_shortfall(context):
        return _shortfall(book, context, relationships)
    if _asks_compare(context):
        return _compare(book, context, rules, relationships)
    if _asks_join(context):
        return _join(book, context, relationships)
    aggregate = _asks_aggregate(context)
    if aggregate is not None:
        return _aggregate(book, context, rules, relationships, aggregate)
    if _named_sheets(book, context):
        return _structure(book, context, relationships)
    return _unavailable(book, "The workbook has no worksheet or column for that question.")


def _shortfall(
    book: WorkbookData,
    context: str,
    relationships: list[str],
) -> AnalysisResult:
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
        return _unavailable(book, "No populated worksheet matches that calculation.")
    measure = _measure_column(frame, context)
    if measure is None:
        return _unavailable(book, f"{sheet_name} has no numeric column for that calculation.")
    assumptions: list[str] = []
    located, location_note = _location_filter(frame, context)
    if location_note:
        assumptions.append(location_note)
    filtered, applied = _apply_rules(located, sheet_name, rules, context, assumptions)
    if applied:
        assumptions.extend(applied)
    else:
        assumptions.append("No workbook rule matched this question, so every populated row was included.")  # noqa: E501
    filtered, date_note = _limit_dates(filtered, context)
    if date_note:
        assumptions.append(date_note)
    coverage = _coverage(rows_read=int(len(frame)), rows_kept=int(len(filtered)))
    groups = _requested_groups(frame, context)
    if groups:
        return _grouped(
            book,
            sheet_name,
            filtered,
            groups,
            context,
            assumptions,
            coverage,
            relationships,
        )
    if operation == "count" and any(word in context.lower() for word in ("unit", "on hand", "quantity", "qty")):  # noqa: E501
        operation = "sum"
    if filtered.empty or measure not in filtered.columns:
        return _unavailable(book, f"{measure} has no numeric values after the filters.")
    numbers = pd.to_numeric(filtered[measure], errors="coerce")
    missing = int(numbers.isna().sum())
    values = numbers.dropna()
    if values.empty:
        return _unavailable(book, f"{measure} has no numeric values after the filters.")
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
    filtered, applied = _apply_rules(actual, actual_name, rules, context, assumptions)
    assumptions.extend(applied)
    measure = _measure_column(filtered, context) or _measure_column(filtered, "revenue amount total")  # noqa: E501
    target_measure = _measure_column(target, "target")
    if measure is None or target_measure is None:
        return _unavailable(book, "A numeric actual column and a numeric target column are both required.")  # noqa: E501
    filtered, target, group_columns = _align_periods(filtered, target, group_columns)
    actual_keys = _group_keys(filtered, group_columns)
    target_keys = _group_keys(target, group_columns)
    actual_sum = (
        filtered.assign(**actual_keys, _measure=pd.to_numeric(filtered[measure], errors="coerce"))
        .dropna(subset=["_measure"])
        .groupby(list(actual_keys), dropna=False)["_measure"]
        .sum()
    )
    target_sum = (
        target.assign(**target_keys, _target=pd.to_numeric(target[target_measure], errors="coerce"))
        .dropna(subset=["_target"])
        .groupby(list(target_keys), dropna=False)["_target"]
        .sum()
    )
    joined = pd.concat([actual_sum.rename("Actual"), target_sum.rename("Target")], axis=1)
    missing_keys = int(joined["Actual"].isna().sum() + joined["Target"].isna().sum())
    joined = joined.dropna()
    joined["Variance"] = joined["Actual"] - joined["Target"]
    rows = []
    for key, row in joined.reset_index().iterrows():
        record = {column: row[column] for column in actual_keys}
        record["Actual"] = float(row["Actual"])
        record["Target"] = float(row["Target"])
        record["Variance"] = float(row["Variance"])
        rows.append(record)
        del key
    issues = []
    if missing_keys:
        issues.append("Groups missing from either worksheet were left out of the comparison.")
    assumptions.append(
        f"Compared {measure} from {actual_name} with {target_measure} from {target_name} "
        f"by {', '.join(group_columns)}."
    )
    metrics: dict[str, float | int | None] = {
        "rows": len(rows),
        "actual": float(joined["Actual"].sum()) if len(joined) else 0.0,
        "target": float(joined["Target"].sum()) if len(joined) else 0.0,
        "variance": float(joined["Variance"].sum()) if len(joined) else 0.0,
    }
    return AnalysisResult(
        sheets=[actual_name, target_name],
        columns=[*group_columns, measure, target_measure, "Variance"],
        method="Grouped both worksheets on their shared keys and subtracted the target from the actual.",  # noqa: E501
        assumptions=assumptions,
        issues=issues,
        rows=rows[:40],
        metrics=metrics,
        unavailable=False,
        text=_render([actual_name, target_name], list(actual_keys), assumptions, issues, rows[:40], metrics),  # noqa: E501
        relationships=relationships,
    )


def _join(book: WorkbookData, context: str, relationships: list[str]) -> AnalysisResult:
    left_name, right_name, key = _join_request(book, context, relationships)
    if left_name is None or right_name is None or key is None:
        return _unavailable(book, "No validated column links the worksheets named in the question.")
    left = book.frame(left_name)
    right = book.frame(right_name)
    assert left is not None and right is not None
    merged, issues = _merge(left, right, key)
    assumptions = [f"Joined {left_name}.{key} to {right_name}.{key} after checking the values overlap."]  # noqa: E501
    columns = [str(name) for name in merged.columns[:12]]
    rows = _records(merged, columns)
    return AnalysisResult(
        sheets=[left_name, right_name],
        columns=columns,
        method=f"Inner-joined the worksheets on {key} and kept unmatched keys out of the result.",
        assumptions=assumptions,
        issues=issues,
        rows=rows[:30],
        metrics={"rows": int(len(merged))},
        unavailable=False,
        text=_render([left_name, right_name], [key], assumptions, issues, rows[:30], {"rows": int(len(merged))}),  # noqa: E501
        relationships=relationships,
    )


def _quality(book: WorkbookData, relationships: list[str]) -> AnalysisResult:
    issues: list[str] = []
    columns: list[str] = []
    for sheet in book.sheets:
        if sheet.error or sheet.frame.empty:
            continue
        frame = sheet.frame
        for name in frame.columns:
            missing = int(frame[name].map(_blank).sum())
            if missing:
                issues.append(f"{sheet.name}.{name} has {missing} blank values.")
                columns.append(str(name))
            inconsistent = _inconsistent_dates(frame[name])
            if inconsistent:
                issues.append(f"{sheet.name}.{name} has {inconsistent} values that are not dates.")
            clashes = _near_duplicates(frame[name])
            for left, right in clashes:
                issues.append(f"{sheet.name}.{name} uses both {left!r} and {right!r}.")
    if not issues:
        issues.append("No blank cells, inconsistent dates, or near-duplicate labels were found.")
    return AnalysisResult(
        sheets=book.names(),
        columns=list(dict.fromkeys(columns))[:12],
        method="Counted blanks, date values that do not parse, and labels that match after case and spacing are removed.",  # noqa: E501
        assumptions=["Blank cells were reported as missing and were not filled with zero."],
        issues=issues,
        rows=[],
        metrics={"findings": len(issues)},
        unavailable=False,
        text=_render(book.names(), [], [], issues, [], {"findings": len(issues)}),
        relationships=relationships,
    )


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
        values = re.findall(r"\b[A-Z][A-Za-z]+\b", rule.note)
        values = [value for value in values if value.lower() not in _STOP and value.lower() not in lowered]  # noqa: E501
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
    links: list[str] = []
    sheets = [sheet for sheet in book.sheets if sheet.error is None and not sheet.frame.empty]
    for index, left in enumerate(sheets):
        for right in sheets[index + 1 :]:
            shared = [name for name in left.frame.columns if name in set(right.frame.columns)]
            for name in shared:
                if _compatible(left.frame[name], right.frame[name]):
                    links.append(f"{left.name}.{name} = {right.name}.{name}")
                else:
                    links.append(
                        f"{left.name}.{name} and {right.name}.{name} share a name but their values do not match."  # noqa: E501
                    )
    return links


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
    extra = [name for name in right.columns if name not in set(left.columns)]
    merged, _issues = _merge(left, right[list({key, *extra})], str(key))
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


def _best_sheet(book: WorkbookData, context: str) -> str | None:
    named = _named_sheets(book, context)
    if named:
        return named[0]
    best_name = None
    best_score = 0
    for sheet in book.sheets:
        if sheet.frame.empty:
            continue
        score = sum(1 for column in sheet.frame.columns if str(column).lower() in context.lower())
        if score > best_score:
            best_name = sheet.name
            best_score = score
    return best_name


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
) -> tuple[str | None, str | None, str | None]:
    named = _named_sheets(book, context)
    if len(named) < 2:
        return None, None, None
    for link in relationships:
        if "do not match" in link:
            continue
        left, _sep, right = link.partition(" = ")
        left_sheet, _sep, key = left.partition(".")
        right_sheet, _sep, right_key = right.partition(".")
        if {left_sheet, right_sheet} <= set(named) and key == right_key:
            return left_sheet, right_sheet, key
    return None, None, None


def _location_filter(frame: pd.DataFrame, context: str) -> tuple[pd.DataFrame, str | None]:
    lowered = context.lower()
    for name in frame.columns:
        if not _group_name(str(name)):
            continue
        values = {str(value).strip() for value in frame[name].tolist() if not _blank(value)}
        for value in sorted(values, key=len, reverse=True):
            if len(value) >= 3 and value.lower() in lowered:
                matched = frame[frame[name].astype(str).str.strip() == value]
                return matched, f"Limited {name} to {value} from the question or the earlier turn."
    return frame, None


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
    return any(word in lowered for word in ("reorder", "below", "shortfall", "replenish"))


def _asks_compare(context: str) -> bool:
    lowered = context.lower()
    return "target" in lowered and any(word in lowered for word in ("compare", "against", "variance", "versus", "vs"))  # noqa: E501


def _asks_join(context: str) -> bool:
    return any(word in context.lower() for word in ("join", "using product_id", "linked by", "matched on"))  # noqa: E501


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
        if len(text) < 3 or text.isdigit():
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
    if re.search(r"\b(there|that branch|that warehouse|that product|same branch)\b", question.lower()):  # noqa: E501
        return text
    return question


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
    actual["Month"] = pd.to_datetime(actual[actual_date], errors="coerce").dt.to_period("M").astype(str)  # noqa: E501
    target["Month"] = pd.to_datetime(target[target_date], errors="coerce").dt.to_period("M").astype(str)  # noqa: E501
    return actual, target, [*columns, "Month"]


def _grouped(
    book: WorkbookData,
    sheet_name: str,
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
    columns = [*groups, *[spec.name for spec in plan]]
    metrics: dict[str, float | int | None] = {"rows": len(rows), **coverage}
    return AnalysisResult(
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
        text=_render([sheet_name], columns, assumptions, issues, rows[:30], metrics),
        relationships=relationships,
    )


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
    if revenue is not None and any(word in lowered for word in ("average", "mean")):
        plan.append(_Metric("average_transaction_value", revenue, "mean"))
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
        return float(profit) / float(revenue)
    if spec.column is None or spec.column not in part.columns:
        return None
    numbers = pd.to_numeric(part[spec.column], errors="coerce")
    if spec.how == "mean":
        return None if numbers.dropna().empty else float(numbers.mean())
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


def _requested_groups(frame: pd.DataFrame, context: str) -> list[str]:
    """Columns named with each, per, or by. Later measure words are not groups."""
    lowered = context.lower()
    spans = re.findall(r"\b(?:each|per|by)\b([^.]{0,80})", lowered)
    if not spans:
        return []
    window = " ".join(
        re.split(r"\b(?:from|show|where|with|calculate)\b", span)[0] for span in spans
    )
    found: list[str] = []
    for name in frame.columns:
        tokens = [
            token
            for token in re.findall(r"[a-z0-9]+", str(name).lower())
            if len(token) > 2 and token not in {"sale", "sales", "net", "sar", "the"}
        ]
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
    if excluded:
        note = (
            f"Limited {column} to {start.date().isoformat()} through {last_day}. "
            f"{excluded} rows were outside that range or had no readable date."
        )
    else:
        note = (
            f"Limited {column} to {start.date().isoformat()} through {last_day}. "
            "Every readable date was inside that range."
        )
    return frame.loc[mask].copy(), note


def _date_window(context: str) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    names = "|".join(_MONTHS)
    text = context.lower()
    ranged = re.search(
        rf"\b({names})\s+(20\d{{2}})\s+(?:to|through|until|and|-)\s+({names})\s+(20\d{{2}})\b",
        text,
    )
    if ranged:
        return _month_span(ranged.group(1), int(ranged.group(2)), ranged.group(3), int(ranged.group(4)))  # noqa: E501
    shared_year = re.search(
        rf"\b({names})\s+(?:to|through|until|and|-)\s+({names})\s+(20\d{{2}})\b",
        text,
    )
    if shared_year:
        year = int(shared_year.group(3))
        return _month_span(shared_year.group(1), year, shared_year.group(2), year)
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
            + ", ".join(f"{key}={value:.4g}" if isinstance(value, float) else f"{key}={value}" for key, value in metrics.items())  # noqa: E501
        )
    if assumptions:
        lines.append("Assumptions: " + " ".join(assumptions))
    if issues:
        lines.append("Limitations: " + " ".join(issues))
    for row in rows[:8]:
        visible = ", ".join(f"{key}={value}" for key, value in row.items())
        lines.append(f"Row: {visible}")
    return "\n".join(lines)
