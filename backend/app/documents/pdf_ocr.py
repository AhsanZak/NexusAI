"""Run OCR for scanned PDF pages in the separate OCR environment, one page result at a time."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.documents.pdf_structure import normalize_pp, normalize_vl, open_pdf

MARKER = "@@RESULT@@ "
WORKER = Path(__file__).resolve().parents[2] / "ocr_worker" / "worker.py"
_READER_LIMIT = 1 << 26
_ERROR_TAIL = 400
ENGINES = {"paddleocr-vl", "pp-ocr"}


class OcrUnavailable(Exception):
    """The OCR environment is missing or misconfigured, so scanned pages cannot be read."""


@dataclass(frozen=True)
class OcrPage:
    number: int
    blocks: list[dict[str, Any]] | None
    error: str | None
    seconds: float


PageHandler = Callable[[OcrPage], Awaitable[None]]


def worker_command(settings: Settings) -> list[str]:
    python = settings.ocr_python_path
    if not python.is_file():
        raise OcrUnavailable(
            f"The OCR environment was not found at {python}. "
            "Run backend/ocr_worker/setup.sh to install it."
        )
    return [str(python), str(WORKER)]


def normalize(engine: str, raw: dict[str, Any], scale: float) -> list[dict[str, Any]]:
    return normalize_vl(raw, scale) if engine == "paddleocr-vl" else normalize_pp(raw, scale)


async def run_ocr(
    data: bytes,
    pages: list[int],
    settings: Settings,
    on_page: PageHandler,
    command: list[str] | None = None,
) -> None:
    """Render the pages, start the worker, and give every page to on_page, read or failed."""
    engine = settings.pdf_ocr_engine
    if engine not in ENGINES:
        raise OcrUnavailable(f"Unknown OCR engine: {engine}")
    base = command if command is not None else worker_command(settings)
    pending = set(pages)
    reason: str | None = None
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        scales = await asyncio.to_thread(_render, data, pages, settings.pdf_ocr_dpi, root)
        manifest = root / "manifest.json"
        entries = [{"page": number, "image": str(root / f"page-{number}.png")} for number in pages]
        manifest.write_text(json.dumps({"pages": entries}), encoding="utf-8")
        with (root / "stderr.log").open("wb") as errors:
            process = await asyncio.create_subprocess_exec(
                *base,
                "--engine",
                engine,
                "--device",
                settings.pdf_ocr_device,
                "--manifest",
                str(manifest),
                stdout=asyncio.subprocess.PIPE,
                stderr=errors,
                limit=_READER_LIMIT,
                env={**os.environ, "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True"},
            )
            reason = await _collect(process, pending, scales, engine, settings, on_page)
        tail = (root / "stderr.log").read_bytes()[-_ERROR_TAIL:].decode("utf-8", "replace")
    for number in sorted(pending):
        message = reason or (
            f"The OCR worker stopped before reading this page (exit code {process.returncode})."
        )
        detail = " ".join(tail.split())
        await on_page(OcrPage(number, None, f"{message} {detail}".strip(), 0.0))


def _render(data: bytes, pages: list[int], dpi: int, root: Path) -> dict[int, float]:
    scales: dict[int, float] = {}
    document = open_pdf(data)
    try:
        for number in pages:
            page = document[number - 1]
            pixmap = page.get_pixmap(dpi=dpi)
            pixmap.save(str(root / f"page-{number}.png"))
            scales[number] = pixmap.width / page.rect.width
    finally:
        document.close()
    return scales


async def _collect(
    process: asyncio.subprocess.Process,
    pending: set[int],
    scales: dict[int, float],
    engine: str,
    settings: Settings,
    on_page: PageHandler,
) -> str | None:
    """Read result lines until every page is done. Returns why it stopped early, if it did."""
    assert process.stdout is not None
    timeout = settings.pdf_ocr_start_timeout_seconds
    reason: str | None = None
    try:
        while pending:
            line = await asyncio.wait_for(process.stdout.readline(), timeout)
            if not line:
                break
            payload = _parse(line)
            if payload is None:
                continue
            if "event" in payload:
                if payload["event"] == "ready":
                    timeout = settings.pdf_ocr_page_timeout_seconds
                continue
            number = payload.get("page")
            if number not in pending:
                continue
            pending.discard(number)
            await on_page(_page(payload, engine, scales[number]))
    except TimeoutError:
        reason = f"OCR gave no result within {int(timeout)} seconds."
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    return reason


def _parse(line: bytes) -> dict[str, Any] | None:
    text = line.decode("utf-8", "replace")
    if not text.startswith(MARKER):
        return None
    try:
        loaded = json.loads(text[len(MARKER) :])
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _page(payload: dict[str, Any], engine: str, scale: float) -> OcrPage:
    number = int(payload["page"])
    if not payload.get("ok"):
        return OcrPage(number, None, str(payload.get("error") or "OCR failed."), 0.0)
    try:
        blocks = normalize(engine, payload["raw"], scale)
    except Exception as exc:
        return OcrPage(
            number, None, f"The OCR result could not be read ({type(exc).__name__}).", 0.0
        )
    return OcrPage(number, blocks, None, float(payload.get("seconds") or 0.0))
