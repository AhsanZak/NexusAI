"""Run OCR for scanned PDF pages in the separate OCR environment, one page result at a time."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf

from app.core.config import Settings
from app.documents import pdf_ocr_ollama
from app.documents.pdf_structure import normalize_pp, normalize_vl, open_pdf

MARKER = "@@RESULT@@ "
WORKER = Path(__file__).resolve().parents[2] / "ocr_worker" / "worker.py"
_READER_LIMIT = 1 << 26
_ERROR_TAIL = 400
ENGINES = {"paddleocr-vl", "pp-ocr", pdf_ocr_ollama.ENGINE}


def scratch_dir() -> Path:
    """Disk space for OCR work. The system temp folder is often a small RAM disk, and the
    OCR model alone is a download of almost 2 GB, so the worker must not depend on it."""
    folder = Path(__file__).resolve().parents[3] / "data" / "documents" / "ocr-scratch"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


class OcrUnavailable(Exception):
    """The OCR environment is missing or misconfigured, so scanned pages cannot be read."""


@dataclass(frozen=True)
class OcrPage:
    number: int
    blocks: list[dict[str, Any]] | None
    error: str | None
    seconds: float
    note: str | None = None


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
    if engine == pdf_ocr_ollama.ENGINE:
        await _run_ollama(data, pages, settings, on_page)
        return
    base = command if command is not None else worker_command(settings)
    pending = set(pages)
    reason: str | None = None
    scratch = scratch_dir()
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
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
                env={
                    **os.environ,
                    "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
                    "TMPDIR": str(scratch),
                },
            )
            reason = await _collect(process, pending, scales, engine, settings, on_page)
        tail = (root / "stderr.log").read_bytes()[-_ERROR_TAIL:].decode("utf-8", "replace")
    for number in sorted(pending):
        message = reason or (
            f"The OCR worker stopped before reading this page (exit code {process.returncode})."
        )
        detail = " ".join(tail.split())
        await on_page(OcrPage(number, None, f"{message} {detail}".strip(), 0.0))


async def _run_ollama(
    data: bytes, pages: list[int], settings: Settings, on_page: PageHandler
) -> None:
    """Read the pages one by one with a vision model on the Ollama server."""
    for number in pages:
        started = time.monotonic()
        try:
            png, width, height, scale = await asyncio.to_thread(
                _render_one, data, number, settings.pdf_ocr_dpi
            )
            blocks, note = await _read_ollama_page(png, settings)
            raw = pdf_ocr_ollama.parsing_result(blocks, width, height)
            result = OcrPage(
                number,
                normalize_vl(raw, scale, pdf_ocr_ollama.ENGINE),
                None,
                round(time.monotonic() - started, 1),
                note,
            )
        except pdf_ocr_ollama.OllamaOcrUnavailable as exc:
            raise OcrUnavailable(str(exc)) from exc
        except pdf_ocr_ollama.OllamaOcrPageError as exc:
            result = OcrPage(number, None, str(exc), 0.0)
        except Exception as exc:
            result = OcrPage(
                number, None, f"The OCR result could not be read ({type(exc).__name__}).", 0.0
            )
        await on_page(result)


async def _read_ollama_page(
    png: bytes, settings: Settings
) -> tuple[list[dict[str, Any]], str | None]:
    """The page's blocks, and a note when the first model could not read it.

    No single vision model reads every script: one answers a page of Chinese with three empty
    picture blocks, another runs out of output on Arabic. A page the first model fails, or
    answers with no text at all, is read by the second model, and the page says that it was.
    """
    first, second = settings.pdf_ocr_ollama_model, settings.pdf_ocr_ollama_fallback_model.strip()

    def ask(model: str) -> Awaitable[list[dict[str, Any]]]:
        return pdf_ocr_ollama.read_page(
            png,
            base_url=settings.ollama_base_url,
            model=model,
            timeout=settings.pdf_ocr_page_timeout_seconds,
        )

    blocks: list[dict[str, Any]] | None = None
    failure: pdf_ocr_ollama.OllamaOcrPageError | None = None
    try:
        blocks = await ask(first)
    except pdf_ocr_ollama.OllamaOcrPageError as exc:
        failure = exc
    if blocks is not None and _has_text(blocks):
        return blocks, None
    if not second or second == first:
        if failure is not None:
            raise failure
        return blocks or [], None
    problem = f"{first}: {failure}" if failure is not None else f"{first} found no text on it"
    try:
        retry = await ask(second)
    except (pdf_ocr_ollama.OllamaOcrPageError, pdf_ocr_ollama.OllamaOcrUnavailable) as exc:
        if blocks is None:
            raise pdf_ocr_ollama.OllamaOcrPageError(f"{problem} | {second}: {exc}") from exc
        return blocks, f"{second} could not be asked about this page: {exc}"
    if _has_text(retry) or blocks is None:
        return retry, f"Read by {second} because {problem}."
    return blocks, None


def _has_text(blocks: list[dict[str, Any]]) -> bool:
    return any(str(block.get("text") or "").strip() for block in blocks)


def _render_one(data: bytes, number: int, dpi: int) -> tuple[bytes, int, int, float]:
    document = open_pdf(data)
    try:
        page = document[number - 1]
        longest = max(page.rect.width, page.rect.height)
        zoom = min(dpi / 72, pdf_ocr_ollama.MAX_SIDE_PX / longest)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
        return pixmap.tobytes("png"), pixmap.width, pixmap.height, pixmap.width / page.rect.width
    finally:
        document.close()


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
