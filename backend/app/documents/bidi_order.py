"""Put the spans of a right-to-left line back into reading order.

Many PDF writers place the pieces of a line left to right on the page, so an Arabic or Urdu
sentence arrives with its words reversed, a word split into letters arrives scrambled, and a
closing colon or full stop arrives first. The page positions still tell the truth, so the
pieces are sorted by position and then reordered with the Unicode bidirectional rules (level
reversal, rule L2). A piece is one character when the page was read with per-character boxes,
otherwise one span. Lines with no right-to-left letter are never touched.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Any

_RTL = {"R", "AL"}
_NUMBER = {"EN", "AN", "ES", "ET", "CS"}


def has_rtl(text: str) -> bool:
    return any(unicodedata.bidirectional(char) in _RTL for char in text)


def span_text(span: dict[str, Any]) -> str:
    if "chars" in span:
        return "".join(char["c"] for char in span["chars"])
    return str(span["text"])


def logical_line(spans: Sequence[dict[str, Any]]) -> str:
    """The text of one line in reading order. Spans carry "bbox" and "text", or "chars"."""
    pieces = _pieces(spans)
    if not any(has_rtl(piece["text"]) for piece in pieces):
        return "".join(piece["text"] for piece in pieces)
    for piece in pieces:
        piece["text"] = _base_letters(piece["text"])
    visual = sorted(pieces, key=lambda piece: (piece["bbox"][0], piece["bbox"][2]))
    kinds = [_kind(piece["text"]) for piece in visual]
    base = 1 if _rtl_dominates(visual) else 0
    levels = _levels(kinds, base)
    return "".join(piece["text"] for piece in _reorder(visual, levels))


def _base_letters(text: str) -> str:
    """Arabic presentation forms (U+FB50-FDFF, U+FE70-FEFF) become the letters they stand for.

    Some writers store the shaped glyph instead of the letter, which no search or embedding
    of ordinary Arabic text would match. Every other character is left exactly as it is.
    """
    return "".join(
        unicodedata.normalize("NFKC", char)
        if "\ufb50" <= char <= "\ufdff" or "\ufe70" <= char <= "\ufeff"
        else char
        for char in text
    )


def _pieces(spans: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    pieces: list[dict[str, Any]] = []
    for span in spans:
        if "chars" not in span:
            if span["text"]:
                pieces.append({"text": span["text"], "bbox": span["bbox"]})
            continue
        for char in span["chars"]:
            joins = (
                unicodedata.category(char["c"]) == "Mn"
                and pieces
                and unicodedata.category(pieces[-1]["text"][0]).startswith("L")
            )
            if joins:
                pieces[-1]["text"] += char["c"]
            else:
                pieces.append({"text": char["c"], "bbox": char["bbox"]})
    return pieces


def _kind(text: str) -> str:
    """R for a span holding a right-to-left letter, L for a left-to-right letter, N for digits."""
    classes = [unicodedata.bidirectional(char) for char in text]
    for found in classes:
        if found in _RTL:
            return "R"
        if found == "L":
            return "L"
    if any(found in {"EN", "AN"} for found in classes):
        return "N"
    return "O"


def _rtl_dominates(spans: Sequence[dict[str, Any]]) -> bool:
    right = left = 0
    for span in spans:
        for char in span["text"]:
            found = unicodedata.bidirectional(char)
            right += found in _RTL
            left += found == "L"
    return right >= left


def _levels(kinds: list[str], base: int) -> list[int]:
    """Embedding level of every span. Numbers behave like right-to-left letters for neutrals."""
    left_level = 2 if base else 0
    direction = ["R" if kind in {"R", "N"} else "L" if kind == "L" else "O" for kind in kinds]
    levels: list[int] = []
    for index, kind in enumerate(kinds):
        if kind == "R":
            levels.append(1)
        elif kind == "L":
            levels.append(left_level)
        elif kind == "N":
            levels.append(2 if base or _touches_rtl(direction, index) else 0)
        else:
            before = _nearest(direction, index, -1)
            after = _nearest(direction, index, 1)
            same = before == after and before != "O"
            levels.append((1 if before == "R" else left_level) if same else base)
    return levels


def _nearest(direction: list[str], index: int, step: int) -> str:
    position = index + step
    while 0 <= position < len(direction):
        if direction[position] != "O":
            return direction[position]
        position += step
    return "O"


def _touches_rtl(direction: list[str], index: int) -> bool:
    return "R" in {_nearest(direction, index, -1), _nearest(direction, index, 1)}


def _reorder(spans: list[dict[str, Any]], levels: list[int]) -> list[dict[str, Any]]:
    """Rule L2: from the highest level down to the lowest odd one, reverse each run."""
    order = list(range(len(spans)))
    if not levels:
        return spans
    highest = max(levels)
    odd = [level for level in levels if level % 2]
    lowest_odd = min(odd) if odd else highest + 1
    for level in range(highest, lowest_odd - 1, -1):
        start = 0
        while start < len(order):
            if levels[order[start]] < level:
                start += 1
                continue
            end = start
            while end < len(order) and levels[order[end]] >= level:
                end += 1
            order[start:end] = reversed(order[start:end])
            start = end
    return [spans[position] for position in order]
