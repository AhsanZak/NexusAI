"""Read every worksheet once, profile it, and build sheet-aware text chunks."""

from __future__ import annotations

import io
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

EXCEL_MARK = "[[excel]]"
_ROW_GROUP = 1
_COLUMN_VALUES = 200
_LONG_TEXT = 180


@dataclass
class SheetFrame:
    name: str
    state: str
    frame: pd.DataFrame
    error: str | None = None


@dataclass
class WorkbookData:
    filename: str
    sheets: list[SheetFrame] = field(default_factory=list)

    def frame(self, name: str) -> pd.DataFrame | None:
        for sheet in self.sheets:
            if sheet.name == name and sheet.error is None:
                return sheet.frame
        return None

    def names(self) -> list[str]:
        return [sheet.name for sheet in self.sheets]


def ingest_excel(filename: str, data: bytes) -> tuple[list[str], dict[str, Any]]:
    """Return one chunk per summary, record, column and long cell, plus the ingestion report."""
    book = read_workbook(filename, data)
    chunks = build_chunks(book)
    report = ingestion_report(book, chunks)
    return chunks, report


def read_workbook(filename: str, data: bytes) -> WorkbookData:
    suffix = filename[filename.rfind(".") :].lower() if "." in filename else ""
    if suffix == ".xls":
        return _read_xls(filename, data)
    if suffix == ".xlsx":
        return _read_xlsx(filename, data)
    raise ValueError("Excel ingestion expects .xlsx or .xls")


def build_chunks(book: WorkbookData) -> list[str]:
    chunks = [_workbook_summary(book)]
    for sheet in book.sheets:
        chunks.append(_sheet_summary(book.filename, sheet))
        if sheet.error is None and not sheet.frame.empty:
            chunks.extend(_row_chunks(book.filename, sheet))
            chunks.extend(_column_chunks(book.filename, sheet))
            chunks.extend(_long_text_chunks(book.filename, sheet))
    return chunks


def ingestion_report(book: WorkbookData, chunks: list[str]) -> dict[str, Any]:
    per_sheet = Counter(
        _field(chunk, "Worksheet") for chunk in chunks if _field(chunk, "Worksheet")
    )
    sheets: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    empty: list[str] = []
    hidden: list[str] = []
    for sheet in book.sheets:
        rows = 0 if sheet.frame is None else int(len(sheet.frame))
        if sheet.state != "visible":
            hidden.append(sheet.name)
        if sheet.error:
            failed.append({"sheet": sheet.name, "error": sheet.error})
        elif rows == 0:
            empty.append(sheet.name)
        profile = _sheet_facts(sheet.frame) if sheet.error is None and rows else _empty_facts()
        sheets.append(
            {
                "name": sheet.name,
                "state": sheet.state,
                "empty": sheet.error is None and rows == 0,
                "rows": rows,
                "columns": 0 if sheet.frame is None else int(len(sheet.frame.columns)),
                "column_names": [] if sheet.frame is None else [str(name) for name in sheet.frame.columns],  # noqa: E501
                "chunks": int(per_sheet.get(sheet.name, 0)),
                "error": sheet.error,
                "missing_cells": profile["missing_cells"],
                "duplicate_rows": profile["duplicate_rows"],
                "long_text_columns": profile["long_text_columns"],
                "duplicate_keys": profile["duplicate_keys"],
            }
        )
    searchable = [
        item["name"]
        for item in sheets
        if not item["empty"] and item["error"] is None and item["chunks"] > 0
    ]
    non_empty = [item["name"] for item in sheets if not item["empty"] and item["error"] is None]
    return {
        "discovered": len(book.sheets),
        "processed": len(book.sheets) - len(failed),
        "embedded": 0,
        "stored": len(chunks),
        "failed_count": len(failed),
        "failed": failed,
        "empty": empty,
        "hidden": hidden,
        "searchable": searchable,
        "complete": not failed and set(non_empty) <= set(searchable),
        "sheets": sheets,
        "relationships": _relationship_notes(book),
        "long_text": [
            f"{item['name']}.{column}"
            for item in sheets
            for column in item["long_text_columns"]
        ],
        "duplicate_keys": [
            f"{item['name']}.{column}"
            for item in sheets
            for column in item["duplicate_keys"]
        ],
    }


