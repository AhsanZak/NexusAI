"""Read a scanned page with a vision model served by Ollama, and return it as OCR blocks."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx

ENGINE = "ollama-vl"
_SCALE = 1000
_OUTPUT_LIMIT = 8192
# A page image has to stay a size the model can read. A poster-sized scan rendered at the usual
# resolution is a 38 MB picture, and the server answered it with nothing at all.
MAX_SIDE_PX = 3072

PROMPT = (
    "You are an OCR engine. Transcribe every piece of text on this scanned page exactly as it "
    "is written, in its own language and script. Do not translate, summarise, correct, explain "
    "or add anything. Keep the natural reading order, including right-to-left languages. "
    "Return one block per heading, paragraph, table, caption, footnote or formula, and one "
    "block with empty text for every picture. Text in the margins, in a header or footer, a page "
    "number, a logo name or a title on a poster is text like any other, so return it too. A "
    "table is an HTML <table> with <tr>, <th> and <td>. Give each block a box [x0, y0, x1, y1] "
    "on a 0 to 1000 scale of the page image, from the top left. A page without text has no "
    "blocks."
)

_TYPES = [
    "heading",
    "paragraph",
    "table",
    "caption",
    "footnote",
    "formula",
    "image",
]
# Page furniture (headers, footers, page numbers) is left out of the searchable text. A model
# that sees one page cannot tell that from a poster's title, so it is never allowed to use it.
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": _TYPES},
                    "level": {"type": "integer"},
                    "text": {"type": "string"},
                    "box": {"type": "array", "items": {"type": "number"}},
                },
                "required": ["type", "text", "box"],
            },
        }
    },
    "required": ["blocks"],
}

# Block types of the model, to the labels the page parser already understands.
_LABELS = {
    "paragraph": "text",
    "table": "table",
    "caption": "figure_title",
    "footnote": "footnote",
    "formula": "display_formula",
    "image": "image",
}


class OllamaOcrUnavailable(Exception):
    """The server or the model cannot be used, so no page can be read."""


class OllamaOcrPageError(Exception):
    """This page could not be read. Other pages may still be."""


class _EmptyAnswer(OllamaOcrPageError):
    """The server answered with no text at all."""


async def read_page(
    png: bytes, *, base_url: str, model: str, timeout: float
) -> list[dict[str, Any]]:
    """Ask the model for the page. Returns its blocks, or raises instead of returning less."""
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "format": SCHEMA,
        "options": {"temperature": 0, "num_predict": _OUTPUT_LIMIT},
        "messages": [
            {"role": "user", "content": PROMPT, "images": [base64.b64encode(png).decode("ascii")]}
        ],
    }
    url = f"{base_url.rstrip('/')}/api/chat"
    try:
        return await _ask(url, payload, base_url, model, timeout)
    except _EmptyAnswer:
        pass  # A server that was just busy with something large can answer nothing once.
    try:
        return await _ask(url, payload, base_url, model, timeout)
    except _EmptyAnswer as exc:
        raise OllamaOcrPageError(
            "The vision model returned an empty answer twice for this page."
        ) from exc


async def _ask(
    url: str, payload: dict[str, Any], base_url: str, model: str, timeout: float
) -> list[dict[str, Any]]:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload)
    except httpx.TimeoutException as exc:
        raise OllamaOcrPageError(
            f"The vision model gave no answer within {int(timeout)} seconds."
        ) from exc
    except httpx.HTTPError as exc:
        raise OllamaOcrUnavailable(
            f"Ollama could not be reached at {base_url} ({type(exc).__name__})."
        ) from exc
    if response.status_code == 404:
        raise OllamaOcrUnavailable(f"The model {model} is not installed on {base_url}.")
    if response.status_code != 200:
        raise OllamaOcrPageError(f"Ollama answered HTTP {response.status_code} for this page.")
    return _blocks(response.json())


def _blocks(reply: Any) -> list[dict[str, Any]]:
    if not isinstance(reply, dict):
        raise OllamaOcrPageError("Ollama sent an unreadable answer for this page.")
    if reply.get("done_reason") == "length":
        raise OllamaOcrPageError(
            "The vision model ran out of output space before the page was finished."
        )
    content = (reply.get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise _EmptyAnswer("The vision model returned an empty answer for this page.")
    try:
        loaded = json.loads(content)
        blocks = loaded["blocks"]
    except (TypeError, ValueError, KeyError) as exc:
        raise OllamaOcrPageError("The vision model did not return the page as blocks.") from exc
    if not isinstance(blocks, list) or not all(isinstance(block, dict) for block in blocks):
        raise OllamaOcrPageError("The vision model did not return the page as blocks.")
    return blocks


def parsing_result(
    blocks: list[dict[str, Any]], width_px: float, height_px: float
) -> dict[str, Any]:
    """The model's blocks in the shape the page parser reads. Boxes become page pixels."""
    entries: list[dict[str, Any]] = []
    for block in blocks:
        kind = str(block.get("type") or "")
        if kind == "heading":
            label = "doc_title" if int(block.get("level") or 2) <= 1 else "paragraph_title"
        else:
            label = _LABELS.get(kind, "text")
        entries.append(
            {
                "block_label": label,
                "block_content": str(block.get("text") or ""),
                "block_bbox": _pixels(block.get("box"), width_px, height_px),
            }
        )
    return {"parsing_res_list": entries}


def _pixels(box: Any, width_px: float, height_px: float) -> list[float] | None:
    """A valid box scaled to pixels. A missing or impossible box stays unknown."""
    try:
        x0, y0, x1, y1 = (min(max(float(value), 0.0), _SCALE) for value in list(box)[:4])
    except (TypeError, ValueError):
        return None
    if len(box) < 4 or x1 <= x0 or y1 <= y0:
        return None
    return [
        x0 / _SCALE * width_px,
        y0 / _SCALE * height_px,
        x1 / _SCALE * width_px,
        y1 / _SCALE * height_px,
    ]
