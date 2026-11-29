"""Build a workbook manifest and validate relationships from the stored sheets.

Shared column names are not joins. A link is approved only when the values match
and the target key is unique, so a many-to-many column such as Branch cannot be
used as the representative join.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

from app.documents.excel_book import WorkbookData, _present

_KEY_SUFFIXES = ("_id", " id", "code", "key")


@dataclass
class Relationship:
    source_sheet: str
    source_column: str
    target_sheet: str
    target_column: str
    relationship_type: str
    source_unique: bool
    target_unique: bool
    matched_count: int
    unmatched_source: int
    unmatched_target: int
    confidence: float
    validation_status: str
    approved: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def label(self) -> str:
        pair = (
            f"{self.source_sheet}.{self.source_column} = "
            f"{self.target_sheet}.{self.target_column}"
        )
        if self.approved:
            return pair
        kind = self.relationship_type.replace("_", "-")
        return (
            f"{self.source_sheet}.{self.source_column} and "
            f"{self.target_sheet}.{self.target_column} share values but the "
            f"relationship is {kind} and is not approved."
        )


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_manifest(book: WorkbookData, data: bytes) -> dict[str, Any]:
    """Profile every worksheet and every column. Nothing is cut to a fixed width."""
    formulas = _formula_notes(book.filename, data)
    sheets = []
    for sheet in book.sheets:
        frame = sheet.frame
        columns = []
        anomalies_dates: list[str] = []
        anomalies_numbers: list[str] = []
        if sheet.error is None:
            for position, name in enumerate(frame.columns, start=1):
                series = frame[name]
                profile = _column_profile(str(name), series, position, len(frame))
                columns.append(profile)
                if profile["date_anomalies"]:
                    anomalies_dates.append(f"{name}: {profile['date_anomalies']} unparsed")
                if profile["numeric_anomalies"]:
                    anomalies_numbers.append(f"{name}: {profile['numeric_anomalies']} non-numeric")
        sheets.append(
            {
                "name": sheet.name,
                "visibility": sheet.state,
                "error": sheet.error,
                "rows": 0 if frame is None else int(len(frame)),
                "columns": columns,
                "duplicate_rows": 0 if sheet.error or frame is None else int(frame.duplicated().sum()),  # noqa: E501
                "date_anomalies": anomalies_dates,
                "numeric_anomalies": anomalies_numbers,
                "formulas": formulas.get(sheet.name, {"count": 0, "examples": []}),
                "provenance": {
                    "worksheet": sheet.name,
                    "header_row": 1,
                    "first_data_row": 2,
                    "row_count": 0 if frame is None else int(len(frame)),
                },
            }
        )
    return {
        "filename": book.filename,
        "file_hash": file_hash(data),
        "sheet_count": len(book.sheets),
        "row_count": sum(item["rows"] for item in sheets),
        "sheets": sheets,
    }


def discover_links(book: WorkbookData) -> list[Relationship]:
    """Validate every candidate key against the cell values and record its cardinality."""
    sheets = [sheet for sheet in book.sheets if sheet.error is None and not sheet.frame.empty]
    found: list[Relationship] = []
    for index, left in enumerate(sheets):
        for right in sheets[index + 1 :]:
            for left_name in left.frame.columns:
                for right_name in right.frame.columns:
                    if not _should_compare(str(left_name), str(right_name)):
                        continue
                    link = _link(left.name, left.frame, str(left_name), right.name, right.frame, str(right_name))  # noqa: E501
                    if link is not None:
                        found.append(link)
    return _dedupe(found)


def dictionary_rules(book: WorkbookData) -> list[dict[str, str]]:
    """Read a dictionary sheet as proposed rules. A person must confirm them."""
    rules: list[dict[str, str]] = []
    for sheet in book.sheets:
        frame = sheet.frame
        if sheet.error or frame.empty:
            continue
        note_column = _named(frame, ("rule", "note", "description"))
        field_column = _named(frame, ("field", "key", "column"))
        owner_column = _named(frame, ("sheet", "worksheet", "table"))
        if note_column is None or field_column is None:
            continue
        for record in frame.to_dict(orient="records"):
            statement = str(record.get(note_column) or "").strip()
            field_name = str(record.get(field_column) or "").strip()
            if not statement or not field_name:
                continue
            owner = str(record.get(owner_column) or "").strip() if owner_column else ""
            rules.append(
                {
                    "sheet": owner or _owner_from_field(book, field_name) or sheet.name,
                    "column_name": field_name,
                    "statement": statement,
                    "source": "dictionary",
                    "confirmation_status": "proposed",
                }
            )
    return rules


def compare_manifests(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Describe schema and row-count changes between two immutable versions."""
    old = {item["name"]: item for item in previous.get("sheets", [])}
    new = {item["name"]: item for item in current.get("sheets", [])}
    changes: list[str] = []
    for name in sorted(set(new) - set(old)):
        changes.append(f"Added worksheet {name}.")
    for name in sorted(set(old) - set(new)):
        changes.append(f"Removed worksheet {name}.")
    for name in sorted(set(old) & set(new)):
        old_columns = [column["name"] for column in old[name].get("columns", [])]
        new_columns = [column["name"] for column in new[name].get("columns", [])]
        for column in new_columns:
            if column not in old_columns:
                changes.append(f"Added {name}.{column}.")
        for column in old_columns:
            if column not in new_columns:
                changes.append(f"Removed {name}.{column}.")
        if old_columns != new_columns and set(old_columns) == set(new_columns):
            changes.append(f"Reordered columns on {name}.")
        old_rows = int(old[name].get("rows") or 0)
        new_rows = int(new[name].get("rows") or 0)
        if old_rows != new_rows:
            changes.append(f"{name} row count changed from {old_rows} to {new_rows}.")
    same_hash = previous.get("file_hash") == current.get("file_hash")
    return {"unchanged": same_hash and not changes, "changes": changes}


