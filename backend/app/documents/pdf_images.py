"""The pictures of a stored PDF: find them, crop them from the file, and describe them.

Nothing here runs unless a question asks for pictures. A picture is cropped from the PDF on
demand and is never stored, and a description is written by a vision model from that crop alone.
"""

from __future__ import annotations

import base64
import hashlib
import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import httpx
import pymupdf

_MAX_SIDE = 1280
_MARGIN = 4.0
_NEARBY_BLOCKS = 2
_NEARBY_CHARS = 300
_CACHE_SIZE = 128
_MAX_PAGE_RANGE = 50
_TEXT_TYPES = {"paragraph", "caption", "heading", "footnote", "formula", "table"}
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_PAGE_WORDS = r"(?:pages?|pp?\.?|صفحة|الصفحة|صفحات|الصفحات)"
_PAGE_LIST = re.compile(rf"\b{_PAGE_WORDS}\s*((?:\d+\s*(?:-|–|to|and|&|,|و)?\s*)+)", re.IGNORECASE)
_NUMBER_OR_JOIN = re.compile(r"\d+|-|–|to")
_IMAGE_MARK = re.compile(r"\[Image on page (\d+)")
_cache: OrderedDict[tuple[str, str, str], str] = OrderedDict()

_DESCRIBE = (
    "You describe one picture cut from a PDF so a reader can tell whether it is the one they "
    "mean. Say only what can be seen: the subject, any text in the picture copied exactly as "
    "written in its own language, numbers, and for a chart its axes, series and values. Do "
    "not name a person, place or brand unless it is written in the picture. If part is "
    "unreadable, say so. Use two to five sentences, written in {language}."
)


class PictureError(Exception):
    """A picture could not be cut out of the PDF."""


class PictureDescriptionError(Exception):
    """The vision model did not describe this picture."""


@dataclass(frozen=True)
class Picture:
    page: int
    index: int
    bbox: tuple[float, float, float, float]
    width_px: int | None
    height_px: int | None
    nearby: str | None


def pictures(structure: dict[str, Any]) -> list[Picture]:
    """Every picture that is more than decoration, in page order. `index` counts all the
    pictures on the page, so a picture keeps its number whatever is skipped."""
    found: list[Picture] = []
    for page in structure.get("pages", []):
        index = 0
        for block in page.get("blocks", []):
            if block.get("type") != "image":
                continue
            info = block.get("image") or {}
            index += 1
            if info.get("decorative") or not block.get("bbox"):
                continue
            box = tuple(float(value) for value in block["bbox"])
            found.append(
                Picture(
                    page=int(page["page"]),
                    index=index - 1,
                    bbox=(box[0], box[1], box[2], box[3]),
                    width_px=info.get("width_px"),
                    height_px=info.get("height_px"),
                    nearby=_nearby(page, box),
                )
            )
    return found


def _nearby(page: dict[str, Any], box: tuple[float, ...]) -> str | None:
    """The text printed closest to the picture, for the model to read beside it."""
    candidates: list[tuple[float, str]] = []
    for block in page.get("blocks", []):
        text = " ".join(str(block.get("text") or "").split())
        if block.get("type") not in _TEXT_TYPES or not text or not block.get("bbox"):
            continue
        near = block["bbox"]
        gap_x = max(near[0] - box[2], box[0] - near[2], 0.0)
        gap_y = max(near[1] - box[3], box[1] - near[3], 0.0)
        candidates.append((math.hypot(gap_x, gap_y), text))
    candidates.sort(key=lambda item: item[0])
    chosen = " | ".join(text for _distance, text in candidates[:_NEARBY_BLOCKS])
    return chosen[:_NEARBY_CHARS] or None


