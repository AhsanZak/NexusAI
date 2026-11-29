"""Exact row lookup across whatever sheets an uploaded workbook contains."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

from app.documents.excel_book import WorkbookData

_ID = re.compile(r"\b[A-Za-z\u0600-\u06FF]{0,8}-?\d{2,}\b")
_EXISTING_ENGINE = (
    "revenue",
    "gross profit",
    "budget",
    "headcount",
    "reorder",
    "utilization",
    "targets",
    "branch",
    "inventory",
    "procurement",
    "purchase order",
)


@dataclass
class RecordAnswer:
    text: str
    failed: bool = False
    sheets: list[str] = field(default_factory=list)
    rows_read: int = 0
    rows_kept: int = 0


def prefers_existing_calculation(question: str) -> bool:
    """Sales, inventory, and finance questions stay on the calculation engine."""
    lowered = question.lower()
    return any(word in lowered for word in _EXISTING_ENGINE)


def retrieve_records(book: WorkbookData, question: str) -> RecordAnswer | None:
    """Return original rows when the question asks for records rather than a KPI."""
    if prefers_existing_calculation(question):
        return None
    lowered = question.lower()
    if "duplicate" in lowered or "unmatched" in lowered:
        return _duplicates(book)
    if re.search(r"\bno\s+\w+", lowered):
        missing = _missing_related(book, question)
        if missing is not None:
            return missing
    if re.search(r"\b(count|how many)\b", lowered) and re.search(r"\bby\b", lowered):
        counted = _count_by(book, question)
        if counted is not None:
            return counted
    identifiers = _identifiers(question)
    if identifiers and _asks_for_rows(lowered):
        return _by_identifier(book, identifiers, question)
    phrase = _phrase(question)
    if phrase and _asks_for_rows(lowered):
        return _by_phrase(book, phrase)
    if re.search(r"\bhow many\b", lowered) and phrase:
        return _by_phrase(book, phrase)
    return None


def _asks_for_rows(lowered: str) -> bool:
    cues = (
        "record",
        "prescription",
        "patient",
        "customer",
        "show",
        "retrieve",
        "find",
        "diagnos",
        "hearing",
        "lens",
        "eye",
        "appointment",
        "which",
        "list",
        "complete",
    )
    return any(cue in lowered for cue in cues)


def _identifiers(question: str) -> list[str]:
    return list(dict.fromkeys(match.group(0) for match in _ID.finditer(question)))


def _phrase(question: str) -> str | None:
    patterns = (
        r"diagnosed with\s+([^?.\n]+)",
        r"diagnosis of\s+([^?.\n]+)",
        r"prescribed\s+([^?.\n]+)",
        r"with\s+([^?.\n]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, question, re.IGNORECASE)
        if match is None:
            continue
        phrase = re.split(r"\b(?:who|and|that|with no)\b", match.group(1), maxsplit=1)[0]
        phrase = re.sub(r"^(?:a|an|the)\s+", "", phrase.strip(" .,:;-"), flags=re.IGNORECASE)
        if len(phrase) >= 3 and phrase.lower() not in {"a", "the", "their"}:
            return phrase
    return None


def _by_identifier(book: WorkbookData, identifiers: list[str], question: str) -> RecordAnswer:
    keys = {item.casefold() for item in identifiers}
    hits = _matching_rows(book, lambda value: _plain(value).casefold() in keys)
    if not hits:
        shown = ", ".join(identifiers)
        return RecordAnswer(
            text=(
                f"No worksheet row contains {shown}. "
                f"Worksheets in this workbook: {', '.join(book.names())}."
            ),
            failed=True,
            rows_read=_row_count(book),
        )
    lines = [
        f"Complete original rows for {', '.join(identifiers)}.",
        "Every matching cell is included. Long text is not shortened.",
    ]
    if re.search(r"\b(right|left)\b", question.lower()) and re.search(r"\beye\b", question.lower()):
        lines.append(_eye_split(hits))
    lines.extend(_format_hits(hits))
    return RecordAnswer(
        text="\n".join(lines),
        sheets=sorted({hit[0] for hit in hits}),
        rows_read=_row_count(book),
        rows_kept=len(hits),
    )


def _by_phrase(book: WorkbookData, phrase: str) -> RecordAnswer:
    needle = phrase.casefold()
    hits = _matching_rows(book, lambda value: needle in _plain(value).casefold())
    lines = [
        f"Rows whose original text contains {phrase!r}: {len(hits)}.",
        "The count uses every populated worksheet, not retrieved excerpts.",
    ]
    lines.extend(_format_hits(hits[:30]))
    if len(hits) > 30:
        lines.append(f"{len(hits) - 30} further matching rows were omitted from this list.")
    return RecordAnswer(
        text="\n".join(lines),
        failed=False,
        sheets=sorted({hit[0] for hit in hits}),
        rows_read=_row_count(book),
        rows_kept=len(hits),
    )


def _missing_related(book: WorkbookData, question: str) -> RecordAnswer | None:
    match = re.search(r"\bno\s+([a-z][a-z0-9 _-]{2,40})", question.lower())
    if match is None:
        return None
    target = _sheet_for_hint(book, match.group(1))
    phrase = _phrase(question)
    if target is None or phrase is None or target.frame.empty:
        return None
    population = _matching_rows(
        book,
        lambda value: phrase.casefold() in _plain(value).casefold(),
        skip=target.name,
    )
    if not population:
        return None
    shared = _shared_key(book, target.name, [name for name, *_rest in population])
    if shared is None:
        return None
    key_name, other_column = shared
    present = {
        _plain(value).casefold()
        for value in target.frame[key_name].tolist()
        if _plain(value)
    }
    missing: list[str] = []
    seen: set[str] = set()
    for sheet_name, _row_number, record in population:
        if sheet_name == target.name:
            continue
        token = _plain(record.get(other_column))
        folded = token.casefold()
        if token and folded not in present and folded not in seen:
            seen.add(folded)
            missing.append(token)
    lines = [
        f"Records matching {phrase!r} with no row on {target.name}: {len(missing)}.",
        "The comparison uses the shared identifier and the original cell values.",
    ]
    if missing:
        lines.append("Missing identifiers: " + ", ".join(missing) + ".")
    else:
        lines.append("Every matching identifier has a related row.")
    return RecordAnswer(
        text="\n".join(lines),
        sheets=[target.name],
        rows_read=_row_count(book),
        rows_kept=len(missing),
    )


def _count_by(book: WorkbookData, question: str) -> RecordAnswer | None:
    match = re.search(r"\bby\b\s+(.+)$", question.lower())
    if match is None:
        return None
    requested = [
        item.strip(" .")
        for item in re.split(r",| and ", match.group(1))
        if item.strip(" .")
    ]
    sheet, columns = _sheet_for_fields(book, requested)
    if sheet is None or not columns:
        return None
    frame = sheet.frame.copy()
    labels: list[str] = []
    for name in columns:
        if "age" in name.lower() and "group" in question.lower():
            frame[name] = frame[name].map(_age_band)
        labels.append(name)
    grouped = frame.groupby(labels, dropna=False).size().reset_index(name="rows")
    lines = [
        f"Counts from {sheet.name} by {', '.join(labels)}.",
        f"Source rows: {len(frame)}.",
    ]
    for record in grouped.to_dict(orient="records"):
        shown = ", ".join(f"{key}={_plain(record[key]) or 'missing'}" for key in labels)
        lines.append(f"{shown}: {int(record['rows'])}")
    return RecordAnswer(
        text="\n".join(lines),
        sheets=[sheet.name],
        rows_read=len(frame),
        rows_kept=len(frame),
    )


def _duplicates(book: WorkbookData) -> RecordAnswer:
    lines = ["Duplicate identifiers and unmatched keys, using the original values."]
    duplicates = 0
    for sheet in book.sheets:
        if sheet.frame.empty:
            continue
        for name in sheet.frame.columns:
            if not _id_name(str(name)):
                continue
            values = [_plain(value) for value in sheet.frame[name].tolist() if _plain(value)]
            repeated = sorted({item for item in values if values.count(item) > 1})
            if repeated:
                duplicates += len(repeated)
                lines.append(
                    f"{sheet.name}.{name} repeats: " + ", ".join(repeated[:20]) + "."
                )
    lines.extend(_unmatched(book))
    return RecordAnswer(text="\n".join(lines), rows_read=_row_count(book), rows_kept=duplicates)


def _unmatched(book: WorkbookData) -> list[str]:
    notes: list[str] = []
    sheets = [sheet for sheet in book.sheets if not sheet.frame.empty]
    for left in sheets:
        for right in sheets:
            if left.name == right.name:
                continue
            shared = _shared_key_frames(left.frame, right.frame)
            if shared is None:
                continue
            left_name, right_name = shared
            left_values = {_plain(value) for value in left.frame[left_name].tolist() if _plain(value)}  # noqa: E501
            right_values = {_plain(value) for value in right.frame[right_name].tolist() if _plain(value)}  # noqa: E501
            missing = sorted(right_values - left_values)
            if missing:
                notes.append(
                    f"{right.name}.{right_name} has no match in {left.name}.{left_name}: "
                    + ", ".join(missing[:20])
                    + "."
                )
    return notes


def _matching_rows(
    book: WorkbookData,
    predicate: Any,
    skip: str | None = None,
) -> list[tuple[str, int, dict[str, Any]]]:
    hits: list[tuple[str, int, dict[str, Any]]] = []
    for sheet in book.sheets:
        if sheet.error or sheet.frame.empty or sheet.name == skip:
            continue
        for index, row in sheet.frame.iterrows():
            record = {str(key): value for key, value in row.to_dict().items()}
            if any(predicate(value) for value in record.values()):
                hits.append((sheet.name, int(index) + 2, record))
    return hits


def _format_hits(hits: list[tuple[str, int, dict[str, Any]]]) -> list[str]:
    lines: list[str] = []
    for sheet_name, row_number, record in hits:
        lines.append(f"Worksheet {sheet_name}, row {row_number}")
        for key, value in record.items():
            text = _original(value)
            if text:
                lines.append(f"{key}: {text}")
    return lines


def _eye_split(hits: list[tuple[str, int, dict[str, Any]]]) -> str:
    lines = ["Right-eye and left-eye columns are listed separately."]
    for sheet_name, row_number, record in hits:
        right = [(str(key), _original(value)) for key, value in record.items() if "right" in str(key).lower()]  # noqa: E501
        left = [(str(key), _original(value)) for key, value in record.items() if "left" in str(key).lower()]  # noqa: E501
        if not right and not left:
            continue
        lines.append(f"{sheet_name} row {row_number}")
        lines.append("Right eye: " + ", ".join(f"{key}={value}" for key, value in right))
        lines.append("Left eye: " + ", ".join(f"{key}={value}" for key, value in left))
    return "\n".join(lines)


def _sheet_for_hint(book: WorkbookData, hint: str):
    words = [word for word in re.findall(r"[a-z0-9]+", hint) if len(word) > 2]
    best = None
    best_score = 0
    for sheet in book.sheets:
        if sheet.frame.empty:
            continue
        label = sheet.name.lower().replace("_", " ")
        score = sum(1 for word in words if word in label)
        if score > best_score:
            best = sheet
            best_score = score
    return best


def _sheet_for_fields(book: WorkbookData, requested: list[str]):
    best_sheet = None
    best_columns: list[str] = []
    for sheet in book.sheets:
        if sheet.frame.empty:
            continue
        found: list[str] = []
        for phrase in requested:
            column = _column_for_phrase(sheet.frame, phrase)
            if column and column not in found:
                found.append(column)
        if len(found) > len(best_columns):
            best_sheet = sheet
            best_columns = found
    return best_sheet, best_columns


def _column_for_phrase(frame: pd.DataFrame, phrase: str) -> str | None:
    words = [word for word in re.findall(r"[a-z0-9]+", phrase.lower()) if len(word) > 2]
    if "age" in phrase and "group" in phrase:
        words = ["age"]
    for name in frame.columns:
        label = str(name).lower().replace("_", " ")
        if any(word in label for word in words):
            return str(name)
    return None


def _shared_key(
    book: WorkbookData,
    target_name: str,
    source_names: list[str],
) -> tuple[str, str] | None:
    target = book.frame(target_name)
    if target is None:
        return None
    for name in source_names:
        frame = book.frame(name)
        if frame is None:
            continue
        shared = _shared_key_frames(frame, target)
        if shared is not None:
            return shared[1], shared[0]
    return None


def _shared_key_frames(left: pd.DataFrame, right: pd.DataFrame) -> tuple[str, str] | None:
    for left_name in left.columns:
        for right_name in right.columns:
            if str(left_name).lower() != str(right_name).lower():
                continue
            if not _id_name(str(left_name)):
                continue
            left_values = {_plain(value).casefold() for value in left[left_name].tolist() if _plain(value)}  # noqa: E501
            right_values = {_plain(value).casefold() for value in right[right_name].tolist() if _plain(value)}  # noqa: E501
            if not left_values or not right_values:
                continue
            overlap = left_values & right_values
            smaller = min(len(left_values), len(right_values))
            if len(overlap) / smaller >= 0.3:
                return str(left_name), str(right_name)
    return None


def _id_name(name: str) -> bool:
    lowered = name.lower()
    return lowered == "id" or lowered.endswith("_id") or lowered.endswith(" id")


def _age_band(value: Any) -> str:
    number = pd.to_numeric(value, errors="coerce")
    if pd.isna(number):
        return "missing"
    if float(number) < 18:
        return "0-17"
    if float(number) < 40:
        return "18-39"
    if float(number) < 65:
        return "40-64"
    return "65+"


def _row_count(book: WorkbookData) -> int:
    return sum(len(sheet.frame) for sheet in book.sheets if sheet.error is None)


def _plain(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip()


def _original(value: Any) -> str:
    """Keep the cell text, including line breaks inside a long note."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()
