"""Supplementary document profile. The uploaded file remains the source of truth."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

from app.documents.excel_book import read_workbook
from app.documents.excel_intelligence import (
    build_manifest,
    dictionary_rules,
    discover_links,
    file_hash,
)

PROFILE_FORMAT = 1
_CONTEXT_LIMIT = 3500
_CURRENCIES = {
    "SAR",
    "USD",
    "EUR",
    "GBP",
    "AED",
    "QAR",
    "KWD",
    "BHD",
    "OMR",
    "EGP",
    "INR",
    "JPY",
    "CNY",
}


def build_profile(
    *,
    document_id: str,
    filename: str,
    media_type: str,
    data: bytes,
    extracted_text: str,
    uploaded_at: str | None,
    structure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect structure from the file. Meanings stay empty unless the file states them."""
    kind = _kind(filename)
    profile: dict[str, Any] = {
        "profile_format": PROFILE_FORMAT,
        "version": 1,
        "status": "ready",
        "generated_at": datetime.now(UTC).isoformat(),
        "file_hash": file_hash(data),
        "source_of_truth": "original_document",
        "semantic_status": "deterministic",
        "metadata": _metadata(
            document_id, filename, media_type, data, extracted_text, uploaded_at, kind
        ),
        "structure": {},
        "schema": [],
        "business_context": _empty_context(),
        "relationships": [],
        "statistics": {
            "descriptive_only": True,
            "not_authoritative_for_questions": True,
        },
        "corrections": [],
        "orphaned_corrections": [],
    }
    if kind == "excel":
        _excel(profile, filename, data)
    elif kind == "csv":
        _csv(profile, filename, data)
    elif kind == "pdf":
        _pdf(profile, data, extracted_text, structure)
    elif kind == "docx":
        _docx(profile, data, extracted_text)
    elif kind == "image":
        _image(profile, filename, extracted_text)
    else:
        _text(profile, extracted_text)
    profile["metadata"]["total_tables"] = len(profile["schema"])
    profile["metadata"]["total_records"] = sum(
        int(section.get("records") or 0) for section in profile["schema"]
    )
    profile["metadata"]["total_columns"] = sum(
        len(section.get("fields") or []) for section in profile["schema"]
    )
    return profile


def select_profile_context(profile: dict[str, Any], question: str) -> str:
    """Return the profile sections named by the question, without cached totals."""
    if profile.get("status") != "ready":
        return ""
    lowered = question.lower()
    lines = [
        "Document intelligence profile, supplementary only.",
        "Do not answer a count, total, average, or comparison from this profile.",
        "Use the original document or the completed calculation for every figure.",
    ]
    metadata = profile.get("metadata") or {}
    lines.append(
        "Overview: "
        f"type={metadata.get('file_type')}, "
        f"worksheets={metadata.get('total_worksheets')}, "
        f"tables={metadata.get('total_tables')}, "
        f"records={metadata.get('total_records')}."
    )
    purpose = (profile.get("business_context") or {}).get("purpose")
    if isinstance(purpose, dict) and purpose.get("text"):
        lines.append(f"Stated purpose ({purpose.get('provenance')}): {purpose.get('text')}")
    matched_sections: list[dict[str, Any]] = []
    for section in profile.get("schema") or []:
        if _mentioned(lowered, str(section.get("name") or "")):
            matched_sections.append(section)
            continue
        if any(_mentioned(lowered, str(field.get("name") or "")) for field in section.get("fields") or []):  # noqa: E501
            matched_sections.append(section)
    if not matched_sections:
        names = [str(section.get("name")) for section in profile.get("schema") or []]
        if names:
            lines.append("Sections: " + ", ".join(names) + ".")
        return _clip(lines)
    for section in matched_sections:
        lines.append(
            f"Section {section.get('name')}: records={section.get('records')}, "
            f"visibility={section.get('visibility')}."
        )
        for field in section.get("fields") or []:
            if not (
                _mentioned(lowered, str(section.get("name") or ""))
                or _mentioned(lowered, str(field.get("name") or ""))
            ):
                continue
            lines.append(_field_line(section, field))
        for rule in (profile.get("business_context") or {}).get("rules") or []:
            if rule.get("section") == section.get("name"):
                lines.append(
                    f"Rule {rule.get('section')}.{rule.get('field')} "
                    f"({rule.get('provenance')}, {rule.get('confirmation_status')}): "
                    f"{rule.get('statement')}"
                )
    for link in profile.get("relationships") or []:
        named = any(
            _mentioned(lowered, str(link.get(key) or ""))
            for key in ("source_sheet", "target_sheet", "source_column", "target_column")
        )
        if not named:
            continue
        lines.append(
            "Relationship "
            f"{link.get('source_sheet')}.{link.get('source_column')} -> "
            f"{link.get('target_sheet')}.{link.get('target_column')}: "
            f"cardinality={link.get('relationship_type')}, class={link.get('safety')}, "
            f"safe_row_join={link.get('safe_row_join')}."
        )
    return _clip(lines)


