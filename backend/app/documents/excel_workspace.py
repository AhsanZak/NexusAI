"""Workbook workspace figures computed from the stored file and its chunks.

No worksheet name or sample total is built in. Pagination never returns the whole sheet.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

from app.documents.excel_book import WorkbookData, _present, build_chunks
from app.documents.excel_intelligence import _could_be_dates, _looks_like_key, _parsed_dates


def page_rows(
    book: WorkbookData,
    sheet_name: str,
    *,
    page: int,
    page_size: int,
    query: str = "",
    sort: str | None = None,
    descending: bool = False,
    column_filter: str | None = None,
    filter_value: str | None = None,
) -> dict[str, Any]:
    sheet = next((item for item in book.sheets if item.name == sheet_name), None)
    if sheet is None or sheet.error:
        return {}
    frame = sheet.frame.copy()
    frame.insert(0, "_excel_row", range(2, len(frame) + 2))
    if column_filter and filter_value and column_filter in frame.columns:
        text = frame[column_filter].map(_cell_text)
        frame = frame[text.str.casefold() == filter_value.casefold()]
    if query.strip():
        needle = query.casefold()
        mask = pd.Series(False, index=frame.index)
        for name in frame.columns:
            if name == "_excel_row":
                continue
            mask = mask | frame[name].map(_cell_text).str.casefold().str.contains(needle, regex=False)  # noqa: E501
        frame = frame[mask]
    if sort and sort in frame.columns:
        frame = frame.sort_values(sort, ascending=not descending, kind="mergesort")
    total = int(len(frame))
    start = max(page - 1, 0) * page_size
    window = frame.iloc[start : start + page_size]
    rows = []
    for record in window.to_dict(orient="records"):
        excel_row = int(record.pop("_excel_row"))
        rows.append({"excel_row": excel_row, "values": {str(key): _json_value(value) for key, value in record.items()}})  # noqa: E501
    return {
        "sheet": sheet_name,
        "total": total,
        "page": page,
        "page_size": page_size,
        "columns": _column_details(sheet.frame),
        "rows": rows,
    }


def describe_workbook(book: WorkbookData) -> list[dict[str, Any]]:
    """Descriptive facts for whatever columns this workbook actually contains."""
    facts: list[dict[str, Any]] = []
    for sheet in book.sheets:
        if sheet.error or sheet.frame.empty:
            continue
        frame = sheet.frame
        if int(frame.duplicated().sum()):
            facts.append(
                {
                    "kind": "duplicate_rows",
                    "sheet": sheet.name,
                    "column": "",
                    "detail": f"{int(frame.duplicated().sum())} repeated records",
                }
            )
        for name in frame.columns:
            series = frame[name]
            label = str(name)
            missing = int(series.map(lambda value: not _present(value)).sum())
            if missing:
                facts.append(
                    {
                        "kind": "missing",
                        "sheet": sheet.name,
                        "column": label,
                        "detail": f"{missing} blank values",
                    }
                )
            present = [value for value in series.tolist() if _present(value)]
            unique = {_cell_text(value).casefold() for value in present}
            if _looks_like_key(label) and len(unique) < len(present):
                facts.append(
                    {
                        "kind": "duplicate_identifier",
                        "sheet": sheet.name,
                        "column": label,
                        "detail": f"{len(present) - len(unique)} repeated identifier values",
                    }
                )
            numbers = pd.to_numeric(series, errors="coerce")
            numeric_ratio = float(numbers.notna().sum()) / max(len(present), 1)
            if present and numeric_ratio >= 0.8 and not _looks_like_key(label):
                clean = numbers.dropna()
                spread = float(clean.std(ddof=0)) if len(clean) else 0.0
                center = float(clean.mean()) if len(clean) else 0.0
                outlier_count = 0
                if spread > 0:
                    outlier_count = int(((clean - center).abs() > spread * 3).sum())
                facts.append(
                    {
                        "kind": "measure",
                        "sheet": sheet.name,
                        "column": label,
                        "minimum": float(clean.min()) if len(clean) else None,
                        "maximum": float(clean.max()) if len(clean) else None,
                        "average": center if len(clean) else None,
                        "total": float(clean.sum()) if len(clean) else None,
                        "outlier_count": outlier_count,
                        "detail": f"{len(clean)} numeric values",
                    }
                )
                continue
            if _could_be_dates(series):
                parsed = _parsed_dates(series)
                if parsed is not None and int(parsed.notna().sum()) >= max(1, int(0.6 * len(present))):  # noqa: E501
                    facts.append(
                        {
                            "kind": "dates",
                            "sheet": sheet.name,
                            "column": label,
                            "minimum": parsed.min().date().isoformat(),
                            "maximum": parsed.max().date().isoformat(),
                            "detail": f"{int(parsed.notna().sum())} date values",
                        }
                    )
                    continue
            if 1 < len(unique) <= 12:
                counts = series.map(_cell_text).value_counts().head(8)
                facts.append(
                    {
                        "kind": "distribution",
                        "sheet": sheet.name,
                        "column": label,
                        "detail": ", ".join(f"{key} ({int(value)})" for key, value in counts.items() if key),  # noqa: E501
                    }
                )
    return facts


def validate_workbook(
    book: WorkbookData,
    manifest: dict[str, Any],
    chunks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare the stored file, the saved profile, and the persisted chunks."""
    expected = build_chunks(book)
    profile_sheets = {item["name"]: item for item in manifest.get("sheets", [])}
    warnings: list[str] = []
    sheet_gaps = []
    for sheet in book.sheets:
        profile = profile_sheets.get(sheet.name)
        rows = 0 if sheet.frame is None else int(len(sheet.frame))
        columns = [] if sheet.frame is None else [str(name) for name in sheet.frame.columns]
        if profile is None:
            sheet_gaps.append(f"{sheet.name} is missing from the profile")
            continue
        if int(profile.get("rows") or 0) != rows:
            sheet_gaps.append(f"{sheet.name} profile rows {profile.get('rows')} differ from {rows} stored rows")  # noqa: E501
        profile_columns = [column["name"] for column in profile.get("columns", [])]
        if profile_columns != columns:
            sheet_gaps.append(f"{sheet.name} columns differ from the stored worksheet")
        for note in profile.get("date_anomalies") or []:
            warnings.append(f"{sheet.name} {note}")
        for note in profile.get("numeric_anomalies") or []:
            warnings.append(f"{sheet.name} {note}")
        formulas = profile.get("formulas") or {}
        if int(formulas.get("count") or 0):
            warnings.append(f"{sheet.name} has {formulas['count']} formulas; cached values were read")  # noqa: E501
    for name in sorted(set(profile_sheets) - {sheet.name for sheet in book.sheets}):
        sheet_gaps.append(f"Profile worksheet {name} is not in the stored file")
    embedded = sum(1 for chunk in chunks if chunk.get("embedded"))
    persisted = len(chunks)
    generated = len(expected)
    failed = [sheet.name for sheet in book.sheets if sheet.error]
    covered = {_chunk_sheet(chunk.get("content", "")) for chunk in chunks}
    missing_regions = [
        sheet.name
        for sheet in book.sheets
        if sheet.error is None and not sheet.frame.empty and sheet.name not in covered
    ]
    pending = max(generated - persisted, 0)
    ready = not sheet_gaps and not failed and not missing_regions and persisted == generated and embedded == persisted  # noqa: E501
    if persisted != generated:
        warnings.append(f"{generated} chunks were generated and {persisted} were persisted")
    if embedded != persisted:
        warnings.append(f"{persisted - embedded} persisted chunks have no embedding")
    warnings.extend(sheet_gaps)
    warnings.extend(f"{name} was not indexed" for name in missing_regions)
    return {
        "status": "ready" if ready else "incomplete",
        "worksheets_in_file": len(book.sheets),
        "worksheets_in_profile": len(profile_sheets),
        "rows_in_file": sum(0 if sheet.frame is None else int(len(sheet.frame)) for sheet in book.sheets),  # noqa: E501
        "rows_in_profile": sum(int(item.get("rows") or 0) for item in profile_sheets.values()),
        "columns_in_file": sum(0 if sheet.frame is None else len(sheet.frame.columns) for sheet in book.sheets),  # noqa: E501
        "columns_in_profile": sum(len(item.get("columns") or []) for item in profile_sheets.values()),  # noqa: E501
        "chunks_generated": generated,
        "chunks_persisted": persisted,
        "chunks_embedded": embedded,
        "chunks_failed": len(failed),
        "chunks_pending": pending,
        "missing_regions": missing_regions,
        "failed_sheets": failed,
        "warnings": warnings,
    }


