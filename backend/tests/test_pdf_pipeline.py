"""PDF inspection, native structure, OCR runner, page-aware chunks, enrichment and the job."""

import asyncio
import base64
import json
import sys
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest
from PIL import Image, ImageDraw

from app.api import library as library_api
from app.core.config import get_settings
from app.documents import pdf_ocr, pdf_store
from app.documents.extract import EmptyDocument, UnsupportedFile, extract_upload
from app.documents.pdf_inspect import inspect_document
from app.documents.pdf_ocr import OcrPage, OcrUnavailable, run_ocr
from app.documents.pdf_structure import (
    PdfUnreadable,
    apply_ocr_page,
    build_structure,
    fail_ocr_page,
    headings,
    pending_pages,
    render_text,
    summarize,
    tables,
)
from app.documents.vectors import chunk_text
from app.services import library, pdf_enrichment, pdf_pipeline

TABLE = [
    ["Region", "Units", "Revenue"],
    ["North", "400", "1200.50"],
    ["South", "850", "2300.00"],
]
BODY = [
    "The company shipped 1,250 units in the period.",
    "Revenue grew steadily across all regions this year.",
    "Costs were controlled by the operations team.",
]


def _digital(pages: int = 4, table_page: int = 2) -> bytes:
    document = pymupdf.open()
    for number in range(1, pages + 1):
        page = document.new_page()
        page.insert_text((72, 30), "ACME Annual Report", fontsize=9)
        page.insert_text((72, 780), f"Page {number}", fontsize=9)
        page.insert_text((72, 90), f"Section {number} Overview", fontsize=20)
        y = 130
        for line in BODY:
            page.insert_text((72, y), line, fontsize=11)
            y += 16
        if number == table_page:
            for r, row in enumerate(TABLE):
                for c, cell in enumerate(row):
                    box = pymupdf.Rect(72 + c * 120, 300 + r * 24, 72 + (c + 1) * 120, 324 + r * 24)
                    page.draw_rect(box, width=0.8)
                    page.insert_text((box.x0 + 4, box.y0 + 16), cell, fontsize=10)
    return document.tobytes()


def _scan_image(text: str) -> bytes:
    image = Image.new("RGB", (1240, 1754), "white")
    ImageDraw.Draw(image).text((100, 100), text, fill="black")
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _mixed() -> bytes:
    """Page 1 digital, page 2 a full-page scan with no text, page 3 blank."""
    document = pymupdf.open()
    first = document.new_page()
    first.insert_text((72, 90), "Digital cover page with plenty of selectable words in it.")
    second = document.new_page()
    second.insert_image(second.rect, stream=_scan_image("scanned words"))
    document.new_page()
    return document.tobytes()


def _scanned(pages: int) -> bytes:
    document = pymupdf.open()
    for number in range(pages):
        page = document.new_page()
        page.insert_image(page.rect, stream=_scan_image(f"scan {number}"))
    return document.tobytes()


# --- inspection and native structure --------------------------------------------------------


def test_each_page_is_routed_by_what_it_really_contains() -> None:
    pages = {page["page"]: page for page in inspect_document(pymupdf.open(stream=_mixed()))}
    assert (pages[1]["kind"], pages[1]["route"]) == ("digital", "native")
    assert (pages[2]["kind"], pages[2]["route"]) == ("scanned", "ocr")
    assert (pages[3]["kind"], pages[3]["route"]) == ("blank", "none")
    assert pages[2]["characters"] == 0
    assert pages[2]["images"] == 1
    assert pages[1]["width"] == pytest.approx(595, abs=2)
    assert pages[1]["height"] == pytest.approx(842, abs=2)


def test_native_structure_keeps_headings_tables_order_and_coordinates() -> None:
    structure = build_structure(_digital())
    assert summarize(structure)["complete"] is True
    assert [item["text"] for item in headings(structure)] == [
        f"Section {n} Overview" for n in (1, 2, 3, 4)
    ]
    [found] = tables(structure)
    assert found["page"] == 2
    assert found["rows"] == TABLE
    for page in structure["pages"]:
        orders = [block["order"] for block in page["blocks"]]
        assert orders == sorted(orders)
        tops = [
            block["bbox"][1]
            for block in page["blocks"]
            if block["type"] in {"heading", "paragraph"}
        ]
        assert tops == sorted(tops)
        for block in page["blocks"]:
            x0, y0, x1, y1 = block["bbox"]
            assert 0 <= x0 < x1 <= page["width"] + 1
            assert 0 <= y0 < y1 <= page["height"] + 1


def test_repeated_headers_and_page_numbers_are_kept_in_the_structure_but_not_the_text() -> None:
    structure = build_structure(_digital())
    types = {block["type"] for page in structure["pages"] for block in page["blocks"]}
    assert {"header", "page_number"} <= types
    text = render_text(structure)
    assert "ACME Annual Report" not in text
    assert "Page 3\n" not in text.replace("## Page 3", "")


def _short_pdf(footers: list[str], body_number: str | None = None) -> bytes:
    document = pymupdf.open()
    for footer in footers:
        page = document.new_page()
        page.insert_text((72, 90), "A short report with enough words to count as digital text.")
        if body_number is not None:
            page.insert_text((72, 300), body_number)
        page.insert_text((290, 800), footer, fontsize=9)
    return document.tobytes()


def test_a_page_number_is_recognised_in_a_short_document_without_repetition() -> None:
    structure = build_structure(_short_pdf(["Page 1", "2 of 2"]))
    kinds = [[block["type"] for block in page["blocks"]] for page in structure["pages"]]
    assert kinds == [["paragraph", "page_number"], ["paragraph", "page_number"]]
    text = render_text(structure)
    assert "Page 1" not in text.replace("## Page 1", "")
    assert "2 of 2" not in text


def test_a_margin_number_that_is_not_this_pages_number_is_kept_as_content() -> None:
    structure = build_structure(_short_pdf(["7", "Page 9"]))
    text = render_text(structure)
    assert "7" in text and "Page 9" in text
    assert all(
        block["type"] != "page_number" for page in structure["pages"] for block in page["blocks"]
    )


def test_a_bare_number_in_the_body_that_equals_the_page_number_is_kept() -> None:
    structure = build_structure(_short_pdf(["Page 1"], body_number="1"))
    body = [block for block in structure["pages"][0]["blocks"] if block["type"] != "page_number"]
    assert any(block["text"].strip() == "1" for block in body)