def apply_corrections(profile: dict[str, Any], corrections: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep a confirmed description only while its source field still exists."""
    kept: list[dict[str, Any]] = []
    orphaned: list[dict[str, Any]] = []
    for item in corrections:
        field = _find_field(profile, str(item.get("section") or ""), str(item.get("field") or ""))
        if field is None or not str(item.get("description") or "").strip():
            orphaned.append(item)
            continue
        field["description"] = str(item["description"]).strip()
        field["human_name"] = str(item.get("human_name") or field.get("human_name"))
        field["provenance"] = "manually_confirmed"
        field["confidence"] = "confirmed"
        field["uncertain"] = False
        kept.append(
            {
                "section": item.get("section"),
                "field": item.get("field"),
                "description": field["description"],
                "human_name": field["human_name"],
                "provenance": "manually_confirmed",
            }
        )
    profile["corrections"] = kept
    profile["orphaned_corrections"] = orphaned
    return profile


def validate_inference(profile: dict[str, Any], suggested: list[dict[str, Any]]) -> dict[str, Any]:
    """Accept an inferred description only for a real field that the source did not define."""
    accepted = 0
    for item in suggested:
        field = _find_field(profile, str(item.get("section") or ""), str(item.get("field") or ""))
        if field is None:
            continue
        if field.get("provenance") in {"extracted", "manually_confirmed"}:
            continue
        text = str(item.get("description") or "").strip()
        if not text:
            continue
        field["description"] = text
        field["provenance"] = "inferred"
        field["confidence"] = "low"
        field["uncertain"] = bool(item.get("uncertain", True))
        accepted += 1
    profile["semantic_status"] = "inferred" if accepted else profile.get("semantic_status")
    return profile


def profile_path(folder: Path, storage_name: str) -> Path:
    return folder / f"{Path(storage_name).name}.intelligence.json"


def read_profile(folder: Path, storage_name: str, data: bytes | None) -> dict[str, Any] | None:
    """Ignore a profile whose hash does not match the current file bytes."""
    path = profile_path(folder, storage_name)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict) or loaded.get("status") != "ready":
        return None
    if data is not None and loaded.get("file_hash") != hashlib.sha256(data).hexdigest():
        return None
    return loaded


def write_profile(folder: Path, storage_name: str, profile: dict[str, Any]) -> None:
    profile_path(folder, storage_name).write_text(
        json.dumps(profile, ensure_ascii=False, default=_json),
        encoding="utf-8",
    )


def suggestions_from_text(text: str) -> list[dict[str, Any]]:
    """Read a JSON array from a model reply. Anything else is ignored."""
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        loaded = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, dict)]


def failed_profile(document_id: str, filename: str, exc: Exception) -> dict[str, Any]:
    return {
        "profile_format": PROFILE_FORMAT,
        "version": 1,
        "status": "failed",
        "generated_at": datetime.now(UTC).isoformat(),
        "file_hash": None,
        "source_of_truth": "original_document",
        "metadata": {"document_id": document_id, "filename": filename},
        "error": type(exc).__name__,
        "schema": [],
        "relationships": [],
        "corrections": [],
    }


def _excel(profile: dict[str, Any], filename: str, data: bytes) -> None:
    book = read_workbook(filename, data)
    manifest = build_manifest(book, data)
    rules = dictionary_rules(book)
    by_field = {(rule["sheet"], rule["column_name"]): rule["statement"] for rule in rules}
    sections = []
    missing: list[dict[str, Any]] = []
    ranges: list[dict[str, Any]] = []
    for sheet, manifest_sheet in zip(book.sheets, manifest["sheets"], strict=True):
        frame = sheet.frame
        fields = []
        columns = manifest_sheet.get("columns") or []
        for column in columns:
            statement = by_field.get((sheet.name, column["name"]))
            field = _field(sheet.name, column, statement, "worksheet")
            fields.append(field)
            if column.get("missing"):
                missing.append(
                    {"section": sheet.name, "field": column["name"], "missing": column["missing"]}
                )
            span = _range(frame, column["name"], column["dtype"])
            if span:
                ranges.append({"section": sheet.name, "field": column["name"], **span})
        empty_columns = _empty_columns(frame) if sheet.error is None else []
        sections.append(
            {
                "name": sheet.name,
                "kind": "worksheet",
                "visibility": sheet.state,
                "header_row": 1,
                "records": manifest_sheet.get("rows"),
                "empty_rows": _empty_rows(frame) if sheet.error is None else None,
                "empty_columns": empty_columns,
                "duplicate_records": manifest_sheet.get("duplicate_rows"),
                "formulas": manifest_sheet.get("formulas"),
                "fields": fields,
                "anomalies": {
                    "dates": manifest_sheet.get("date_anomalies") or [],
                    "numbers": manifest_sheet.get("numeric_anomalies") or [],
                },
            }
        )
    profile["structure"] = {
        "worksheets": [
            {"name": item["name"], "visibility": item["visibility"], "records": item["records"]}
            for item in sections
        ]
    }
    profile["schema"] = sections
    profile["metadata"]["total_worksheets"] = len(sections)
    profile["metadata"]["document_title"] = _workbook_title(data)
    profile["relationships"] = [_relationship(link.as_dict()) for link in discover_links(book)]
    profile["business_context"] = _context_from_rules(rules, _stated_purpose(book))
    profile["statistics"] = {
        "descriptive_only": True,
        "not_authoritative_for_questions": True,
        "records": manifest.get("row_count"),
        "missing_by_field": missing,
        "ranges": ranges,
        "empty_worksheets": [item["name"] for item in sections if not item["records"]],
    }


def _csv(profile: dict[str, Any], filename: str, data: bytes) -> None:
    decoded = data.decode("utf-8", errors="replace")
    rows = list(csv.reader(io.StringIO(decoded)))
    if not rows:
        profile["schema"] = []
        return
    header = [cell or f"column_{index + 1}" for index, cell in enumerate(rows[0])]
    body = rows[1:]
    frame = pd.DataFrame(body, columns=header)
    fields = []
    for position, name in enumerate(header, start=1):
        present = [value for value in frame[name].tolist() if str(value).strip()]
        column = {
            "name": name,
            "position": position,
            "dtype": "number" if _mostly_number(present) else "text",
            "missing": len(frame) - len(present),
            "unique": len(set(present)),
            "primary_key": False,
            "duplicate_identifier": False,
            "samples": present[:3],
        }
        fields.append(_field(filename, column, None, "table"))
    profile["structure"] = {"headers": header, "records": len(body)}
    profile["schema"] = [
        {"name": Path(filename).stem, "kind": "table", "records": len(body), "fields": fields}
    ]
    profile["metadata"]["total_worksheets"] = None


def _pdf(
    profile: dict[str, Any], data: bytes, text: str, structure: dict[str, Any] | None = None
) -> None:
    pages = re.findall(r"^## Page (\d+)", text, flags=re.MULTILINE)
    headings = [
        line.strip("# ").strip()
        for line in text.splitlines()
        if line.startswith("#") and not line.startswith("## Page ")
    ]
    profile["metadata"]["total_pages"] = len(pages) or _pdf_page_count(data)
    profile["metadata"]["total_figures"] = None
    profile["structure"] = {
        "pages": profile["metadata"]["total_pages"],
        "headings": headings,
        "page_text_status": (
            [_page_status(page) for page in structure["pages"]]
            if structure is not None
            else [f"Page {number}: extracted" for number in pages]
        ),
    }
    profile["schema"] = _tables_from_markdown(text)


def _page_status(page: dict[str, Any]) -> str:
    number = page["page"]
    if page["status"] == "pending":
        return f"Page {number}: scanned, text not recognised yet"
    if page["status"] == "failed":
        return f"Page {number}: not read ({page.get('error') or 'unknown error'})"
    source = "recognised from the scan" if page["route"] == "ocr" else "extracted"
    return f"Page {number}: {source}"


def _docx(profile: dict[str, Any], data: bytes, text: str) -> None:
    headings: list[dict[str, str]] = []
    images = None
    try:
        from docx import Document

        document = Document(io.BytesIO(data))
        for paragraph in document.paragraphs:
            style = str(getattr(paragraph.style, "name", "") or "")
            if style.lower().startswith("heading") and paragraph.text.strip():
                headings.append({"level": style, "text": paragraph.text.strip()})
        images = len(document.inline_shapes)
    except Exception:
        headings = []
        images = None
    profile["metadata"]["total_figures"] = images
    profile["structure"] = {"headings": headings, "paragraphs": len([line for line in text.splitlines() if line.strip()])}  # noqa: E501
    profile["schema"] = _tables_from_markdown(text)


def _image(profile: dict[str, Any], filename: str, text: str) -> None:
    profile["metadata"]["total_figures"] = 1
    profile["metadata"]["total_pages"] = None
    profile["structure"] = {
        "figures": [{"name": filename, "words_read": bool(text.strip())}],
        "captions": None,
    }
    profile["schema"] = []


def _text(profile: dict[str, Any], text: str) -> None:
    headings = [line.strip("# ").strip() for line in text.splitlines() if line.startswith("#")]
    profile["structure"] = {"headings": headings, "characters": len(text)}
    profile["schema"] = _tables_from_markdown(text)


def _field(section: str, column: dict[str, Any], statement: str | None, source_kind: str) -> dict[str, Any]:  # noqa: E501
    name = str(column["name"])
    unit = _unit(name)
    if statement:
        provenance = "extracted"
        confidence = "stated"
        uncertain = False
        description: str | None = statement
    else:
        provenance = "unavailable"
        confidence = "unavailable"
        uncertain = True
        description = None
    return {
        "name": name,
        "human_name": name.replace("_", " ").strip(),
        "description": description,
        "data_type": column.get("dtype"),
        "unit": unit,
        "currency": unit if unit in _CURRENCIES else None,
        "role": _role(column),
        "examples": column.get("samples") or [],
        "missing_values": column.get("missing"),
        "source": {"kind": source_kind, "section": section, "header_row": 1, "column": name},
        "provenance": provenance,
        "confidence": confidence,
        "uncertain": uncertain,
        "unit_provenance": "inferred" if unit else "unavailable",
    }


def _relationship(link: dict[str, Any]) -> dict[str, Any]:
    kind = str(link.get("relationship_type") or "")
    if link.get("approved") and kind in {"many_to_one", "one_to_one"}:
        safety = "direct"
    elif kind == "many_to_many":
        safety = "unverified"
    else:
        safety = "requires_validation"
    return {**link, "safety": safety, "safe_row_join": safety == "direct"}


def _context_from_rules(rules: list[dict[str, str]], purpose: str | None) -> dict[str, Any]:
    context = _empty_context()
    if purpose:
        context["purpose"] = {"text": purpose, "provenance": "extracted", "uncertain": False}
    context["rules"] = [
        {
            "section": rule["sheet"],
            "field": rule["column_name"],
            "statement": rule["statement"],
            "provenance": "extracted",
            "confirmation_status": "proposed",
        }
        for rule in rules
    ]
    return context


def _stated_purpose(book: Any) -> str | None:
    for sheet in book.sheets:
        frame = sheet.frame
        if sheet.error or frame is None or len(frame) > 20:
            continue
        column = next(
            (
                name
                for name in frame.columns
                if any(token in str(name).lower() for token in ("purpose", "description", "overview"))  # noqa: E501
            ),
            None,
        )
        if column is None:
            continue
        text = " ".join(str(value).strip() for value in frame[column].tolist() if str(value).strip())  # noqa: E501
        if text:
            return text[:500]
    return None


def _role(column: dict[str, Any]) -> str:
    if column.get("primary_key") or _identifier_name(str(column.get("name") or "")):
        return "identifier"
    kind = column.get("dtype")
    if kind == "date":
        return "date"
    if kind == "number":
        return "measure"
    unique = int(column.get("unique") or 0)
    if unique and unique <= 30:
        return "dimension"
    return "descriptive"


def _unit(name: str) -> str | None:
    token = name.rsplit("_", 1)[-1].upper()
    if token in _CURRENCIES:
        return token
    lowered = name.lower()
    if "percent" in lowered or lowered.endswith("_pct"):
        return "percent"
    return None


def _identifier_name(name: str) -> bool:
    lowered = name.casefold().replace("-", "_")
    return lowered == "id" or lowered.endswith("_id") or lowered.endswith("_code") or lowered.endswith("_key")  # noqa: E501


def _range(frame: pd.DataFrame, name: str, kind: str) -> dict[str, Any] | None:
    if name not in frame.columns:
        return None
    if kind == "date":
        parsed = pd.to_datetime(frame[name], errors="coerce")
        known = parsed.dropna()
        if known.empty:
            return None
        return {"kind": "date", "minimum": str(known.min().date()), "maximum": str(known.max().date())}  # noqa: E501
    if kind == "number":
        numbers = pd.to_numeric(frame[name], errors="coerce").dropna()
        if numbers.empty:
            return None
        return {"kind": "number", "minimum": float(numbers.min()), "maximum": float(numbers.max())}
    return None


def _empty_rows(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 0
    blank = frame.map(_blank_cell)
    return int(blank.all(axis=1).sum())


def _empty_columns(frame: pd.DataFrame) -> list[str]:
    if frame.empty:
        return [str(name) for name in frame.columns]
    return [str(name) for name in frame.columns if bool(frame[name].map(_blank_cell).all())]


def _blank_cell(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and pd.isna(value):
        return True
    return isinstance(value, str) and not value.strip()


def _tables_from_markdown(text: str) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    blocks = re.split(r"\n\s*\n", text)
    index = 0
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip().startswith("|")]
        if len(lines) < 2:
            continue
        header = [cell.strip() for cell in lines[0].strip("|").split("|")]
        if not any(header):
            continue
        index += 1
        samples = [
            [cell.strip() for cell in line.strip("|").split("|")]
            for line in lines[2:5]
            if not set(line.replace("|", "").strip()) <= {"-", ":", " "}
        ]
        fields = []
        for position, name in enumerate(header, start=1):
            examples = [row[position - 1] for row in samples if position - 1 < len(row) and row[position - 1]]  # noqa: E501
            fields.append(
                _field(
                    f"table_{index}",
                    {
                        "name": name or f"column_{position}",
                        "position": position,
                        "dtype": "number" if _mostly_number(examples) else "text",
                        "missing": None,
                        "unique": len(set(examples)),
                        "primary_key": False,
                        "samples": examples[:3],
                    },
                    None,
                    "table",
                )
            )
        tables.append(
            {
                "name": f"table_{index}",
                "kind": "table",
                "records": max(len(lines) - 2, 0),
                "fields": fields,
            }
        )
    return tables


def _metadata(
    document_id: str,
    filename: str,
    media_type: str,
    data: bytes,
    extracted_text: str,
    uploaded_at: str | None,
    kind: str,
) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "filename": filename,
        "file_type": Path(filename).suffix.lower() or None,
        "mime_type": media_type or None,
        "file_size": len(data),
        "uploaded_at": uploaded_at,
        "document_title": None,
        "language": None,
        "document_type": kind,
        "business_domain": None,
        "purpose": None,
        "reporting_period": None,
        "total_pages": None,
        "total_worksheets": None,
        "total_tables": 0,
        "total_records": 0,
        "total_columns": 0,
        "total_figures": None,
        "extraction_status": "extracted" if extracted_text.strip() else "empty",
        "profile_generated_at": datetime.now(UTC).isoformat(),
        "profile_version": PROFILE_FORMAT,
    }


def _empty_context() -> dict[str, Any]:
    return {
        "domain": None,
        "purpose": None,
        "terminology": [],
        "entities": [],
        "rules": [],
        "calculations": [],
        "units": [],
        "warnings": [],
        "inferred_rules": [],
    }


def _workbook_title(data: bytes) -> str | None:
    try:
        from openpyxl import load_workbook

        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        return None
    try:
        title = str(book.properties.title or "").strip()
    finally:
        book.close()
    return title or None


def _pdf_page_count(data: bytes) -> int | None:
    try:
        from pypdf import PdfReader

        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        return None


def _mostly_number(values: list[Any]) -> bool:
    if not values:
        return False
    parsed = pd.to_numeric(pd.Series(values), errors="coerce")
    return float(parsed.notna().sum()) / len(values) >= 0.8


def _mentioned(question: str, name: str) -> bool:
    token = name.strip().lower()
    if len(token) < 2:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", question) is not None


def _field_line(section: dict[str, Any], field: dict[str, Any]) -> str:
    meaning = field.get("description") or "meaning was not stated in the source"
    return (
        f"Field {section.get('name')}.{field.get('name')}: role={field.get('role')}, "
        f"type={field.get('data_type')}, unit={field.get('unit')}, "
        f"provenance={field.get('provenance')}, uncertain={field.get('uncertain')}. {meaning}"
    )


def _find_field(profile: dict[str, Any], section_name: str, field_name: str) -> dict[str, Any] | None:  # noqa: E501
    for section in profile.get("schema") or []:
        if str(section.get("name")) != section_name:
            continue
        for field in section.get("fields") or []:
            if str(field.get("name")) == field_name:
                return field
    return None


def _clip(lines: list[str]) -> str:
    text = "\n".join(lines)
    if len(text) <= _CONTEXT_LIMIT:
        return text
    return text[: _CONTEXT_LIMIT - 40] + "\nProfile context truncated."


def _kind(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in {".xlsx", ".xls"}:
        return "excel"
    if suffix == ".csv":
        return "csv"
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".docx":
        return "docx"
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}:
        return "image"
    return "text"


def _json(value: Any) -> str:
    if isinstance(value, float):
        return str(value)
    return str(value)
