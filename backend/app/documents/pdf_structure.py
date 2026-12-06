"""One structured representation of a PDF: text, tables, images, headings, order and boxes.

Digital pages are read with PyMuPDF. Scanned pages start as pending and are filled in by an
OCR engine later. Every block keeps its page box in PDF points, measured from the top left.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Any

import pymupdf
from bs4 import BeautifulSoup

from app.documents.bidi_order import has_rtl, logical_line, span_text
from app.documents.langchain_load import explain_load_error
from app.documents.pdf_inspect import inspect_document

STRUCTURE_FORMAT = 1
HEADING_RATIO = 1.15
MAX_HEADING_LEVEL = 4
FURNITURE_ZONE = 0.08
VERTICAL_GUTTER = 12.0
HORIZONTAL_GAP = 3.0
PP_PARAGRAPH_GAP = 0.7
PP_HEADING_RATIO = 1.35
_FURNITURE_TYPES = {"header", "footer", "page_number", "aside"}
_TEXT_TYPES = {"heading", "paragraph", "caption", "formula", "footnote"}
_PAGE_NUMBER = re.compile(r"(page )?#( of #)?")
_VL_FURNITURE = {
    "header": "header",
    "header_image": "header",
    "footer": "footer",
    "footer_image": "footer",
    "number": "page_number",
    "aside_text": "aside",
}
_VL_CAPTIONS = {"figure_title", "table_title", "chart_title"}
_VL_IMAGES = {"image", "figure", "chart", "seal"}
_VL_FORMULAS = {"display_formula", "inline_formula", "formula", "algorithm"}


class PdfUnreadable(Exception):
    """The PDF could not be opened, or no page of it could be read."""


def open_pdf(data: bytes) -> pymupdf.Document:
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise PdfUnreadable(explain_load_error(exc)) from exc
    if document.needs_pass:
        document.close()
        raise PdfUnreadable("This PDF is encrypted. Remove the password and upload it again.")
    if document.page_count == 0:
        document.close()
        raise PdfUnreadable("This PDF has no pages.")
    return document


def build_structure(data: bytes) -> dict[str, Any]:
    """Read every digital page now. Scanned pages are left pending for OCR."""
    document = open_pdf(data)
    try:
        facts = inspect_document(document)
        raw_pages = [_raw_page(page, fact) for page, fact in zip(document, facts, strict=True)]
        bookmarks = [
            {"level": level, "title": str(title).strip(), "page": number}
            for level, title, number in document.get_toc(simple=True)
            if str(title).strip()
        ]
        metadata = {
            key: value
            for key, value in (document.metadata or {}).items()
            if isinstance(value, str) and value.strip() and key in _METADATA_KEYS
        }
    finally:
        document.close()
    if all(raw["error"] for raw in raw_pages):
        raise PdfUnreadable(f"No page could be read ({raw_pages[0]['error']}).")
    body = _body_size(raw_pages)
    levels = _heading_levels(raw_pages, body)
    furniture = _furniture(raw_pages)
    pages = [_page_record(raw, body, levels, furniture) for raw in raw_pages]
    ocr_pages = [page["page"] for page in pages if page["route"] == "ocr"]
    structure: dict[str, Any] = {
        "format": STRUCTURE_FORMAT,
        "file_hash": hashlib.sha256(data).hexdigest(),
        "metadata": metadata,
        "bookmarks": bookmarks,
        "pages": pages,
        "ocr": {
            "engine": None,
            "status": "pending" if ocr_pages else "none",
            "pages_total": len(ocr_pages),
            "error": None,
            "started_at": None,
            "finished_at": None,
        },
        "index": {"status": "pending", "chunks": 0, "embedded": 0, "error": None},
    }
    return structure


_METADATA_KEYS = {"title", "author", "subject", "keywords", "creationDate", "producer"}


def pending_pages(structure: dict[str, Any]) -> list[int]:
    return [
        page["page"]
        for page in structure["pages"]
        if page["route"] == "ocr" and page["status"] in {"pending", "failed"}
    ]


def apply_ocr_page(
    structure: dict[str, Any],
    number: int,
    blocks: list[dict[str, Any]],
    engine: str,
    seconds: float,
) -> None:
    page = _page(structure, number)
    page["native_characters_replaced"] = page["characters"]
    page["blocks"] = _numbered(number, blocks)
    page["source"] = engine
    page["status"] = "ready"
    page["error"] = None
    page["ocr_seconds"] = round(seconds, 1)


def fail_ocr_page(structure: dict[str, Any], number: int, error: str) -> None:
    page = _page(structure, number)
    page["status"] = "failed"
    page["error"] = error


def render_text(structure: dict[str, Any]) -> str:
    """Markdown for indexing. Page furniture stays in the structure but not in this text."""
    from app.documents.extract import markdown_table

    parts: list[str] = []
    for page in structure["pages"]:
        number = page["page"]
        lines = [f"## Page {number}"]
        written = 0
        for block in page["blocks"]:
            kind = block["type"]
            if kind in _FURNITURE_TYPES:
                continue
            if kind == "heading":
                lines.append(f"{'#' * (int(block['level'] or 1) + 2)} {block['text']}")
            elif kind == "table":
                rendered = markdown_table(block["table"]["rows"])
                if not rendered:
                    continue
                lines.append(rendered)
            elif kind == "image":
                info = block["image"] or {}
                if info.get("decorative"):
                    continue
                size = (
                    f": {info['width_px']}x{info['height_px']} px" if info.get("width_px") else ""
                )
                lines.append(f"[Image on page {number}{size}]")
            else:
                lines.append(block["text"])
            written += 1
        if page["status"] == "pending":
            lines.append("[Scanned page: its text has not been recognised yet.]")
        elif page["status"] == "failed":
            lines.append(f"[This page could not be read: {page['error']}]")
        elif not written:
            lines.append("[No text on this page.]")
        parts.append("\n\n".join(lines))
    return "\n\n".join(parts)


def has_content(structure: dict[str, Any]) -> bool:
    for page in structure["pages"]:
        if page["status"] in {"pending", "failed"} and page["route"] == "ocr":
            return True
        if any(block["type"] not in _FURNITURE_TYPES for block in page["blocks"]):
            return True
    return False


def summarize(structure: dict[str, Any]) -> dict[str, Any]:
    pages = structure["pages"]
    kinds = Counter(page["kind"] for page in pages)
    blocks = [block for page in pages for block in page["blocks"]]
    ocr = [page for page in pages if page["route"] == "ocr"]
    words = sum(len(block["text"].split()) for block in blocks if block["type"] in _TEXT_TYPES)
    return {
        "pages": len(pages),
        "digital": kinds["digital"],
        "scanned": kinds["scanned"],
        "graphics": kinds["graphics"],
        "blank": kinds["blank"],
        "tables": sum(block["type"] == "table" for block in blocks),
        "images": sum(
            block["type"] == "image" and not (block["image"] or {}).get("decorative")
            for block in blocks
        ),
        "headings": sum(block["type"] == "heading" for block in blocks),
        "words": words,
        "ocr_pages": len(ocr),
        "ocr_ready": sum(page["status"] == "ready" for page in ocr),
        "ocr_pending": sum(page["status"] == "pending" for page in ocr),
        "ocr_failed": sum(page["status"] == "failed" for page in ocr),
        "failed_pages": sum(
            page["status"] == "failed" and page["route"] != "ocr" for page in pages
        ),
        "complete": all(page["status"] == "ready" for page in pages),
    }


def headings(structure: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"page": page["page"], "level": block["level"], "text": block["text"], "id": block["id"]}
        for page in structure["pages"]
        for block in page["blocks"]
        if block["type"] == "heading"
    ]


def tables(structure: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": block["id"],
            "page": page["page"],
            "rows": block["table"]["rows"],
            "source": block["source"],
        }
        for page in structure["pages"]
        for block in page["blocks"]
        if block["type"] == "table"
    ]


def reading_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recursive XY cut. Columns are read one after the other, then the next band down."""
    if len(items) <= 1:
        return list(items)
    for low, high, gap in ((0, 2, VERTICAL_GUTTER), (1, 3, HORIZONTAL_GAP)):
        groups = _bands(items, low, high, gap)
        if len(groups) > 1:
            return [item for group in groups for item in reading_order(group)]
    return sorted(items, key=lambda item: (item["bbox"][1], item["bbox"][0]))