def select_excel_chunks(
    question: str,
    chunks: list[str],
    prior: list[dict[str, str]] | None = None,
    limit: int = 8,
) -> list[int]:
    """Keep every worksheet the question names, then the closest rows from those sheets."""
    from app.documents.vectors import cosine, term_vector

    text = _blob(question, prior)
    mentioned = [
        _field(chunk, "Worksheet")
        for chunk in chunks
        if _field(chunk, "Worksheet") and _field(chunk, "Worksheet").lower() in text.lower()
    ]
    chosen = list(dict.fromkeys(name for name in mentioned if name))
    if not chosen:
        scores: Counter[str] = Counter()
        for chunk in chunks:
            name = _field(chunk, "Worksheet")
            if not name:
                continue
            scores[name] += _overlap(text, chunk)
        chosen = [name for name, score in scores.most_common(3) if score > 0]
    picked: list[int] = []
    for index, chunk in enumerate(chunks):
        kind = _field(chunk, "Document type")
        name = _field(chunk, "Worksheet")
        if kind == "excel-workbook" or (kind == "excel-sheet" and (not chosen or name in chosen)):
            picked.append(index)
    query = term_vector(text)
    ranked = sorted(
        (
            (cosine(query, term_vector(chunk)), index)
            for index, chunk in enumerate(chunks)
            if _field(chunk, "Document type") == "excel-records"
            and (not chosen or _field(chunk, "Worksheet") in chosen)
        ),
        reverse=True,
    )
    for _score, index in ranked:
        if index not in picked:
            picked.append(index)
        if len(picked) >= limit:
            break
    present = {_field(chunks[index], "Worksheet") for index in picked}
    for name in chosen:
        if name in present:
            continue
        for index, chunk in enumerate(chunks):
            if _field(chunk, "Worksheet") == name and index not in picked:
                picked.append(index)
                break
    return picked[: max(limit, len(chosen) + 2)]


def _read_xlsx(filename: str, data: bytes) -> WorkbookData:
    from openpyxl import load_workbook  # type: ignore[import-untyped]

    book = WorkbookData(filename)
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for name in workbook.sheetnames:
            sheet = workbook[name]
            state = str(getattr(sheet, "sheet_state", "visible") or "visible")
            try:
                frame = _frame_from_rows(list(sheet.iter_rows(values_only=True)))
                book.sheets.append(SheetFrame(name, state, frame))
            except Exception as exc:
                book.sheets.append(SheetFrame(name, state, pd.DataFrame(), str(exc)))
    finally:
        workbook.close()
    return book


def _read_xls(filename: str, data: bytes) -> WorkbookData:
    import xlrd  # type: ignore[import-untyped]

    book = WorkbookData(filename)
    workbook = xlrd.open_workbook(file_contents=data)
    for sheet in workbook.sheets():
        state = "visible" if sheet.visibility == 0 else "hidden"
        try:
            rows = [
                [sheet.cell_value(row, col) for col in range(sheet.ncols)]
                for row in range(sheet.nrows)
            ]
            book.sheets.append(SheetFrame(sheet.name, state, _frame_from_rows(rows)))
        except Exception as exc:
            book.sheets.append(SheetFrame(sheet.name, state, pd.DataFrame(), str(exc)))
    return book


def _frame_from_rows(rows: Sequence[Sequence[Any]]) -> pd.DataFrame:
    filled = [list(row) for row in rows if any(_present(cell) for cell in row)]
    if not filled:
        return pd.DataFrame()
    header = [_header_name(cell, index) for index, cell in enumerate(filled[0])]
    seen: Counter[str] = Counter()
    names: list[str] = []
    for name in header:
        seen[name] += 1
        names.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    records = []
    for row in filled[1:]:
        values = list(row) + [None] * (len(names) - len(row))
        records.append(dict(zip(names, values[: len(names)], strict=True)))
    return pd.DataFrame.from_records(records, columns=names)


def _header_name(cell: Any, index: int) -> str:
    text = _plain(cell)
    return text or f"Column_{index + 1}"


def _workbook_summary(book: WorkbookData) -> str:
    lines = [
        EXCEL_MARK,
        f"Workbook: {book.filename}",
        "Document type: excel-workbook",
        f"Worksheets: {', '.join(book.names())}",
    ]
    for sheet in book.sheets:
        if sheet.error:
            lines.append(f"Worksheet {sheet.name}: failed ({sheet.error})")
        else:
            lines.append(
                f"Worksheet {sheet.name}: {sheet.state}, {len(sheet.frame)} rows, "
                f"columns {', '.join(str(name) for name in sheet.frame.columns) or 'none'}"
            )
    hidden = [sheet.name for sheet in book.sheets if sheet.state != "visible"]
    empty = [sheet.name for sheet in book.sheets if sheet.error is None and sheet.frame.empty]
    if hidden:
        lines.append("Hidden worksheets processed: " + ", ".join(hidden))
    if empty:
        lines.append("Empty worksheets: " + ", ".join(empty))
    return "\n".join(lines)


