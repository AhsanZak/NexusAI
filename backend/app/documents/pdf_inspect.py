"""Inspect each PDF page with PyMuPDF and decide how that page has to be read."""

from __future__ import annotations

import unicodedata
from typing import Any

import pymupdf

MIN_TEXT_CHARACTERS = 20
GARBLED_LIMIT = 0.15
FAIR_TEXT_LIMIT = 0.02
LARGE_IMAGE_COVERAGE = 0.2
POOR_DPI = 100
FAIR_DPI = 150
_BROKEN_GLYPHS = {"Co", "Cn", "Cs"}


def inspect_document(document: pymupdf.Document) -> list[dict[str, Any]]:
    """Return one fact record per page, in page order."""
    return [inspect_page(page, number) for number, page in enumerate(document, start=1)]


def inspect_page(page: pymupdf.Page, number: int) -> dict[str, Any]:
    glyphs = [char for char in page.get_text("text") if not char.isspace()]
    characters = len(glyphs)
    broken = sum(
        1 for char in glyphs if char == "\ufffd" or unicodedata.category(char) in _BROKEN_GLYPHS
    )
    garbled = broken / characters if characters else 0.0
    area = page.rect.width * page.rect.height
    images, coverage, dpi = _image_facts(page, area)
    notes: list[str] = []
    if characters and garbled >= GARBLED_LIMIT:
        kind, route = "scanned", "ocr"
        notes.append("The text layer is unreliable, so the page image is read instead.")
    elif characters >= MIN_TEXT_CHARACTERS:
        kind, route = "digital", "native"
    elif coverage >= LARGE_IMAGE_COVERAGE:
        kind, route = "scanned", "ocr"
        if characters:
            notes.append(f"{characters} native characters sit below the text threshold.")
    elif characters:
        kind, route = "digital", "native"
    elif images or page.get_cdrawings():
        kind, route = "graphics", "native"
    else:
        kind, route = "blank", "none"
    return {
        "page": number,
        "width": round(page.rect.width, 2),
        "height": round(page.rect.height, 2),
        "rotation": page.rotation,
        "characters": characters,
        "garbled_ratio": round(garbled, 4),
        "images": images,
        "image_coverage": round(coverage, 4),
        "image_dpi": round(dpi, 1) if dpi else None,
        "kind": kind,
        "route": route,
        "quality": _quality(kind, garbled, dpi),
        "notes": notes,
    }


def _image_facts(page: pymupdf.Page, area: float) -> tuple[int, float, float | None]:
    count = 0
    covered = 0.0
    best: float | None = None
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        if box.is_empty:
            continue
        count += 1
        covered += box.width * box.height
        width_points = info["bbox"][2] - info["bbox"][0]
        pixels = info.get("width") or 0
        if pixels and width_points > 0:
            best = max(best or 0.0, pixels / (width_points / 72))
    return count, min(covered / area, 1.0) if area else 0.0, best


def _quality(kind: str, garbled: float, dpi: float | None) -> str:
    if kind == "digital":
        return "good" if garbled < FAIR_TEXT_LIMIT else "fair"
    if kind == "scanned":
        if dpi is None:
            return "unknown"
        if dpi < POOR_DPI:
            return "poor"
        return "fair" if dpi < FAIR_DPI else "good"
    return "none"