def index_page(chunks: list[dict[str, Any]], *, page: int, page_size: int) -> dict[str, Any]:
    parsed = [_parse_chunk(chunk) for chunk in chunks]
    start = max(page - 1, 0) * page_size
    coverage: dict[str, dict[str, Any]] = {}
    for item in parsed:
        sheet = item["sheet"] or "workbook"
        bucket = coverage.setdefault(sheet, {"sheet": sheet, "chunks": 0, "embedded": 0, "row_ranges": []})  # noqa: E501
        bucket["chunks"] += 1
        bucket["embedded"] += 1 if item["embedded"] else 0
        if item["rows"]:
            bucket["row_ranges"].append(item["rows"])
    return {
        "total": len(parsed),
        "embedded": sum(1 for item in parsed if item["embedded"]),
        "pending": sum(1 for item in parsed if not item["embedded"]),
        "failed": 0,
        "page": page,
        "page_size": page_size,
        "chunks": parsed[start : start + page_size],
        "coverage": list(coverage.values()),
    }


def _column_details(frame: pd.DataFrame) -> list[dict[str, Any]]:
    details = []
    for position, name in enumerate(frame.columns, start=1):
        series = frame[name]
        present = [value for value in series.tolist() if _present(value)]
        missing = int(len(series) - len(present))
        samples = [_json_value(value) for value in present[:3]]
        kind = _column_kind(series, present)
        warnings = []
        if missing:
            warnings.append(f"{missing} blank")
        if _looks_like_key(str(name)) and len({_cell_text(value).casefold() for value in present}) < len(present):  # noqa: E501
            warnings.append("identifier repeats")
        details.append(
            {
                "name": str(name),
                "position": position,
                "dtype": kind,
                "non_null": len(present),
                "missing": missing,
                "unique": len({_cell_text(value).casefold() for value in present}),
                "samples": samples,
                "description": _describe_column(str(name), kind, len(present), missing),
                "warnings": warnings,
            }
        )
    return details