def _sheet_summary(filename: str, sheet: SheetFrame) -> str:
    lines = [
        EXCEL_MARK,
        f"Workbook: {filename}",
        f"Worksheet: {sheet.name}",
        "Document type: excel-sheet",
        f"Visibility: {sheet.state}",
    ]
    if sheet.error:
        lines.append(f"Error: {sheet.error}")
        return "\n".join(lines)
    frame = sheet.frame
    lines.append(f"Rows: {len(frame)}")
    lines.append(f"Columns: {', '.join(str(name) for name in frame.columns) or 'none'}")
    if frame.empty:
        lines.append("This worksheet has no populated rows.")
        return "\n".join(lines)
    profile = profile_frame(frame)
    lines.append("Missing values: " + _pairs(profile["missing"]))
    if profile["duplicate_rows"]:
        lines.append(f"Duplicate records: {profile['duplicate_rows']}")
    if profile["numeric"]:
        lines.append("Numeric summary: " + _pairs(profile["numeric"]))
    if profile["dates"]:
        lines.append("Date ranges: " + _pairs(profile["dates"]))
    if profile["samples"]:
        lines.append("Sample: " + " | ".join(_record_inline(profile["samples"][0])))
    return "\n".join(lines)


def profile_frame(frame: pd.DataFrame) -> dict[str, Any]:
    missing = {str(name): int(frame[name].map(_missing).sum()) for name in frame.columns}
    numeric: dict[str, str] = {}
    dates: dict[str, str] = {}
    for name in frame.columns:
        series = frame[name]
        numbers = _numbers(series)
        if numbers is not None and not _identifier(str(name), series):
            numeric[str(name)] = (
                f"min {_num(numbers.min())}, max {_num(numbers.max())}, "
                f"average {_num(numbers.mean())}, sum {_num(numbers.sum())}"
            )
        parsed = _dates(series)
        if parsed is not None:
            dates[str(name)] = f"{parsed.min().date().isoformat()} to {parsed.max().date().isoformat()}"  # noqa: E501
    samples = frame.head(3).to_dict(orient="records")
    return {
        "missing": {key: value for key, value in missing.items() if value},
        "duplicate_rows": int(frame.duplicated().sum()),
        "numeric": numeric,
        "dates": dates,
        "samples": samples,
    }


def _row_chunks(filename: str, sheet: SheetFrame) -> list[str]:
    frame = sheet.frame
    chunks: list[str] = []
    rows = frame.to_dict(orient="records")
    start = 0
    while start < len(rows):
        group = rows[start : start + _ROW_GROUP]
        first = start + 2
        last = start + len(group) + 1
        lines = [
            EXCEL_MARK,
            f"Workbook: {filename}",
            f"Worksheet: {sheet.name}",
            "Document type: excel-records",
            f"Rows: {first}-{last}",
        ]
        for offset, record in enumerate(group):
            lines.append(f"Record row {first + offset}")
            lines.extend(_record_inline(record))
        chunks.append("\n".join(lines))
        start += _ROW_GROUP
    return chunks


def _column_chunks(filename: str, sheet: SheetFrame) -> list[str]:
    """One chunk per column, described from every row of the worksheet and not a sample."""
    frame = sheet.frame
    chunks: list[str] = []
    for position, name in enumerate(frame.columns, start=1):
        series = frame[name]
        blank = int(series.map(_missing).sum())
        lines = [
            EXCEL_MARK,
            f"Workbook: {filename}",
            f"Worksheet: {sheet.name}",
            "Document type: excel-column",
            f"Column: {name}",
            f"Position: {position}",
            f"Rows: {len(frame)}",
            f"Blank cells: {blank}",
        ]
        numbers = _numbers(series)
        if numbers is not None and not _identifier(str(name), series):
            lines.append(
                f"Numeric summary: min {_num(numbers.min())}, max {_num(numbers.max())}, "
                f"average {_num(numbers.mean())}, sum {_num(numbers.sum())}"
            )
        parsed = _dates(series)
        if parsed is not None:
            lines.append(f"Date range: {parsed.min().date().isoformat()} to {parsed.max().date().isoformat()}")  # noqa: E501
        counts = Counter(_plain(value) for value in series.tolist() if _present(value))
        lines.append(f"Distinct values: {len(counts)}")
        if 0 < len(counts) <= _COLUMN_VALUES:
            ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            lines.append("Stored values: " + "; ".join(f"{value} ({count})" for value, count in ranked))  # noqa: E501
        chunks.append("\n".join(lines))
    return chunks