def test_the_rendered_text_loses_no_body_line_and_no_table_cell() -> None:
    text = render_text(build_structure(_digital()))
    for number in range(1, 5):
        assert f"## Page {number}" in text
        assert f"Section {number} Overview" in text
    assert text.count(BODY[0]) == 4
    for row in TABLE:
        for cell in row:
            assert cell in text


def test_a_scanned_page_is_pending_and_the_text_says_so() -> None:
    structure = build_structure(_mixed())
    assert pending_pages(structure) == [2]
    assert structure["pages"][1]["status"] == "pending"
    text = render_text(structure)
    assert "has not been recognised yet" in text
    assert "No text on this page" in text
    assert summarize(structure)["complete"] is False
    assert extract_upload("scan.pdf", _scanned(2)).text.count("not been recognised") == 2


def test_a_pdf_that_cannot_be_opened_is_refused_not_emptied() -> None:
    with pytest.raises(PdfUnreadable):
        build_structure(b"not a pdf")
    with pytest.raises(UnsupportedFile):
        extract_upload("broken.pdf", b"%PDF-1.4 broken")
    blank = pymupdf.open()
    blank.new_page()
    with pytest.raises(EmptyDocument):
        extract_upload("blank.pdf", blank.tobytes())


# --- OCR result handling --------------------------------------------------------------------


def test_an_ocr_page_replaces_the_pending_page_and_keeps_its_coordinates() -> None:
    structure = build_structure(_scanned(1))
    blocks = pdf_ocr.normalize(
        "pp-ocr",
        {
            "rec_texts": ["Invoice 4471", "Total 90.00"],
            "rec_boxes": [[100, 200, 400, 240], [100, 900, 400, 940]],
        },
        2.0,
    )
    apply_ocr_page(structure, 1, blocks, "pp-ocr", 3.2)
    page = structure["pages"][0]
    assert page["status"] == "ready"
    assert page["source"] == "pp-ocr"
    assert [block["bbox"] for block in page["blocks"]] == [
        [50.0, 100.0, 200.0, 120.0],
        [50.0, 450.0, 200.0, 470.0],
    ]
    text = render_text(structure)
    assert "Invoice 4471" in text and "Total 90.00" in text
    assert pending_pages(structure) == []


def test_ocr_lines_that_follow_each_other_become_one_paragraph_in_reading_order() -> None:
    raw = {
        "rec_texts": ["second line of it", "A distant line", "first line of the paragraph"],
        "rec_boxes": [[100, 250, 500, 290], [100, 900, 500, 940], [100, 200, 500, 240]],
    }
    blocks = pdf_ocr.normalize("pp-ocr", raw, 1.0)
    assert [block["text"] for block in blocks] == [
        "first line of the paragraph second line of it",
        "A distant line",
    ]
    assert blocks[0]["bbox"] == [100.0, 200.0, 500.0, 290.0]


def test_a_failed_ocr_page_stays_listed_and_is_written_into_the_text() -> None:
    structure = build_structure(_scanned(1))
    fail_ocr_page(structure, 1, "worker crashed")
    assert pending_pages(structure) == [1]
    assert "could not be read: worker crashed" in render_text(structure)
    assert summarize(structure)["ocr_failed"] == 1


# --- OCR runner with a stand-in worker process ---------------------------------------------

FAKE_WORKER = """
import argparse, json, sys, time
parser = argparse.ArgumentParser()
parser.add_argument("--engine"); parser.add_argument("--device"); parser.add_argument("--manifest")
args = parser.parse_args()
pages = json.load(open(args.manifest))["pages"]
def emit(payload):
    sys.stdout.write("@@RESULT@@ " + json.dumps(payload) + "\\n"); sys.stdout.flush()
print("log line that is not a result")
emit({"event": "ready"})
for item in pages:
    number = item["page"]
    if number == 2:
        emit({"page": 2, "ok": False, "error": "engine refused this page"})
    elif number == 3:
        sys.stderr.write("boom"); sys.exit(3)
    elif number == 4:
        time.sleep(30)
    else:
        emit({"page": number, "ok": True, "seconds": 1.5,
              "raw": {"rec_texts": ["page %d text" % number], "rec_boxes": [[100, 200, 400, 240]]}})
"""


def _ocr_settings(**changes: Any):
    base = {
        "pdf_ocr_engine": "pp-ocr",
        "pdf_ocr_dpi": 144,
        "pdf_ocr_start_timeout_seconds": 20,
        "pdf_ocr_page_timeout_seconds": 20,
    }
    return get_settings().model_copy(update=base | changes)


def _run_fake(tmp_path: Path, pages: list[int], total: int, **changes: Any) -> dict[int, OcrPage]:
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER)
    results: dict[int, OcrPage] = {}

    async def collect(result: OcrPage) -> None:
        results[result.number] = result

    asyncio.run(
        run_ocr(
            _scanned(total), pages, _ocr_settings(**changes), collect, [sys.executable, str(script)]
        )
    )
    return results


def test_the_runner_reads_pages_ignores_log_lines_and_reports_a_page_error(tmp_path: Path) -> None:
    results = _run_fake(tmp_path, [1, 2], 2)
    assert results[1].blocks is not None and results[1].blocks[0]["text"] == "page 1 text"
    assert results[1].blocks[0]["bbox"] == [50.0, 100.0, 200.0, 120.0]
    assert results[1].seconds == 1.5
    assert results[2].blocks is None
    assert results[2].error == "engine refused this page"


def test_a_worker_that_dies_fails_every_unfinished_page_with_its_stderr(tmp_path: Path) -> None:
    results = _run_fake(tmp_path, [1, 3, 5], 5)
    assert results[1].blocks is not None
    assert results[3].blocks is None and results[5].blocks is None
    assert "exit code 3" in (results[3].error or "") and "boom" in (results[3].error or "")
    assert set(results) == {1, 3, 5}


def test_a_worker_that_hangs_is_stopped_and_the_page_is_failed(tmp_path: Path) -> None:
    results = _run_fake(tmp_path, [4], 4, pdf_ocr_page_timeout_seconds=1)
    assert results[4].blocks is None
    assert "no result within 1 seconds" in (results[4].error or "")