def _column_profile(name: str, series: pd.Series, position: int, rows: int) -> dict[str, Any]:
    present = [value for value in series.tolist() if _present(value)]
    unique = {_token(value) for value in present}
    kind = _kind(series, present)
    dates = _parsed_dates(series) if kind == "date" else None
    numbers = pd.to_numeric(series, errors="coerce") if kind == "number" else None
    missing = rows - len(present)
    date_anomalies = 0
    if dates is not None:
        date_anomalies = len(present) - int(dates.notna().sum())
    numeric_anomalies = 0
    if numbers is not None:
        numeric_anomalies = len(present) - int(numbers.notna().sum())
    looks_key = _looks_like_key(name)
    unique_values = len(unique) == len(present) and len(present) == rows and rows > 0
    return {
        "name": name,
        "position": position,
        "dtype": kind,
        "missing": missing,
        "unique": len(unique),
        "primary_key": bool(unique_values and (looks_key or kind == "text")),
        "duplicate_identifier": bool(looks_key and len(unique) < len(present)),
        "date_anomalies": date_anomalies,
        "numeric_anomalies": numeric_anomalies,
        "samples": [_token(value) for value in present[:3]],
    }


def _link(
    left_sheet: str,
    left_frame: pd.DataFrame,
    left_name: str,
    right_sheet: str,
    right_frame: pd.DataFrame,
    right_name: str,
) -> Relationship | None:
    left_values = {_token(value) for value in left_frame[left_name].tolist() if _present(value)}
    right_values = {_token(value) for value in right_frame[right_name].tolist() if _present(value)}
    if not left_values or not right_values:
        return None
    overlap = left_values & right_values
    smaller = min(len(left_values), len(right_values))
    ratio = len(overlap) / smaller
    if ratio < 0.5:
        return None
    left_present = sum(1 for value in left_frame[left_name].tolist() if _present(value))
    right_present = sum(1 for value in right_frame[right_name].tolist() if _present(value))
    left_unique = len(left_values) == left_present
    right_unique = len(right_values) == right_present
    if left_unique and not right_unique:
        source = (right_sheet, right_name, right_values, False, right_present)
        target = (left_sheet, left_name, left_values, True, left_present)
    else:
        source = (left_sheet, left_name, left_values, left_unique, left_present)
        target = (right_sheet, right_name, right_values, right_unique, right_present)
    if source[3] and target[3]:
        kind = "one_to_one"
    elif target[3] and not source[3]:
        kind = "many_to_one"
    else:
        kind = "many_to_many"
    matched = len(source[2] & target[2])
    named_key = _looks_like_key(str(source[1])) or _looks_like_key(str(target[1]))
    approved = (
        kind in {"many_to_one", "one_to_one"} and bool(target[3]) and ratio >= 0.5 and named_key
    )
    confidence = round(min(0.99, ratio * (1.0 if approved else 0.4)), 2)
    return Relationship(
        source_sheet=source[0],
        source_column=source[1],
        target_sheet=target[0],
        target_column=target[1],
        relationship_type=kind,
        source_unique=bool(source[3]),
        target_unique=bool(target[3]),
        matched_count=matched,
        unmatched_source=len(source[2] - target[2]),
        unmatched_target=len(target[2] - source[2]),
        confidence=confidence,
        validation_status="validated" if ratio >= 0.5 else "rejected",
        approved=approved,
    )