def _describe_column(name: str, kind: str, present: int, missing: int) -> str:
    blank = f" {missing} values are blank." if missing else ""
    if _looks_like_key(name):
        return f"Identifier column with {present} populated values.{blank}"
    return f"{kind.capitalize()} column with {present} populated values.{blank}"


def _column_kind(series: pd.Series, present: list[Any]) -> str:
    if not present:
        return "empty"
    if _could_be_dates(series):
        parsed = _parsed_dates(series)
        if parsed is not None and float(parsed.notna().sum()) / len(present) >= 0.6:
            return "date"
    numbers = pd.to_numeric(series, errors="coerce")
    if float(numbers.notna().sum()) / len(present) >= 0.8:
        return "number"
    return "text"


def _parse_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
    content = str(chunk.get("content") or "")
    return {
        "chunk_index": chunk.get("chunk_index"),
        "sheet": _field(content, "Worksheet"),
        "kind": _field(content, "Document type"),
        "rows": _field(content, "Rows"),
        "embedded": bool(chunk.get("embedded")),
        "content": content,
    }


def _chunk_sheet(content: str) -> str:
    return _field(content, "Worksheet")


def _field(content: str, label: str) -> str:
    prefix = f"{label}:"
    for line in content.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _cell_text(value: Any) -> str:
    if not _present(value):
        return ""
    rendered = _json_value(value)
    return "" if rendered is None else str(rendered)


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if hasattr(value, "item"):
        try:
            return _json_value(value.item())
        except Exception:
            return str(value)
    text = str(value).strip()
    return text or None