def _long_text_chunks(filename: str, sheet: SheetFrame) -> list[str]:
    """Keep a long cell whole and tied to its worksheet row."""
    chunks: list[str] = []
    for index, row in sheet.frame.iterrows():
        row_number = int(index) + 2
        for name, value in row.items():
            text = _full_text(value)
            if len(text) < _LONG_TEXT and "\n" not in text:
                continue
            chunks.append(
                "\n".join(
                    [
                        EXCEL_MARK,
                        f"Workbook: {filename}",
                        f"Worksheet: {sheet.name}",
                        "Document type: excel-long-text",
                        f"Row: {row_number}",
                        f"Column: {name}",
                        "Original text:",
                        text,
                    ]
                )
            )
    return chunks


def _empty_facts() -> dict[str, Any]:
    return {
        "missing_cells": 0,
        "duplicate_rows": 0,
        "long_text_columns": [],
        "duplicate_keys": [],
    }


def _sheet_facts(frame: pd.DataFrame) -> dict[str, Any]:
    if frame.empty:
        return _empty_facts()
    missing_cells = int(sum(frame[name].map(_missing).sum() for name in frame.columns))
    long_text = [
        str(name)
        for name in frame.columns
        if any(len(_full_text(value)) >= _LONG_TEXT or "\n" in _full_text(value) for value in frame[name].tolist())  # noqa: E501
    ]
    duplicate_keys = []
    for name in frame.columns:
        if not _looks_like_key(str(name)):
            continue
        values = [_plain(value) for value in frame[name].tolist() if _present(value)]
        if len(values) != len(set(values)):
            duplicate_keys.append(str(name))
    return {
        "missing_cells": missing_cells,
        "duplicate_rows": int(frame.duplicated().sum()),
        "long_text_columns": long_text,
        "duplicate_keys": duplicate_keys,
    }


def _relationship_notes(book: WorkbookData) -> list[str]:
    from app.documents.excel_intelligence import discover_links

    return [link.label() for link in discover_links(book)]


def _looks_like_key(name: str) -> bool:
    lowered = name.lower()
    return lowered == "id" or lowered.endswith("_id") or lowered.endswith(" id")


def _full_text(value: Any) -> str:
    if not _present(value):
        return ""
    return str(value).strip()


def _record_inline(record: dict[str, Any]) -> list[str]:
    lines = []
    for key, value in record.items():
        lines.append(f"{key}: {_plain(value)}")
    return lines


def _field(chunk: str, label: str) -> str:
    prefix = f"{label}:"
    for line in chunk.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _blob(question: str, prior: list[dict[str, str]] | None) -> str:
    parts = [question]
    for turn in prior or []:
        parts.append(str(turn.get("content", "")))
    return "\n".join(parts)


def _overlap(question: str, chunk: str) -> int:
    words = set(re.findall(r"[a-z0-9]+", question.lower()))
    return sum(1 for word in words if len(word) > 2 and word in chunk.lower())


def _pairs(values: dict[str, Any]) -> str:
    if not values:
        return "none"
    return "; ".join(f"{key}={value}" for key, value in values.items())


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, float) and math.isnan(value):
        return False
    return str(value).strip() != ""


def _missing(value: Any) -> bool:
    return not _present(value)


def _num(value: Any) -> str:
    return format(float(value), ".10g")


def _plain(value: Any) -> str:
    if not _present(value):
        return ""
    if isinstance(value, datetime):
        if value.hour == value.minute == value.second == 0:
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, ".10g")
    return str(value).replace("\n", " ").strip()


def _numbers(series: pd.Series) -> pd.Series | None:
    numeric = pd.to_numeric(series.map(_number_or_none), errors="coerce")
    if int(numeric.notna().sum()) < max(3, int(len(series) * 0.5)):
        return None
    return numeric.dropna()


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not _present(value):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _dates(series: pd.Series) -> pd.Series | None:
    values = [value for value in series.tolist() if isinstance(value, datetime | date)]
    if len(values) < max(3, int(len(series) * 0.5)):
        return None
    parsed = pd.to_datetime(pd.Series(values), errors="coerce").dropna()
    return parsed if not parsed.empty else None


def _identifier(name: str, series: pd.Series) -> bool:
    lowered = name.lower()
    if lowered.endswith("_id") or lowered == "id":
        return True
    populated = [value for value in series.tolist() if _present(value)]
    return len(populated) > 3 and len(set(map(str, populated))) == len(populated)