ECHO_WORKER = """
import argparse, json, os, sys
parser = argparse.ArgumentParser()
parser.add_argument("--engine"); parser.add_argument("--device"); parser.add_argument("--manifest")
args = parser.parse_args()
pages = json.load(open(args.manifest))["pages"]
sys.stdout.write("@@RESULT@@ " + json.dumps({"event": "ready"}) + "\\n")
for item in pages:
    seen = [os.environ.get("TMPDIR"), os.path.dirname(item["image"])]
    sys.stdout.write("@@RESULT@@ " + json.dumps({"page": item["page"], "ok": True, "seconds": 0.1,
        "raw": {"rec_texts": seen, "rec_boxes": [[0, 0, 10, 10], [0, 20, 10, 30]]}}) + "\\n")
    sys.stdout.flush()
"""


def test_the_worker_and_its_renders_use_disk_scratch_not_the_system_temp_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A small RAM-backed /tmp filled up while the OCR model downloaded, and the worker hung.
    scratch = tmp_path / "scratch"
    monkeypatch.setattr("app.documents.pdf_ocr.scratch_dir", lambda: scratch.mkdir() or scratch)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "small-ram-disk"))
    script = tmp_path / "echo_worker.py"
    script.write_text(ECHO_WORKER)
    results: dict[int, OcrPage] = {}

    async def collect(result: OcrPage) -> None:
        results[result.number] = result

    asyncio.run(run_ocr(_scanned(1), [1], _ocr_settings(), collect, [sys.executable, str(script)]))
    assert results[1].blocks is not None, results[1].error
    worker_temp, render_folder = (block["text"] for block in results[1].blocks)
    assert worker_temp == str(scratch)
    assert Path(render_folder).parent == scratch
    assert list(scratch.iterdir()) == [], "the render folder is removed when OCR finishes"


def test_a_missing_ocr_environment_is_reported_not_hidden(tmp_path: Path) -> None:
    settings = _ocr_settings(pdf_ocr_python=str(tmp_path / "missing" / "python"))
    with pytest.raises(OcrUnavailable, match="OCR environment was not found"):
        asyncio.run(run_ocr(_scanned(1), [1], settings, _never))
    with pytest.raises(OcrUnavailable, match="Unknown OCR engine"):
        asyncio.run(run_ocr(_scanned(1), [1], _ocr_settings(pdf_ocr_engine="nope"), _never))


async def _never(_result: OcrPage) -> None:
    raise AssertionError("no page should be reported")


# --- page-aware chunks ----------------------------------------------------------------------


def test_chunks_name_their_page_and_section_and_never_cross_a_page() -> None:
    text = render_text(build_structure(_digital(pages=3)))
    chunks = chunk_text(text, size=200)
    assert chunks[0].startswith("[Page 1 · Section 1 Overview]\n")
    assert any(
        chunk.startswith("[Page 2 · Section 2 Overview]\n") and "| North |" in chunk
        for chunk in chunks
    )
    for chunk in chunks:
        label, _, body = chunk.partition("\n")
        number = label.split()[1].rstrip("]")
        assert f"Section {number} Overview" in chunk
        others = {"1", "2", "3"} - {number}
        assert not any(f"Section {other} Overview" in body for other in others)
    assert all(len(chunk) <= 200 or "| --- |" in chunk for chunk in chunks)


def test_a_long_page_keeps_the_section_heading_on_its_later_chunks() -> None:
    long_page = "## Page 7\n\n### Warranty terms\n\n" + "\n\n".join(
        f"Clause {n} " + "word " * 40 for n in range(8)
    )
    chunks = chunk_text(long_page, size=300)
    assert len(chunks) > 2
    assert all(chunk.startswith("[Page 7 · Warranty terms]\n") for chunk in chunks)
    joined = "\n".join(chunks)
    assert all(f"Clause {n} " in joined for n in range(8))


def test_text_without_page_markers_is_chunked_exactly_as_before() -> None:
    text = "\n\n".join(f"Paragraph {n} " + "word " * 30 for n in range(10))
    chunks = chunk_text(text, size=200)
    assert not any(chunk.startswith("[Page") for chunk in chunks)
    assert "## Page" not in "".join(chunks)


# --- the job: OCR, text, index, profile -----------------------------------------------------


class _Store:
    """Stands in for the database tables the job writes to."""

    def __init__(self, tmp_path: Path, document: SimpleNamespace) -> None:
        self.tmp_path = tmp_path
        self.document = document
        self.chunks: list[tuple[int, str, list[float]]] = []
        self.extractor = ""
        self.model = ""
        self.profiles: list[str] = []


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Store:
    monkeypatch.setattr(pdf_store, "upload_dir", lambda: tmp_path)
    document = SimpleNamespace(
        id=uuid.uuid4(),
        filename="scan.pdf",
        storage_name="stored-scan.pdf",
        extracted_text="",
        created_at=None,
    )
    state = _Store(tmp_path, document)

    async def update_text(_id: uuid.UUID, text: str, extractor: str) -> None:
        document.extracted_text, state.extractor = text, extractor

    async def replace(
        _id: uuid.UUID, _kind: str, rows: list[tuple[int, str, list[float]]], model: str
    ) -> None:
        state.chunks = rows
        state.model = model

    async def get(_id: uuid.UUID) -> SimpleNamespace:
        return document

    async def embed(texts: list[str], **_kwargs: Any) -> list[list[float]]:
        return [[float(len(text)), 1.0] for text in texts]

    monkeypatch.setattr(pdf_pipeline, "update_document_text", update_text)
    monkeypatch.setattr(pdf_pipeline, "replace_chunks", replace)
    monkeypatch.setattr(pdf_pipeline, "get_document", get)
    monkeypatch.setattr(pdf_pipeline, "embed_texts", embed)
    return state


def _stored(store: _Store, data: bytes) -> dict[str, Any]:
    (store.tmp_path / store.document.storage_name).write_bytes(data)
    structure = build_structure(data)
    structure["index"] = {"status": "ready", "chunks": 0, "embedded": 0, "error": None}
    pdf_store.write_sidecar(store.document.storage_name, pdf_store.STRUCTURE, structure)
    store.document.extracted_text = render_text(structure)
    return structure


def _run_job(store: _Store, monkeypatch: pytest.MonkeyPatch, settings: Any) -> None:
    script = store.tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER)

    async def with_fake(data: bytes, pages: list[int], active: Any, on_page: Any) -> None:
        await run_ocr(data, pages, active, on_page, [sys.executable, str(script)])

    monkeypatch.setattr(pdf_pipeline, "run_ocr", with_fake)
    refreshed = store.profiles
    asyncio.run(
        pdf_pipeline.process_pages(
            store.document.id,
            store.document.storage_name,
            settings,
            lambda _doc, _data, text: refreshed.append(text),
        )
    )