def _bands(
    items: list[dict[str, Any]], low: int, high: int, gap: float
) -> list[list[dict[str, Any]]]:
    ordered = sorted(items, key=lambda item: item["bbox"][low])
    groups = [[ordered[0]]]
    reach = ordered[0]["bbox"][high]
    for item in ordered[1:]:
        if item["bbox"][low] - reach >= gap:
            groups.append([item])
            reach = item["bbox"][high]
        else:
            groups[-1].append(item)
            reach = max(reach, item["bbox"][high])
    return groups


def _raw_page(page: pymupdf.Page, fact: dict[str, Any]) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "fact": fact,
        "text": [],
        "tables": [],
        "images": [],
        "warnings": [],
        "error": None,
    }
    try:
        raw["text"] = _text_blocks(page)
        raw["images"] = _images(page)
    except Exception as exc:
        raw["error"] = f"{type(exc).__name__}: {' '.join(str(exc).split())[:160]}"
        return raw
    try:
        raw["tables"] = _page_tables(page)
    except Exception as exc:
        raw["warnings"].append(f"Table detection failed: {type(exc).__name__}")
    inside = [table["bbox"] for table in raw["tables"]]
    raw["text"] = [block for block in raw["text"] if not _inside_any(block["bbox"], inside)]
    return raw