def _should_compare(left: str, right: str) -> bool:
    """Compare equal names, and differently named columns only when both are identifiers."""
    if left.casefold() == right.casefold():
        return True
    return _looks_like_key(left) and _looks_like_key(right)


def _looks_like_key(name: str) -> bool:
    lowered = name.casefold().replace("-", "_")
    return lowered == "id" or any(lowered.endswith(suffix) for suffix in _KEY_SUFFIXES)


def _dedupe(links: list[Relationship]) -> list[Relationship]:
    seen: set[tuple[str, str, str, str]] = set()
    kept: list[Relationship] = []
    for link in sorted(links, key=lambda item: (not item.approved, -item.confidence)):
        key = tuple(sorted((
            f"{link.source_sheet}.{link.source_column}",
            f"{link.target_sheet}.{link.target_column}",
        )))
        if key in seen:
            continue
        seen.add(key)
        kept.append(link)
    return kept


def _formula_notes(filename: str, data: bytes) -> dict[str, dict[str, Any]]:
    if not filename.lower().endswith(".xlsx"):
        return {}
    from openpyxl import load_workbook  # type: ignore[import-untyped]

    notes: dict[str, dict[str, Any]] = {}
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except Exception:
        return {}
    try:
        for name in workbook.sheetnames:
            count = 0
            examples: list[str] = []
            for row in workbook[name].iter_rows(values_only=True):
                for value in row:
                    if isinstance(value, str) and value.startswith("="):
                        count += 1
                        if len(examples) < 3:
                            examples.append(value[:120])
            notes[name] = {"count": count, "examples": examples}
    finally:
        workbook.close()
    return notes


def _kind(series: pd.Series, present: list[Any]) -> str:
    if not present:
        return "empty"
    if _could_be_dates(series) and _date_ratio(series) >= 0.6:
        return "date"
    numbers = pd.to_numeric(series, errors="coerce")
    if float(numbers.notna().sum()) / max(len(present), 1) >= 0.8:
        return "number"
    return "text"


def _could_be_dates(series: pd.Series) -> bool:
    sample = next((value for value in series.tolist() if _present(value)), None)
    if isinstance(sample, date | datetime):
        return True
    text = str(sample or "")
    has_mark = "-" in text or "/" in text
    return has_mark and any(character.isdigit() for character in text)


def _date_ratio(series: pd.Series) -> float:
    parsed = _parsed_dates(series)
    present = sum(1 for value in series.tolist() if _present(value))
    if present == 0 or parsed is None:
        return 0.0
    return float(parsed.notna().sum()) / present


def _parsed_dates(series: pd.Series) -> pd.Series | None:
    if series.empty:
        return None
    parsed = pd.to_datetime(series, errors="coerce")
    if float(parsed.notna().mean()) < 0.5:
        parsed = parsed.fillna(pd.to_datetime(series, errors="coerce", dayfirst=True))
    return parsed


def _token(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat() if value.hour == value.minute == value.second == 0 else value.isoformat()  # noqa: E501
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _named(frame: pd.DataFrame, needles: tuple[str, ...]) -> str | None:
    for column in frame.columns:
        lowered = str(column).casefold()
        if any(needle in lowered for needle in needles):
            return str(column)
    return None


def _owner_from_field(book: WorkbookData, field_name: str) -> str:
    token = field_name.casefold()
    for sheet in book.sheets:
        if sheet.error:
            continue
        for column in sheet.frame.columns:
            if str(column).casefold() == token:
                return sheet.name
    return ""