def test_the_job_reads_every_scanned_page_then_rebuilds_the_text_and_index(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored(store, _scanned(1))
    _run_job(store, monkeypatch, _ocr_settings())
    saved = pdf_store.read_sidecar(store.document.storage_name, pdf_store.STRUCTURE)
    assert saved is not None
    assert saved["ocr"]["status"] == "done"
    assert saved["pages"][0]["status"] == "ready"
    assert "page 1 text" in store.document.extracted_text
    assert store.extractor == "pymupdf+pp-ocr"
    assert store.chunks and store.chunks[0][1].startswith("[Page 1]")
    assert store.model == get_settings().ollama_embed_model
    assert saved["index"] == {
        "status": "ready",
        "chunks": len(store.chunks),
        "embedded": len(store.chunks),
        "error": None,
    }
    assert store.profiles == [store.document.extracted_text]


def test_a_partly_failed_ocr_run_is_partial_and_names_the_page(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored(store, _scanned(2))
    _run_job(store, monkeypatch, _ocr_settings())
    saved = pdf_store.read_sidecar(store.document.storage_name, pdf_store.STRUCTURE)
    assert saved is not None
    assert saved["ocr"]["status"] == "partial"
    assert [page["status"] for page in saved["pages"]] == ["ready", "failed"]
    assert saved["pages"][1]["error"] == "engine refused this page"
    assert "could not be read: engine refused this page" in store.document.extracted_text
    assert "page 1 text" in store.document.extracted_text
    view = pdf_pipeline.view(store.document)
    assert view is not None and view["complete"] is False
    assert view["summary"]["ocr_failed"] == 1


def test_an_interrupted_job_is_shown_as_interrupted_and_can_be_started_again(
    store: _Store,
) -> None:
    structure = _stored(store, _scanned(1))
    structure["ocr"]["status"] = "running"
    pdf_store.write_sidecar(store.document.storage_name, pdf_store.STRUCTURE, structure)
    view = pdf_pipeline.view(store.document)
    assert view is not None and view["ocr"]["status"] == "interrupted"
    assert view["running"] is False


def test_a_failed_embedding_is_recorded_on_the_index_not_hidden(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.documents.ollama_embed import EmbeddingError

    async def broken(_texts: list[str], **_kwargs: Any) -> list[list[float]]:
        raise EmbeddingError("embedding service is down")

    monkeypatch.setattr(pdf_pipeline, "embed_texts", broken)
    _stored(store, _scanned(1))
    _run_job(store, monkeypatch, _ocr_settings())
    saved = pdf_store.read_sidecar(store.document.storage_name, pdf_store.STRUCTURE)
    assert saved is not None
    assert saved["index"]["status"] == "failed"
    assert "embedding service is down" in saved["index"]["error"]
    view = pdf_pipeline.view(store.document)
    assert view is not None and view["complete"] is False


# --- enrichment -----------------------------------------------------------------------------


def _enrich(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, Any],
    embed_ok: bool = True,
) -> dict[str, Any]:
    _stored(store, _digital(pages=2))
    settings = get_settings()

    async def ask(system: str, _body: str, _settings: Any) -> dict[str, Any]:
        key = (
            "classify"
            if system == pdf_enrichment._CLASSIFY
            else "table"
            if system == pdf_enrichment._TABLE
            else "section"
        )
        reply = replies[key]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def embed(texts: list[str], **_kwargs: Any) -> list[list[float]]:
        if not embed_ok:
            raise pdf_enrichment.EmbeddingError("embedding service is down")
        return [[1.0, float(len(text))] for text in texts]

    monkeypatch.setattr(pdf_enrichment, "_ask", ask)
    monkeypatch.setattr(pdf_enrichment, "embed_texts", embed)
    monkeypatch.setattr(pdf_enrichment, "get_document", _return(store.document))
    asyncio.run(
        pdf_enrichment.enrich_document(store.document.id, store.document.storage_name, settings)
    )
    state = pdf_store.read_sidecar(store.document.storage_name, pdf_store.ENRICHMENT)
    assert state is not None
    return state


def _return(value: Any):
    async def inner(_id: uuid.UUID) -> Any:
        return value

    return inner


GOOD = {
    "classify": {"title": "ACME Annual Report", "document_type": "report", "domain": "operations"},
    "section": {
        "summary": "The company shipped units and controlled costs.",
        "glossary": [{"term": "operations team", "definition": "The group controlling costs."}],
        "key_facts": [{"fact": "The company shipped 1,250 units.", "page": 1}],
        "relationships": [
            {"subject": "operations team", "relation": "controlled", "object": "Costs", "page": 1}
        ],
    },
    "table": {"explanation": "North shipped 400 units and South shipped 850 units."},
}


def test_enrichment_keeps_only_notes_the_source_supports(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = json.loads(json.dumps(GOOD))
    bad["section"]["glossary"].append({"term": "blockchain", "definition": "Not in the text."})
    bad["section"]["key_facts"] += [
        {"fact": "Profit reached 9,999 units.", "page": 1},
        {"fact": "Something on a page that does not exist.", "page": 99},
    ]
    bad["section"]["relationships"].append(
        {"subject": "operations team", "relation": "owns", "object": "Atlantis", "page": 1}
    )
    bad["table"] = {"explanation": "North shipped 777 units."}
    state = _enrich(store, monkeypatch, bad)
    assert state["provenance"] == "llm_inferred"
    assert {entry["term"] for entry in state["glossary"]} == {"operations team"}
    assert state["dropped"]["glossary"] >= 1
    assert state["dropped"]["relationships"] >= 1
    assert state["dropped"]["key_facts"] >= 1
    grounded = {fact["fact"]: fact["grounded"] for fact in state["key_facts"]}
    assert grounded["The company shipped 1,250 units."] is True
    assert grounded["Profit reached 9,999 units."] is False
    assert all(table["grounded"] is False for table in state["tables"])
    indexed = " ".join(item["text"] for item in state["items"])
    assert "9,999" not in indexed and "777" not in indexed and "Atlantis" not in indexed
    assert "1,250" in indexed
    assert state["status"] == "ready"
    assert state["source_complete"] is True


def test_a_failed_model_call_is_recorded_per_item_and_the_status_is_partial(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = dict(GOOD) | {
        "table": pdf_enrichment.EnrichmentError("The model call failed: timeout")
    }
    state = _enrich(store, monkeypatch, replies)
    assert state["status"] == "partial"
    assert any(
        item["item"].startswith("table ") and "timeout" in item["error"] for item in state["errors"]
    )
    assert state["sections"] and state["classification"]["title"] == "ACME Annual Report"


def test_a_failed_embedding_makes_the_enrichment_partial_not_ready(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _enrich(store, monkeypatch, GOOD, embed_ok=False)
    assert state["index"]["status"] == "failed"
    assert state["status"] == "partial"
    assert any(item["item"] == "index" for item in state["errors"])
    assert state["items"] == []


def test_enrichment_of_a_document_with_unread_pages_says_the_source_was_incomplete(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored(store, _mixed())
    monkeypatch.setattr(pdf_enrichment, "_ask", _return_ask(GOOD))
    monkeypatch.setattr(pdf_enrichment, "embed_texts", _embed)
    monkeypatch.setattr(pdf_enrichment, "get_document", _return(store.document))
    asyncio.run(
        pdf_enrichment.enrich_document(
            store.document.id, store.document.storage_name, get_settings()
        )
    )
    state = pdf_store.read_sidecar(store.document.storage_name, pdf_store.ENRICHMENT)
    assert state is not None and state["source_complete"] is False


def _return_ask(replies: dict[str, Any]):
    async def ask(system: str, _body: str, _settings: Any) -> dict[str, Any]:
        key = (
            "classify"
            if system == pdf_enrichment._CLASSIFY
            else "table"
            if system == pdf_enrichment._TABLE
            else "section"
        )
        return replies[key]

    return ask


async def _embed(texts: list[str], **_kwargs: Any) -> list[list[float]]:
    return [[1.0, float(len(text))] for text in texts]


def test_chat_uses_enrichment_notes_only_while_the_text_is_unchanged(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enrich(store, monkeypatch, GOOD)
    settings = get_settings()
    name = store.document.storage_name
    current = store.document.extracted_text
    found = asyncio.run(pdf_enrichment.context_for(name, "units shipped", current, settings))
    assert found.used > 0 and "written by a language model" in found.text
    assert "ACME Annual Report" in found.text
    stale = asyncio.run(
        pdf_enrichment.context_for(name, "units shipped", current + " edited", settings)
    )
    assert stale.text == "" and "out of date" in (stale.note or "")


def test_enrichment_context_is_empty_for_a_failed_run(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_store.write_sidecar("nothing.pdf", pdf_store.ENRICHMENT, {"status": "failed"})
    found = asyncio.run(pdf_enrichment.context_for("nothing.pdf", "q", "text", get_settings()))
    assert (found.text, found.used) == ("", 0)


# --- upload and chat wiring -----------------------------------------------------------------


def test_chat_context_for_a_pdf_lists_unread_pages_and_never_calls_them_absent(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.answer_steps import StepLog

    structure = _stored(store, _scanned(2))
    fail_ocr_page(structure, 2, "engine refused this page")
    apply_ocr_page(
        structure,
        1,
        pdf_ocr.normalize("pp-ocr", {"rec_texts": ["x"], "rec_boxes": [[1, 2, 3, 4]]}, 1.0),
        "pp-ocr",
        1,
    )
    pdf_store.write_sidecar(store.document.storage_name, pdf_store.STRUCTURE, structure)

    async def go() -> tuple[str, StepLog]:
        trail = StepLog()
        text = await library._pdf_context(
            store.document, "what is on page 2", get_settings(), trail
        )
        return text, trail

    context, trail = asyncio.run(go())
    assert "Pages 2 of this PDF have no recognised text" in context
    assert "Do not say the document lacks the answer" in context
    assert trail.steps[0]["status"] == "failed"
    assert "Pages 2 were not read" in trail.steps[0]["detail"]


def test_deleting_a_pdf_removes_its_structure_and_enrichment_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(library, "_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(pdf_store, "upload_dir", lambda: tmp_path)
    for name in (
        "a.pdf",
        "a.pdf.structure.json",
        "a.pdf.enrichment.json",
        "a.pdf.intelligence.json",
    ):
        (tmp_path / name).write_text("x")
    library._remove_stored_files("a.pdf")
    assert list(tmp_path.iterdir()) == []


# --- API ------------------------------------------------------------------------------------

OWNER = uuid.uuid4()


def _person(user_id: uuid.UUID, role: str = "member"):
    from app.models.user import User

    return User(id=user_id, email="p@nexusai.local", display_name="P", password_hash="x", role=role)


@pytest.fixture
def api(client, store: _Store, monkeypatch: pytest.MonkeyPatch):
    from app.api.auth import current_user
    from app.repositories import uploads

    store.document.owner_id = OWNER

    async def can_view(_user: Any, _document_id: uuid.UUID) -> None:
        return None

    async def get(_document_id: uuid.UUID) -> SimpleNamespace:
        return store.document

    monkeypatch.setattr(library, "ensure_can_view", can_view)
    monkeypatch.setattr(uploads, "get_document", get)
    client.sign_in = lambda user: client.app.dependency_overrides.__setitem__(
        current_user, lambda: user
    )
    client.sign_in(_person(OWNER))
    yield client
    client.app.dependency_overrides.clear()


def test_the_pdf_view_lists_pages_routes_and_unread_work(api, store: _Store) -> None:
    _stored(store, _mixed())
    body = api.get(f"/api/v1/library/{store.document.id}/pdf").json()
    assert body["can_edit"] is True
    assert [
        (page["page"], page["kind"], page["route"], page["status"]) for page in body["pages"]
    ] == [
        (1, "digital", "native", "ready"),
        (2, "scanned", "ocr", "pending"),
        (3, "blank", "none", "ready"),
    ]
    assert body["summary"]["ocr_pending"] == 1 and body["complete"] is False
    assert isinstance(body["pages"][0]["blocks"], int)


def test_a_viewer_sees_the_pdf_but_cannot_start_processing(api, store: _Store, monkeypatch) -> None:
    _stored(store, _mixed())
    api.sign_in(_person(uuid.uuid4()))
    assert api.get(f"/api/v1/library/{store.document.id}/pdf").json()["can_edit"] is False
    started: list[bool] = []
    monkeypatch.setattr(library_api, "process_pdf", lambda *a, **k: started.append(True) or True)
    assert api.post(f"/api/v1/library/{store.document.id}/pdf/process").status_code == 403
    assert started == []


def test_the_owner_can_retry_pages_or_only_the_enrichment(api, store: _Store, monkeypatch) -> None:
    _stored(store, _mixed())
    calls: list[bool] = []
    monkeypatch.setattr(
        library_api,
        "process_pdf",
        lambda _doc, enrich_only=False: calls.append(enrich_only) or True,
    )
    url = f"/api/v1/library/{store.document.id}/pdf/process"
    assert api.post(url).status_code == 202
    assert api.post(url, params={"step": "enrichment"}).json() == {
        "started": True,
        "step": "enrichment",
    }
    assert calls == [False, True]
    assert api.post(url, params={"step": "bogus"}).status_code == 422


def test_starting_a_job_that_is_already_running_is_a_conflict(
    api, store: _Store, monkeypatch
) -> None:
    _stored(store, _mixed())
    monkeypatch.setattr(library_api, "process_pdf", lambda *a, **k: False)
    assert api.post(f"/api/v1/library/{store.document.id}/pdf/process").status_code == 409


def test_a_document_without_a_pdf_structure_is_not_found(api, store: _Store) -> None:
    assert api.get(f"/api/v1/library/{store.document.id}/pdf").status_code == 404
    assert api.post(f"/api/v1/library/{store.document.id}/pdf/process").status_code == 404


# --- large files ----------------------------------------------------------------------------


def test_a_large_file_is_read_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    seen: list[int] = []

    def slow_extract(_space: str, _name: str, _data: bytes) -> Any:
        seen.append(threading.get_ident())
        raise EmptyDocument("stop here")

    monkeypatch.setattr(library, "_extract_for_space", slow_extract)
    loop_thread: list[int] = []

    async def run() -> None:
        loop_thread.append(threading.get_ident())
        with pytest.raises(EmptyDocument):
            await library.save_upload(
                _person(OWNER), "big.pdf", "application/pdf", b"x", None, "pdf"
            )  # type: ignore[arg-type]

    asyncio.run(run())
    assert seen and seen[0] != loop_thread[0]


# --- scanned pages read by a vision model on the Ollama server -------------------------------

ARABIC = "تأسست الشركة عام 1934 في اليابان."
CAR_TABLE = (
    "<table><tr><th>Model</th><th>Year</th></tr><tr><td>Corolla</td><td>1966</td></tr></table>"
)


class _Ollama:
    """A real HTTP server that answers /api/chat like Ollama and remembers what it was sent."""

    def __init__(self) -> None:
        import http.server
        import threading

        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.reply: dict[str, Any] = {}
        self.queue: list[dict[str, Any]] = []
        self.statuses: list[int] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                outer.requests.append(json.loads(self.rfile.read(length)))
                body = json.dumps(outer.queue.pop(0) if outer.queue else outer.reply).encode()
                self.send_response(outer.statuses.pop(0) if outer.statuses else outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def answer(self, blocks: Any, **extra: Any) -> None:
        content = blocks if isinstance(blocks, str) else json.dumps({"blocks": blocks})
        self.reply = {"message": {"role": "assistant", "content": content}, "done": True} | extra


@pytest.fixture
def ollama() -> Any:
    fake = _Ollama()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def _vision_settings(fake: _Ollama, **changes: Any):
    return _ocr_settings(
        **{
            "pdf_ocr_engine": "ollama-vl",
            "pdf_ocr_python": "/nonexistent/python",
            "ollama_base_url": fake.url,
            "pdf_ocr_ollama_model": "qwen3-vl:test",
            "pdf_ocr_ollama_fallback_model": "",
            **changes,
        }
    )


def _read_with_vision(fake: _Ollama, pages: int = 1, **changes: Any) -> dict[int, OcrPage]:
    results: dict[int, OcrPage] = {}

    async def collect(result: OcrPage) -> None:
        results[result.number] = result

    asyncio.run(
        run_ocr(
            _scanned(pages), list(range(1, pages + 1)), _vision_settings(fake, **changes), collect
        )
    )
    return results


def test_a_vision_model_reads_the_page_in_its_own_script_with_boxes_in_points(
    ollama: _Ollama,
) -> None:
    ollama.answer(
        [
            {
                "type": "heading",
                "level": 1,
                "text": "تويوتا لاند كروزر",
                "box": [100, 50, 900, 100],
            },
            {"type": "paragraph", "text": ARABIC, "box": [0, 0, 500, 500]},
            {"type": "table", "text": CAR_TABLE, "box": [100, 600, 900, 800]},
            {"type": "image", "text": "", "box": [100, 850, 400, 950]},
            {"type": "paragraph", "text": "7", "box": [480, 960, 520, 990]},
        ]
    )
    result = _read_with_vision(ollama)[1]
    assert result.error is None and result.blocks is not None
    kinds = [block["type"] for block in result.blocks]
    assert kinds == ["heading", "paragraph", "table", "image", "paragraph"]
    assert result.blocks[0]["level"] == 1 and result.blocks[0]["text"] == "تويوتا لاند كروزر"
    assert result.blocks[1]["text"] == ARABIC
    assert result.blocks[2]["table"]["rows"] == [["Model", "Year"], ["Corolla", "1966"]]
    assert {block["source"] for block in result.blocks} == {"ollama-vl"}
    page_box = pymupdf.open(stream=_scanned(1))[0].rect
    width, height = page_box.width, page_box.height
    assert result.blocks[1]["bbox"] == pytest.approx([0, 0, width / 2, height / 2], abs=0.5)
    sent = ollama.requests[0]
    assert sent["model"] == "qwen3-vl:test" and sent["stream"] is False
    assert sent["options"]["temperature"] == 0 and sent["think"] is False
    assert "blocks" in sent["format"]["properties"]
    picture = base64.b64decode(sent["messages"][0]["images"][0])
    assert picture.startswith(b"\x89PNG")


def test_a_page_the_model_cut_short_is_failed_not_stored_as_if_complete(ollama: _Ollama) -> None:
    ollama.answer(
        [{"type": "paragraph", "text": "half a page", "box": [0, 0, 100, 100]}],
        done_reason="length",
    )
    result = _read_with_vision(ollama)[1]
    assert result.blocks is None
    assert "ran out of output space" in (result.error or "")


def test_an_answer_that_is_not_blocks_fails_the_page_and_the_next_page_still_reads(
    ollama: _Ollama,
) -> None:
    ollama.answer("this is not json")
    first = _read_with_vision(ollama)[1]
    assert first.blocks is None and "did not return the page as blocks" in (first.error or "")
    ollama.answer([{"type": "paragraph", "text": "fine", "box": [0, 0, 10, 10]}])
    assert _read_with_vision(ollama)[1].blocks is not None


def test_a_missing_or_impossible_box_stays_unknown_and_the_text_is_kept(ollama: _Ollama) -> None:
    ollama.answer(
        [
            {"type": "paragraph", "text": "no box", "box": []},
            {"type": "paragraph", "text": "backwards box", "box": [500, 500, 100, 100]},
            {"type": "paragraph", "text": "outside the page", "box": [-50, 0, 2000, 500]},
        ]
    )
    blocks = _read_with_vision(ollama)[1].blocks
    assert blocks is not None
    assert [block["text"] for block in blocks] == ["no box", "backwards box", "outside the page"]
    assert blocks[0]["bbox"] == [0.0, 0.0, 0.0, 0.0] and blocks[1]["bbox"] == [0.0, 0.0, 0.0, 0.0]
    assert blocks[2]["bbox"][0] == 0.0 and blocks[2]["bbox"][2] > 0


def test_a_blank_answer_is_an_empty_page_not_an_error(ollama: _Ollama) -> None:
    ollama.answer([])
    result = _read_with_vision(ollama)[1]
    assert result.blocks == [] and result.error is None


def test_a_missing_model_or_unreachable_server_is_reported_as_unavailable(
    ollama: _Ollama,
) -> None:
    ollama.status = 404
    with pytest.raises(OcrUnavailable, match="qwen3-vl:test is not installed"):
        _read_with_vision(ollama)
    ollama.server.shutdown()
    ollama.server.server_close()
    with pytest.raises(OcrUnavailable, match="could not be reached"):
        _read_with_vision(ollama)


def test_the_vision_engine_runs_the_whole_job_and_indexes_the_text(
    store: _Store, ollama: _Ollama
) -> None:
    ollama.answer([{"type": "paragraph", "text": ARABIC, "box": [100, 100, 900, 200]}])
    _stored(store, _scanned(1))
    asyncio.run(
        pdf_pipeline.process_pages(
            store.document.id,
            store.document.storage_name,
            _vision_settings(ollama),
            lambda _doc, _data, text: store.profiles.append(text),
        )
    )
    saved = pdf_store.read_sidecar(store.document.storage_name, pdf_store.STRUCTURE)
    assert saved is not None and saved["ocr"]["status"] == "done"
    assert saved["ocr"]["engine"] == "ollama-vl" and saved["pages"][0]["source"] == "ollama-vl"
    assert ARABIC in store.document.extracted_text
    assert store.extractor == "pymupdf+ollama-vl"
    assert any(ARABIC in chunk[1] for chunk in store.chunks)
    assert saved["index"]["status"] == "ready"


def _reply(content: str) -> dict[str, Any]:
    return {"message": {"role": "assistant", "content": content}, "done": True}


def test_a_poster_sized_page_is_sent_as_a_picture_the_model_can_read(ollama: _Ollama) -> None:
    # A 4500 x 6210 pt scan at 150 dpi is 9375 x 12937 px and 38 MB; the server answered nothing.
    document = pymupdf.open()
    for width, height in ((4500, 6210), (595, 842)):
        page = document.new_page(width=width, height=height)
        page.insert_image(page.rect, stream=_scan_image("poster"))
    ollama.answer([{"type": "paragraph", "text": "دعوة لحضور الملتقى", "box": [10, 10, 900, 100]}])
    results: dict[int, OcrPage] = {}

    async def collect(result: OcrPage) -> None:
        results[result.number] = result

    asyncio.run(
        run_ocr(document.tobytes(), [1, 2], _vision_settings(ollama, pdf_ocr_dpi=150), collect)
    )
    sizes = [
        Image.open(BytesIO(base64.b64decode(request["messages"][0]["images"][0]))).size
        for request in ollama.requests
    ]
    assert max(sizes[0]) == 3072, "the poster is scaled down to the largest size allowed"
    assert sizes[1][0] == 1240 and abs(sizes[1][1] - 1754) <= 1, "an A4 page keeps its resolution"
    assert results[1].blocks is not None and results[2].blocks is not None
    box = results[1].blocks[0]["bbox"]
    assert box == pytest.approx([45, 62.1, 4050, 621], abs=1), "boxes stay in page points"


def test_an_empty_answer_is_asked_again_once_then_reported_plainly(ollama: _Ollama) -> None:
    ollama.queue = [
        _reply(""),
        _reply(json.dumps({"blocks": [{"type": "paragraph", "text": "ok", "box": [0, 0, 5, 5]}]})),
    ]
    recovered = _read_with_vision(ollama)[1]
    assert recovered.blocks is not None and len(ollama.requests) == 2
    ollama.requests.clear()
    ollama.queue = [_reply("  "), _reply("")]
    failed = _read_with_vision(ollama)[1]
    assert failed.blocks is None and len(ollama.requests) == 2
    assert "empty answer twice" in (failed.error or "")


def test_a_malformed_answer_is_not_asked_again(ollama: _Ollama) -> None:
    ollama.answer("not json at all")
    assert _read_with_vision(ollama)[1].blocks is None
    assert len(ollama.requests) == 1


def test_a_posters_title_is_never_dropped_as_page_furniture(ollama: _Ollama) -> None:
    # The model labelled a poster's title lines "header". The indexer leaves headers out of the
    # searchable text, so the event name was missing from the chat. The model may not use them.
    types = ollama_schema_types()
    assert not {"header", "footer", "page_number"} & set(types)
    ollama.answer(
        [
            {"type": "header", "text": "ملتقى الإرشاد المهني الثاني", "box": [100, 50, 900, 120]},
            {"type": "footer", "text": "@HRDFKSA", "box": [100, 940, 400, 980]},
            {"type": "page_number", "text": "12", "box": [480, 985, 520, 999]},
        ]
    )
    blocks = _read_with_vision(ollama)[1].blocks
    assert blocks is not None
    assert {block["type"] for block in blocks} == {"paragraph"}
    structure = build_structure(_scanned(1))
    apply_ocr_page(structure, 1, blocks, "ollama-vl", 1.0)
    text = render_text(structure)
    assert "ملتقى الإرشاد المهني الثاني" in text and "@HRDFKSA" in text and "12" in text


def ollama_schema_types() -> list[str]:
    from app.documents import pdf_ocr_ollama

    return pdf_ocr_ollama.SCHEMA["properties"]["blocks"]["items"]["properties"]["type"]["enum"]


def test_a_refused_embedding_says_why_the_server_refused_it(ollama: _Ollama) -> None:
    from app.documents.ollama_embed import EmbeddingError, embed_texts

    ollama.status = 400
    ollama.reply = {"error": "the model failed to load"}
    with pytest.raises(EmbeddingError, match="HTTP 400: the model failed to load"):
        asyncio.run(embed_texts(["a passage"], base_url=ollama.url, model="bge-m3"))
    ollama.reply = {"detail": "not json shaped like an error"}
    with pytest.raises(EmbeddingError) as raised:
        asyncio.run(embed_texts(["a passage"], base_url=ollama.url, model="bge-m3"))
    assert str(raised.value) == "Ollama embeddings returned HTTP 400"


def test_a_failed_index_is_rebuilt_when_every_page_is_already_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.documents.ollama_embed import EmbeddingError

    async def down(_texts: list[str], **_kwargs: Any) -> list[list[float]]:
        raise EmbeddingError("embedding service is down")

    async def up(texts: list[str], **_kwargs: Any) -> list[list[float]]:
        return [[float(len(text)), 1.0] for text in texts]

    monkeypatch.setattr(pdf_pipeline, "embed_texts", down)
    _stored(store, _scanned(1))
    _run_job(store, monkeypatch, _ocr_settings())
    name = store.document.storage_name
    failed = pdf_store.read_sidecar(name, pdf_store.STRUCTURE)
    assert failed is not None and failed["index"]["status"] == "failed"
    assert [page["status"] for page in failed["pages"]] == ["ready"]
    assert store.chunks == []

    async def no_ocr(*_args: Any) -> None:
        raise AssertionError("every page is read, nothing should be read again")

    monkeypatch.setattr(pdf_pipeline, "embed_texts", up)
    monkeypatch.setattr(pdf_pipeline, "run_ocr", no_ocr)
    _run_job_without_worker(store, _ocr_settings())
    healed = pdf_store.read_sidecar(name, pdf_store.STRUCTURE)
    assert healed is not None
    assert healed["index"]["status"] == "ready" and healed["index"]["error"] is None
    assert healed["index"]["chunks"] == healed["index"]["embedded"] == len(store.chunks) > 0
    assert healed["ocr"]["status"] == failed["ocr"]["status"]


def test_a_ready_index_is_not_rebuilt_when_nothing_is_pending(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def counting(texts: list[str], **_kwargs: Any) -> list[list[float]]:
        calls.append(len(texts))
        return [[1.0] for _ in texts]

    _stored(store, _digital())
    monkeypatch.setattr(pdf_pipeline, "embed_texts", counting)
    _run_job_without_worker(store, _ocr_settings())
    assert calls == [] and store.chunks == []


def _run_job_without_worker(store: _Store, settings: Any) -> None:
    asyncio.run(
        pdf_pipeline.process_pages(
            store.document.id,
            store.document.storage_name,
            settings,
            lambda _doc, _data, text: store.profiles.append(text),
        )
    )


_TEXT = json.dumps({"blocks": [{"type": "paragraph", "text": "读得到", "box": [0, 0, 500, 500]}]})
_PICTURES = json.dumps({"blocks": [{"type": "image", "text": "", "box": [0, 0, 1000, 1000]}]})
_TWO_MODELS = {"pdf_ocr_ollama_model": "first:m", "pdf_ocr_ollama_fallback_model": "second:m"}


def _models_asked(fake: _Ollama) -> list[str]:
    return [request["model"] for request in fake.requests]


def test_a_page_the_first_model_answers_with_only_pictures_is_read_by_the_second(
    ollama: _Ollama,
) -> None:
    # qwen3.8 answered a full page of Chinese with three empty picture blocks and no error.
    ollama.queue = [_reply(_PICTURES), _reply(_TEXT)]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.error is None and page.blocks is not None
    assert "读得到" in json.dumps(page.blocks, ensure_ascii=False)
    assert _models_asked(ollama) == ["first:m", "second:m"]
    assert page.note == "Read by second:m because first:m found no text on it."


def test_a_page_the_first_model_cannot_answer_is_read_by_the_second(ollama: _Ollama) -> None:
    ollama.queue = [_reply("this is not json"), _reply(_TEXT)]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.blocks is not None and _models_asked(ollama) == ["first:m", "second:m"]
    assert (
        page.note is not None and "first:m: The vision model did not return the page" in page.note
    )


def test_a_page_both_models_fail_names_both_failures(ollama: _Ollama) -> None:
    ollama.queue = [_reply("not json"), _reply("still not json")]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.blocks is None
    assert "first:m" in (page.error or "") and "second:m" in (page.error or "")


def test_a_page_the_first_model_reads_is_not_asked_again(ollama: _Ollama) -> None:
    ollama.queue = [_reply(_TEXT)]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.blocks is not None and page.note is None
    assert _models_asked(ollama) == ["first:m"]


def test_a_page_of_pictures_only_stays_pictures_when_the_second_model_agrees(
    ollama: _Ollama,
) -> None:
    ollama.queue = [_reply(_PICTURES), _reply(_PICTURES)]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.error is None and page.note is None
    assert page.blocks is not None and {block["type"] for block in page.blocks} == {"image"}
    assert _models_asked(ollama) == ["first:m", "second:m"]


def test_a_second_model_that_is_not_installed_does_not_lose_the_first_answer(
    ollama: _Ollama,
) -> None:
    ollama.queue = [_reply(_PICTURES)]
    ollama.statuses = [200, 404]
    page = _read_with_vision(ollama, **_TWO_MODELS)[1]
    assert page.error is None and page.blocks is not None
    assert page.note is not None and "second:m could not be asked" in page.note


def test_the_model_that_read_a_page_is_kept_with_the_page(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = "Read by second:m because first:m found no text on it."

    async def fake(_data: bytes, pages: list[int], _settings: Any, on_page: Any) -> None:
        block = {"type": "paragraph", "text": "page text", "bbox": [0, 0, 10, 10]}
        for number in pages:
            await on_page(OcrPage(number, [block], None, 1.0, note))

    monkeypatch.setattr(pdf_pipeline, "run_ocr", fake)
    _stored(store, _scanned(1))
    _run_job_without_worker(store, _ocr_settings())
    saved = pdf_store.read_sidecar(store.document.storage_name, pdf_store.STRUCTURE)
    assert saved is not None and note in saved["pages"][0]["warnings"]