def pages_asked(question: str, last_page: int) -> tuple[list[int], list[int]]:
    """The pages a question names, and the ones it names that the PDF does not have."""
    text = question.translate(_ARABIC_DIGITS)
    wanted: list[int] = []
    for found in _PAGE_LIST.finditer(text):
        tokens = _NUMBER_OR_JOIN.findall(found.group(1).lower())
        previous: int | None = None
        joined = False
        for token in tokens:
            if token.isdigit():
                number = int(token)
                if joined and previous is not None and previous <= number:
                    stop = min(number, previous + _MAX_PAGE_RANGE)
                    wanted.extend(range(previous + 1, stop + 1))
                else:
                    wanted.append(number)
                previous, joined = number, False
            else:
                joined = True
    unique = list(dict.fromkeys(wanted))
    exists = [n for n in unique if 1 <= n <= last_page]
    return exists, [n for n in unique if n not in exists]


def pages_with_pictures(passages: list[str]) -> list[int]:
    """The pages whose picture markers appear in the passages, in the order of the passages
    (closest first) and then of the markers, each page once."""
    pages: list[int] = []
    for passage in passages:
        for number in _IMAGE_MARK.findall(passage):
            if int(number) not in pages:
                pages.append(int(number))
    return pages


def spread(pictures: list[Picture], pages: list[int], per_page: int) -> list[Picture]:
    """The pictures of `pages`, taken page by page in the order of `pages`, at most `per_page`
    from each, so one page full of pictures cannot take every place."""
    return [p for page in pages for p in [q for q in pictures if q.page == page][:per_page]]


def render(data: bytes, picture: Picture, max_side: int = _MAX_SIDE) -> bytes:
    """A PNG of the picture, cut from its page of the PDF."""
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if not 1 <= picture.page <= document.page_count:
                raise PictureError(f"The PDF has no page {picture.page}.")
            page = document[picture.page - 1]
            area = pymupdf.Rect(picture.bbox)
            area = pymupdf.Rect(
                area.x0 - _MARGIN, area.y0 - _MARGIN, area.x1 + _MARGIN, area.y1 + _MARGIN
            )
            area &= page.rect
            if area.is_empty:
                raise PictureError(f"The picture on page {picture.page} is outside the page.")
            zoom = min(3.0, max_side / max(area.width, area.height))
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=area, alpha=False)
            return pixmap.tobytes("png")
    except PictureError:
        raise
    except Exception as exc:
        raise PictureError(f"Page {picture.page} could not be drawn: {exc}") from exc


async def describe(
    png: bytes,
    nearby: str | None,
    language: str,
    *,
    base_url: str,
    model: str,
    timeout: float,
) -> str:
    """What the picture shows, written by the vision model in the language of the question."""
    key = (hashlib.sha256(png).hexdigest(), model, language + (nearby or ""))
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    context = f"Text printed near it in the document: {nearby}" if nearby else "No nearby text."
    body = {
        "model": model,
        "stream": False,
        "think": False,
        "keep_alive": "30m",
        "options": {"temperature": 0, "num_predict": 600},
        "messages": [
            {"role": "system", "content": _DESCRIBE.format(language=language)},
            {
                "role": "user",
                "content": f"Describe this picture. {context}",
                "images": [base64.b64encode(png).decode("ascii")],
            },
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{base_url.rstrip('/')}/api/chat", json=body)
    except httpx.HTTPError as exc:
        raise PictureDescriptionError(f"{model} could not be reached ({exc}).") from exc
    if response.status_code == 404:
        raise PictureDescriptionError(f"The vision model {model} is not installed.")
    if response.status_code != 200:
        raise PictureDescriptionError(f"{model} answered HTTP {response.status_code}.")
    try:
        payload = response.json()
        text = str(payload["message"]["content"]).strip()
    except (ValueError, KeyError, TypeError) as exc:
        raise PictureDescriptionError(f"{model} gave an answer that could not be read.") from exc
    if not text or payload.get("done_reason") == "length":
        raise PictureDescriptionError(f"{model} did not return a complete description.")
    _cache[key] = text
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return text