def _blocks(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> list[dict[str, Any]]:
    """Text blocks. A page with right-to-left text is read per character, so order can be fixed."""
    blocks = page.get_text("dict", clip=clip)["blocks"]
    if any(
        has_rtl(span["text"])
        for block in blocks
        if block["type"] == 0
        for line in block["lines"]
        for span in line["spans"]
    ):
        return page.get_text("rawdict", clip=clip)["blocks"]
    return blocks


def _text_blocks(page: pymupdf.Page) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for block in _blocks(page):
        if block["type"] != 0:
            continue
        lines: list[str] = []
        sizes: Counter[float] = Counter()
        bold = 0
        total = 0
        for line in block["lines"]:
            text = logical_line(line["spans"]).strip()
            if not text:
                continue
            lines.append(text)
            for span in line["spans"]:
                length = len(span_text(span).strip())
                if not length:
                    continue
                sizes[round(span["size"], 1)] += length
                total += length
                if span["flags"] & 16 or "bold" in span["font"].lower():
                    bold += length
        if not lines:
            continue
        found.append(
            {
                "bbox": [round(value, 2) for value in block["bbox"]],
                "text": "\n".join(lines),
                "size": sizes.most_common(1)[0][0],
                "bold_ratio": bold / total if total else 0.0,
                "lines": len(lines),
            }
        )
    return found


def _page_tables(page: pymupdf.Page) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for table in page.find_tables().tables:
        rows = [
            ["" if cell is None else " ".join(str(cell).split()) for cell in row]
            for row in table.extract()
        ]
        if any(has_rtl(cell) for row in rows for cell in row):
            rows = _cells_in_reading_order(page, table, rows)
        rows = [row for row in rows if any(row)]
        if len(rows) < 2 or max(len(row) for row in rows) < 2:
            continue
        found.append({"bbox": [round(value, 2) for value in table.bbox], "rows": rows})
    return found


def _cells_in_reading_order(
    page: pymupdf.Page, table: Any, rows: list[list[str]]
) -> list[list[str]]:
    """Read each right-to-left cell again from its own box so its words come out in order."""
    boxes = [cell for row in table.rows for cell in row.cells]
    width = max(len(row) for row in rows)
    fixed = [list(row) for row in rows]
    for index, box in enumerate(boxes):
        if (
            box is None
            or index // width >= len(fixed)
            or index % width >= len(fixed[index // width])
        ):
            continue
        row, column = divmod(index, width)
        if not has_rtl(fixed[row][column]):
            continue
        lines = [
            logical_line(line["spans"]).strip()
            for block in _blocks(page, pymupdf.Rect(box))
            if block["type"] == 0
            for line in block["lines"]
        ]
        fixed[row][column] = " ".join(" ".join(lines).split())
    return fixed


def _images(page: pymupdf.Page) -> list[dict[str, Any]]:
    area = page.rect.width * page.rect.height
    found: list[dict[str, Any]] = []
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        if box.is_empty:
            continue
        found.append(
            {
                "bbox": [round(value, 2) for value in box],
                "width_px": info.get("width"),
                "height_px": info.get("height"),
                "decorative": box.width * box.height < 0.01 * area,
            }
        )
    return found


def _inside_any(box: list[float], containers: list[list[float]]) -> bool:
    center_x = (box[0] + box[2]) / 2
    center_y = (box[1] + box[3]) / 2
    return any(
        outer[0] <= center_x <= outer[2] and outer[1] <= center_y <= outer[3]
        for outer in containers
    )


def _body_size(raw_pages: list[dict[str, Any]]) -> float:
    weights: Counter[float] = Counter()
    for raw in raw_pages:
        for block in raw["text"]:
            weights[block["size"]] += len(block["text"])
    return weights.most_common(1)[0][0] if weights else 0.0


def _is_heading(block: dict[str, Any], body: float) -> bool:
    text = block["text"].strip()
    if not any(char.isalpha() for char in text) or block["lines"] > 3 or len(text) > 200:
        return False
    if text.endswith(".") and len(text) > 80:
        return False
    if body and block["size"] >= body * HEADING_RATIO:
        return True
    return (
        block["bold_ratio"] >= 0.8
        and block["lines"] == 1
        and len(text) <= 100
        and block["size"] >= body * 0.98
    )


def _heading_levels(raw_pages: list[dict[str, Any]], body: float) -> dict[float, int]:
    sizes = sorted(
        {block["size"] for raw in raw_pages for block in raw["text"] if _is_heading(block, body)},
        reverse=True,
    )
    return {size: min(rank + 1, MAX_HEADING_LEVEL) for rank, size in enumerate(sizes)}


def _normal(text: str) -> str:
    return re.sub(r"\d+", "#", " ".join(text.lower().split()))


def _zone(box: list[float], height: float) -> str | None:
    center = (box[1] + box[3]) / 2
    if center < FURNITURE_ZONE * height:
        return "top"
    if center > (1 - FURNITURE_ZONE) * height:
        return "bottom"
    return None


def _furniture(raw_pages: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Text that repeats in the top or bottom band of many pages is a running header or footer."""
    readable = [raw for raw in raw_pages if not raw["error"] and raw["fact"]["route"] == "native"]
    if len(readable) < 3:
        return set()
    seen: Counter[tuple[str, str]] = Counter()
    for raw in readable:
        marks = {
            (zone, _normal(block["text"]))
            for block in raw["text"]
            if (zone := _zone(block["bbox"], raw["fact"]["height"]))
        }
        seen.update(marks)
    needed = max(3, math.ceil(0.4 * len(readable)))
    return {mark for mark, count in seen.items() if count >= needed}


def _page_record(
    raw: dict[str, Any],
    body: float,
    levels: dict[float, int],
    furniture: set[tuple[str, str]],
) -> dict[str, Any]:
    fact = raw["fact"]
    items: list[dict[str, Any]] = []
    for block in raw["text"]:
        items.append(_text_item(block, fact, body, levels, furniture))
    for table in raw["tables"]:
        items.append(
            {
                "type": "table",
                "level": None,
                "text": "",
                "bbox": table["bbox"],
                "table": {"rows": table["rows"], "html": None},
                "image": None,
            }
        )
    for image in raw["images"]:
        items.append(
            {
                "type": "image",
                "level": None,
                "text": "",
                "bbox": image["bbox"],
                "table": None,
                "image": {
                    "width_px": image["width_px"],
                    "height_px": image["height_px"],
                    "decorative": image["decorative"],
                },
            }
        )
    for item in items:
        item["source"] = "pymupdf"
        item["confidence"] = None
    blocks = _numbered(fact["page"], reading_order(items))
    if raw["error"]:
        status = "failed"
    elif fact["route"] == "ocr":
        status = "pending"
    else:
        status = "ready"
    return {
        **fact,
        "source": "pymupdf" if fact["route"] == "native" else None,
        "status": status,
        "error": raw["error"],
        "warnings": raw["warnings"],
        "blocks": blocks,
    }


def _text_item(
    block: dict[str, Any],
    fact: dict[str, Any],
    body: float,
    levels: dict[float, int],
    furniture: set[tuple[str, str]],
) -> dict[str, Any]:
    text = block["text"]
    base = {"text": text, "bbox": block["bbox"], "table": None, "image": None, "level": None}
    zone = _zone(block["bbox"], fact["height"])
    if zone and _is_own_page_number(text, fact["page"]):
        return {**base, "type": "page_number"}
    if zone and (zone, _normal(text)) in furniture:
        if _PAGE_NUMBER.fullmatch(_normal(text)):
            return {**base, "type": "page_number"}
        return {**base, "type": "header" if zone == "top" else "footer"}
    if _is_heading(block, body):
        return {**base, "type": "heading", "level": levels[block["size"]]}
    return {**base, "type": "paragraph"}


def _is_own_page_number(text: str, page: int) -> bool:
    """A margin line such as "Page 4" or "4 of 9" that names this page needs no repetition."""
    if not _PAGE_NUMBER.fullmatch(_normal(text)):
        return False
    return page in {int(digits) for digits in re.findall(r"\d+", text)}


def _numbered(number: int, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**block, "id": f"p{number}-b{order}", "order": order} for order, block in enumerate(blocks)
    ]


def _page(structure: dict[str, Any], number: int) -> dict[str, Any]:
    for page in structure["pages"]:
        if page["page"] == number:
            return page
    raise KeyError(number)


def normalize_vl(
    raw: dict[str, Any], scale: float, source: str = "paddleocr-vl"
) -> list[dict[str, Any]]:
    """A vision-language parsing result to blocks. Boxes come in pixels and leave in points."""
    blocks: list[dict[str, Any]] = []
    for entry in raw.get("parsing_res_list") or []:
        label = str(entry.get("block_label") or "")
        content = str(entry.get("block_content") or "").strip()
        box = _points(entry.get("block_bbox"), scale)
        base: dict[str, Any] = {
            "text": content,
            "bbox": box,
            "level": None,
            "table": None,
            "image": None,
            "source": source,
            "confidence": None,
            "label": label,
        }
        if label in _VL_FURNITURE:
            blocks.append({**base, "type": _VL_FURNITURE[label]})
        elif label == "table":
            rows = _html_rows(content)
            if rows:
                blocks.append(
                    {**base, "type": "table", "text": "", "table": {"rows": rows, "html": content}}
                )
            elif content:
                blocks.append({**base, "type": "paragraph"})
        elif label in _VL_IMAGES:
            blocks.append(
                {
                    **base,
                    "type": "image",
                    "text": "",
                    "image": {"width_px": None, "height_px": None, "decorative": False},
                }
            )
        elif not content:
            continue
        elif label == "doc_title":
            blocks.append({**base, "type": "heading", "level": 1})
        elif label == "paragraph_title":
            blocks.append({**base, "type": "heading", "level": 2})
        elif label in _VL_CAPTIONS:
            blocks.append({**base, "type": "caption"})
        elif label in _VL_FORMULAS:
            blocks.append({**base, "type": "formula"})
        elif label == "footnote":
            blocks.append({**base, "type": "footnote"})
        else:
            blocks.append({**base, "type": "paragraph"})
    return blocks


def normalize_pp(raw: dict[str, Any], scale: float) -> list[dict[str, Any]]:
    """PP-OCR text lines to blocks. Lines in a row stay together, then rows become paragraphs."""
    lines = [
        {"text": str(text).strip(), "box": [float(value) for value in box], "score": float(score)}
        for text, box, score in zip(
            raw.get("rec_texts") or [],
            raw.get("rec_boxes") or [],
            raw.get("rec_scores") or [1.0] * len(raw.get("rec_texts") or []),
            strict=False,
        )
        if str(text).strip()
    ]
    rows = _rows(lines)
    if not rows:
        return []
    median = sorted(row["height"] for row in rows)[len(rows) // 2]
    paragraphs: list[dict[str, Any]] = []
    for row in rows:
        last = paragraphs[-1] if paragraphs else None
        if (
            last is not None
            and last["cells"] == 1
            and row["cells"] == 1
            and row["box"][1] - last["box"][3] <= PP_PARAGRAPH_GAP * row["height"]
            and abs(row["height"] - last["height"]) <= 0.25 * last["height"]
        ):
            last["text"] += " " + row["text"]
            last["box"] = _union(last["box"], row["box"])
            last["scores"] += row["scores"]
        else:
            paragraphs.append({**row, "scores": list(row["scores"])})
    ranks = sorted(
        {round(item["height"]) for item in paragraphs if _pp_heading(item, median)}, reverse=True
    )
    blocks: list[dict[str, Any]] = []
    for item in paragraphs:
        heading = _pp_heading(item, median)
        blocks.append(
            {
                "type": "heading" if heading else "paragraph",
                "level": min(ranks.index(round(item["height"])) + 1, MAX_HEADING_LEVEL)
                if heading
                else None,
                "text": item["text"],
                "bbox": _points(item["box"], scale),
                "table": None,
                "image": None,
                "source": "pp-ocr",
                "confidence": round(sum(item["scores"]) / len(item["scores"]), 4),
            }
        )
    return blocks


def _pp_heading(item: dict[str, Any], median: float) -> bool:
    return (
        item["cells"] == 1
        and item["height"] >= PP_HEADING_RATIO * median
        and len(item["text"]) <= 120
    )


def _rows(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: list[list[dict[str, Any]]] = []
    for line in sorted(lines, key=lambda item: (item["box"][1], item["box"][0])):
        if grouped and _same_row(grouped[-1], line):
            grouped[-1].append(line)
        else:
            grouped.append([line])
    rows: list[dict[str, Any]] = []
    for cells in grouped:
        cells.sort(key=lambda item: item["box"][0])
        box = cells[0]["box"]
        for cell in cells[1:]:
            box = _union(box, cell["box"])
        rows.append(
            {
                "text": "  ".join(cell["text"] for cell in cells),
                "box": box,
                "cells": len(cells),
                "height": float(sum(c["box"][3] - c["box"][1] for c in cells) / len(cells)),
                "scores": [cell["score"] for cell in cells],
            }
        )
    return rows


def _same_row(row: list[dict[str, Any]], line: dict[str, Any]) -> bool:
    top = max(item["box"][1] for item in row)
    bottom = min(item["box"][3] for item in row)
    shortest = min(
        min(item["box"][3] - item["box"][1] for item in row), line["box"][3] - line["box"][1]
    )
    overlap = min(bottom, line["box"][3]) - max(top, line["box"][1])
    return shortest > 0 and overlap >= 0.5 * shortest


def _union(first: list[float], second: list[float]) -> list[float]:
    return [
        min(first[0], second[0]),
        min(first[1], second[1]),
        max(first[2], second[2]),
        max(first[3], second[3]),
    ]


def _points(box: Any, scale: float) -> list[float]:
    if not box or len(box) < 4:
        return [0.0, 0.0, 0.0, 0.0]
    return [round(float(value) / scale, 2) for value in box[:4]]


def _html_rows(html: str) -> list[list[str]]:
    """Rows of a recognised table. Spanned cells keep their text once and leave blanks beside it."""
    rows: list[list[str]] = []
    carry: dict[int, int] = {}
    for tr in BeautifulSoup(html, "html.parser").find_all("tr"):
        row: list[str] = []
        column = 0
        for cell in tr.find_all(["td", "th"]):
            column = _fill_carried(row, carry, column)
            colspan, rowspan = _span(cell, "colspan"), _span(cell, "rowspan")
            row.append(cell.get_text(" ", strip=True))
            row.extend([""] * (colspan - 1))
            if rowspan > 1:
                for spanned in range(column, column + colspan):
                    carry[spanned] = rowspan - 1
            column += colspan
        _fill_carried(row, carry, column)
        if any(row):
            rows.append(row)
    return rows


def _fill_carried(row: list[str], carry: dict[int, int], column: int) -> int:
    while carry.get(column, 0) > 0:
        carry[column] -= 1
        row.append("")
        column += 1
    return column


def _span(cell: Any, name: str) -> int:
    try:
        return max(int(cell.get(name) or 1), 1)
    except ValueError:
        return 1
