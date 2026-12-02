"""Pull text and tables out of an uploaded file. The bytes are never executed."""

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from app.documents.langchain_load import (
    LoaderFailed,
    load_csv_rows,
    load_docx,
    load_html,
    load_json,
    load_text,
    temporary_upload,
)


class UnsupportedFile(Exception):
    """The extension is not one this extractor knows."""


class EmptyDocument(Exception):
    """The file opened, but no text or table cells were found."""


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    extractor: str
    report: dict[str, object] | None = None


_TEXT = {".txt", ".md", ".csv"}
_HTML = {".html", ".htm"}
_JSON = {".json"}
_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}


def extract_upload(filename: str, data: bytes) -> ExtractedDocument:
    """Return the document text. Tables are markdown so the rows stay aligned."""
    suffix = _suffix(filename)
    if suffix in _TEXT or suffix in _HTML or suffix in _JSON:
        extracted = _extract_text(data, suffix)
    elif suffix == ".pdf":
        extracted = _extract_pdf(data)
    elif suffix == ".docx":
        extracted = _extract_docx(data)
    elif suffix in {".xlsx", ".xls"}:
        extracted = _extract_xlsx(filename, data)
    elif suffix in _IMAGES:
        extracted = _extract_image(filename, data)
    else:
        raise UnsupportedFile(
            "Upload a PDF, spreadsheet, image, text, Word, HTML, or JSON file."
        )
    if not extracted.text.strip():
        raise EmptyDocument("No text or table cells could be read from this file")
    return extracted


def markdown_table(rows: Sequence[Sequence[object]]) -> str:
    """Render a table as markdown, including an empty body when only a header exists."""
    cleaned = [
        ["" if cell is None else str(cell).replace("\n", " ").strip() for cell in row]
        for row in rows
    ]
    cleaned = [row for row in cleaned if any(cell for cell in row)]
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    padded = [row + [""] * (width - len(row)) for row in cleaned]
    header = padded[0]
    body = padded[1:] or [[""] * width]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in body)
    return "\n".join(lines)


def ocr_image(image: Image.Image) -> str:
    """Read words from an image. RapidOCR runs locally and does not call a cloud API."""
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-untyped]

    engine = RapidOCR()
    outcome, _elapsed = engine(np.array(image.convert("RGB")))
    if not outcome:
        return ""
    lines: list[str] = []
    for item in outcome:
        text = item[1] if len(item) > 1 else ""
        if isinstance(text, str) and text.strip():
            lines.append(text.strip())
    return "\n".join(lines)


def _suffix(filename: str) -> str:
    dot = filename.rfind(".")
    if dot < 0:
        return ""
    return filename[dot:].lower()


def _extract_text(data: bytes, suffix: str) -> ExtractedDocument:
    try:
        with temporary_upload(data, suffix) as path:
            if suffix == ".csv":
                load_csv_rows(path)
                kind = "csvloader"
            elif suffix in _HTML:
                loaded = load_html(path)
                kind = "bshtml"
            elif suffix in _JSON:
                loaded = load_json(path)
                kind = "json"
            else:
                loaded = load_text(path)
                kind = "textloader"
    except LoaderFailed as exc:
        raise UnsupportedFile(str(exc)) from exc
    if suffix == ".csv":
        decoded = data.decode("utf-8", errors="replace")
        rows = list(csv.reader(io.StringIO(decoded)))
        rendered = markdown_table([list(row) for row in rows])
        return ExtractedDocument(rendered or decoded, kind)
    return ExtractedDocument(loaded, kind)


def _extract_image(filename: str, data: bytes) -> ExtractedDocument:
    """Read words from a picture. A picture with no words is still kept."""
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise UnsupportedFile(
            "This image could not be opened. Use PNG, JPEG, WEBP, TIFF, BMP, or GIF."
        ) from exc
    text = ocr_image(image)
    if not text.strip():
        text = f"Image file {Path(filename).name}. No words were read from the picture."
    return ExtractedDocument(text, "rapidocr")


def _extract_pdf(data: bytes) -> ExtractedDocument:
    from app.documents.pdf_structure import PdfUnreadable, build_structure, has_content, render_text

    try:
        structure = build_structure(data)
    except PdfUnreadable as exc:
        raise UnsupportedFile(str(exc)) from exc
    if not has_content(structure):
        raise EmptyDocument("No text or table cells could be read from this file")
    return ExtractedDocument(render_text(structure), "pymupdf", structure)


def _extract_docx(data: bytes) -> ExtractedDocument:
    try:
        with temporary_upload(data, ".docx") as path:
            prose = load_docx(path)
    except LoaderFailed as exc:
        raise UnsupportedFile(str(exc)) from exc
    parts = [prose] if prose.strip() else []
    for table in _docx_tables(data):
        if table not in prose:
            parts.append(table)
    return ExtractedDocument("\n\n".join(parts), "docx2txt")


def _docx_tables(data: bytes) -> list[str]:
    from docx import Document

    document = Document(io.BytesIO(data))
    tables: list[str] = []
    for table in document.tables:
        rows = [[cell.text for cell in row.cells] for row in table.rows]
        rendered = markdown_table(rows)
        if rendered:
            tables.append(rendered)
    return tables


def _extract_xlsx(filename: str, data: bytes) -> ExtractedDocument:
    from app.documents.excel_book import ingest_excel

    try:
        chunks, report = ingest_excel(filename, data)
    except Exception as exc:
        raise UnsupportedFile("This spreadsheet could not be opened.") from exc
    return ExtractedDocument("\n\n".join(chunks), "excel", report)
