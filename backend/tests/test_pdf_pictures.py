"""Pictures of a PDF are found, cut out and described only when a question asks about them."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import httpx
import pymupdf
import pytest
from PIL import Image

from app.api import library as library_api
from app.core.config import get_settings
from app.documents import pdf_images
from app.documents.pdf_images import PictureDescriptionError, PictureError
from app.documents.pdf_structure import build_structure
from app.intent import classify_intent
from app.intent.classify import asks_for_pictures
from app.models.upload import UploadedDocument
from app.schemas.library import LibraryAskResponse, LibraryPicture
from app.services import library
from app.services.answer_steps import StepLog

BODY = "This report explains the quarterly results of the company in plain words."


def _png(colour: str, size: tuple[int, int] = (60, 40)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


def _pdf() -> bytes:
    """Page 1: a red picture with a caption. Page 2: words only. Page 3: a big blue picture and
    a tiny green one that is only decoration."""
    document = pymupdf.open()
    first = document.new_page()
    first.insert_text((72, 80), f"Overview. {BODY}", fontsize=11)
    first.insert_image(pymupdf.Rect(72, 200, 272, 300), stream=_png("red"))
    first.insert_text((72, 320), "Figure A: the red banner of the company", fontsize=10)
    second = document.new_page()
    second.insert_text((72, 80), f"Results. {BODY}", fontsize=11)
    third = document.new_page()
    third.insert_text((72, 80), f"Appendix. {BODY}", fontsize=11)
    third.insert_image(pymupdf.Rect(72, 150, 322, 400), stream=_png("blue", (100, 100)))
    third.insert_image(pymupdf.Rect(500, 700, 520, 720), stream=_png("green", (20, 20)))
    return document.tobytes()


@pytest.fixture(scope="module")
def pdf() -> bytes:
    return _pdf()


@pytest.fixture(scope="module")
def structure(pdf: bytes) -> dict[str, Any]:
    return build_structure(pdf)


# --- finding and cutting out pictures ----------------------------------------------------------


def test_every_picture_that_is_not_decoration_is_found_with_its_caption(
    structure: dict[str, Any],
) -> None:
    found = pdf_images.pictures(structure)
    assert [item.page for item in found] == [1, 3]
    assert "Figure A: the red banner" in (found[0].nearby or "")
    assert found[1].width_px == 100 and found[0].width_px == 60
    assert len({(item.page, item.index) for item in found}) == 2


def test_a_picture_is_cut_from_its_page_and_only_that_region(
    pdf: bytes, structure: dict[str, Any]
) -> None:
    first, third = pdf_images.pictures(structure)
    red = Image.open(BytesIO(pdf_images.render(pdf, first))).convert("RGB")
    blue = Image.open(BytesIO(pdf_images.render(pdf, third))).convert("RGB")
    assert red.size[0] > red.size[1] and max(red.size) <= 1280
    centre = (red.size[0] // 2, red.size[1] // 2)
    assert red.getpixel(centre)[0] > 200 and red.getpixel(centre)[2] < 60
    assert blue.getpixel((blue.size[0] // 2, blue.size[1] // 2))[2] > 200


def test_a_picture_outside_the_pdf_cannot_be_drawn(pdf: bytes) -> None:
    ghost = pdf_images.Picture(9, 0, (0, 0, 10, 10), None, None, None)
    with pytest.raises(PictureError, match="no page 9"):
        pdf_images.render(pdf, ghost)
    off_page = pdf_images.Picture(1, 0, (-500, -500, -400, -400), None, None, None)
    with pytest.raises(PictureError, match="outside the page"):
        pdf_images.render(pdf, off_page)


# --- which pages a question names ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "pages", "missing"),
    [
        ("show the pictures on page 3", [3], []),
        ("what is in the images of pages 2-4?", [2, 3, 4], []),
        ("images on pages 1 and 3", [1, 3], []),
        ("images on page 2 to 4", [2, 3, 4], []),
        ("اعرض الصور في صفحة ٣", [3], []),
        ("images on page 40", [], [40]),
        ("images on pages 2, 40", [2], [40]),
        ("show all the pictures", [], []),
        ("the 2024 report images", [], []),
    ],
)
def test_the_pages_a_question_names_are_read(
    question: str, pages: list[int], missing: list[int]
) -> None:
    assert pdf_images.pages_asked(question, 5) == (pages, missing)


def test_pages_with_pictures_come_from_the_markers_in_the_order_of_the_passages() -> None:
    closest = [
        "[Page 5]\n[Image on page 5]",
        "no picture here",
        "[Page 2 · A]\n[Image on page 2: 10x10 px]\n[Image on page 2: 9x9 px]",
        "[Page 5]\n[Image on page 5]",
    ]
    assert pdf_images.pages_with_pictures(closest) == [5, 2]
    assert pdf_images.pages_with_pictures(["no pictures"]) == []
    assert pdf_images.pages_with_pictures([]) == []


def test_spread_takes_pictures_page_by_page_in_the_given_order_with_a_cap_per_page() -> None:
    crowd = [pdf_images.Picture(1, i, (0, 0, 9, 9), None, None, None) for i in range(10)]
    single = [pdf_images.Picture(page, 0, (0, 0, 9, 9), None, None, None) for page in (2, 3, 4)]
    found = crowd + single
    assert [(p.page, p.index) for p in pdf_images.spread(found, [3, 1, 4], 2)] == [
        (3, 0),
        (1, 0),
        (1, 1),
        (4, 0),
    ]
    assert pdf_images.spread(found, [9], 2) == []


# --- only a question about pictures reads pictures ----------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "show me the images in this pdf",
        "What is in the picture on page 4?",
        "describe the logo",
        "are there any diagrams?",
        "اعرض الصور",
        "ما هو الشعار؟",
    ],
)
def test_a_question_that_names_a_picture_is_a_pictures_question(question: str) -> None:
    assert asks_for_pictures(question)
    assert classify_intent(question, None).name == "images"


@pytest.mark.parametrize(
    "question",
    [
        "what is the total figure for revenue?",
        "when is the deadline?",
        "what are the registration fees?",
        "ما هي الرسوم؟",
        "what is the Image_URL of the product?",
        "translate the page to english",
    ],
)
def test_other_questions_are_not_pictures_questions(question: str) -> None:
    assert not asks_for_pictures(question) or "translate" in question
    assert classify_intent(question, None).name != "images"


def test_a_file_without_pictures_keeps_the_old_reading_of_the_word() -> None:
    assert classify_intent("what is the image quality", None, pictures=False).name == "lookup"


# --- describing a picture -----------------------------------------------------------------------


class _Vision:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.reply: dict[str, Any] | None = None
        real = httpx.AsyncClient
        monkeypatch.setattr(
            pdf_images.httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(self.handle), **kw),
        )
        pdf_images._cache.clear()

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "no"})
        if self.reply is not None:
            return httpx.Response(200, json=self.reply)
        number = len(self.requests)
        return httpx.Response(
            200, json={"message": {"content": f"A picture, number {number}."}, "done": True}
        )


@pytest.fixture
def vision(monkeypatch: pytest.MonkeyPatch) -> _Vision:
    return _Vision(monkeypatch)


def _describe(png: bytes = b"png-bytes", nearby: str | None = "Figure A", language="English"):
    return asyncio.run(
        pdf_images.describe(
            png, nearby, language, base_url="http://ollama", model="eyes", timeout=5
        )
    )


def test_the_model_gets_the_picture_the_nearby_text_and_the_language(vision: _Vision) -> None:
    assert _describe(language="Arabic") == "A picture, number 1."
    body = vision.requests[0]
    assert body["model"] == "eyes" and body["options"]["temperature"] == 0
    assert body["messages"][1]["images"] == [base64.b64encode(b"png-bytes").decode()]
    assert "Figure A" in body["messages"][1]["content"]
    assert "written in Arabic" in body["messages"][0]["content"]


def test_the_same_picture_is_described_once(vision: _Vision) -> None:
    _describe()
    _describe()
    assert len(vision.requests) == 1
    _describe(b"another picture")
    assert len(vision.requests) == 2


@pytest.mark.parametrize(
    ("status", "reply", "message"),
    [
        (404, None, "not installed"),
        (500, None, "HTTP 500"),
        (200, {"message": {"content": " "}, "done": True}, "complete description"),
        (200, {"message": {"content": "cut"}, "done_reason": "length"}, "complete description"),
        (200, {"nothing": 1}, "could not be read"),
    ],
)
def test_a_description_that_fails_is_an_error_not_an_empty_text(
    vision: _Vision, status: int, reply: dict[str, Any] | None, message: str
) -> None:
    vision.status, vision.reply = status, reply
    with pytest.raises(PictureDescriptionError, match=message):
        _describe()


# --- the chat ---------------------------------------------------------------------


def _document(name: str = "report.pdf") -> UploadedDocument:
    return UploadedDocument(
        id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        filename=name,
        space="pdf",
        media_type="application/pdf",
        storage_name="stored.pdf",
        extracted_text="Overview",
        extractor="pymupdf",
        embedding_kind="bge-m3",
        created_at=datetime.now(),
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, pdf: bytes, structure: dict[str, Any]):
    monkeypatch.setattr(library, "read_sidecar", lambda _name, _kind: structure)
    monkeypatch.setattr(library, "read_upload", lambda _name: pdf)


def _context(
    question: str,
    closest: list[str] | None = None,
    *,
    model: str = "eyes",
    limit: int = 6,
):
    settings = get_settings().model_copy(
        update={"ollama_image_model": model, "pdf_pictures_per_answer": limit}
    )
    found = closest or []

    async def run():
        trail = StepLog()
        shown, text = await library._picture_context(
            _document(), question, found, "en", settings, trail
        )
        return shown, text, {step["title"]: step for step in trail.steps}

    return asyncio.run(run())


def test_pictures_on_the_named_page_are_shown_with_a_description(
    stored: None, vision: _Vision
) -> None:
    shown, text, steps = _context("what is in the picture on page 3?")
    assert [(item.page, item.description) for item in shown] == [(3, "A picture, number 1.")]
    assert "Page 3, picture" in text and "A picture, number 1." in text
    assert "shown to the user" in text and len(vision.requests) == 1
    assert "from page 3" in steps["Pictures found"]["detail"]
    assert "1 of 1 described with eyes" in steps["Pictures described"]["detail"]


def test_pictures_are_numbered_by_what_is_shown_not_by_skipped_decoration(
    stored: None, vision: _Vision
) -> None:
    _, text, _ = _context("show the images on page 3")
    assert "Page 3, picture 1" in text and "picture 2" not in text


def test_without_a_page_the_pages_of_the_found_passages_decide(
    stored: None, vision: _Vision
) -> None:
    shown, _, steps = _context("show the images", ["[Page 1]\n[Image on page 1: 60x40 px]"])
    assert [item.page for item in shown] == [1]
    assert "on the pages closest to the question" in steps["Pictures found"]["detail"]


def test_without_a_page_or_a_marker_every_picture_is_used(stored: None, vision: _Vision) -> None:
    shown, _, steps = _context("show the images")
    assert [item.page for item in shown] == [1, 3]
    assert "spread over the whole PDF" in steps["Pictures found"]["detail"]


def test_the_limit_is_stated_not_silent(stored: None, vision: _Vision) -> None:
    shown, _, steps = _context("show the images", limit=1)
    assert len(shown) == 1 and "1 of 2 pictures sent" in steps["Pictures found"]["detail"]


def _crowded_pdf() -> bytes:
    """Page 1 is a collage of eight pictures like a cover. Pages 2 to 5 have one picture each."""
    document = pymupdf.open()
    cover = document.new_page()
    for number in range(8):
        left = 40 + (number % 4) * 130
        top = 60 + (number // 4) * 130
        cover.insert_image(
            pymupdf.Rect(left, top, left + 110, top + 110), stream=_png("red", (110, 110))
        )
    for colour in ("blue", "green", "yellow", "purple"):
        page = document.new_page()
        page.insert_image(pymupdf.Rect(72, 150, 322, 400), stream=_png(colour, (100, 100)))
    return document.tobytes()


@pytest.fixture
def crowded(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _crowded_pdf()
    structure = build_structure(data)
    monkeypatch.setattr(library, "read_sidecar", lambda _name, _kind: structure)
    monkeypatch.setattr(library, "read_upload", lambda _name: data)


def test_a_cover_full_of_pictures_does_not_take_the_places_of_the_pages_asked_about(
    crowded: None, vision: _Vision
) -> None:
    """The reported failure: pictures asked about later pages were all from page 1, because the
    first pictures in page order were taken whatever the question was about."""
    closest = [f"[Page {n}]\n[Image on page {n}: 100x100 px]" for n in (4, 3, 5)]
    shown, text, steps = _context("Using the screenshots, explain the toolbar", closest)
    assert [item.page for item in shown] == [4, 3, 5]
    assert "Page 1," not in text
    assert "on the pages closest to the question" in steps["Pictures found"]["detail"]


def test_the_closest_page_comes_first_and_one_page_cannot_fill_every_place(
    crowded: None, vision: _Vision
) -> None:
    closest = ["[Page 1]\n" + "[Image on page 1: 110x110 px]\n" * 8, "[Page 2]\n[Image on page 2]"]
    shown, _, _ = _context("show the images", closest)
    assert [item.page for item in shown] == [1, 1, 2]


def test_a_page_named_in_the_question_wins_over_the_closest_passages(
    crowded: None, vision: _Vision
) -> None:
    closest = ["[Page 4]\n[Image on page 4]"]
    shown, _, steps = _context("show the screenshot on page 5", closest)
    assert [item.page for item in shown] == [5]
    assert "named in the question" in steps["Pictures found"]["detail"]


def test_a_named_range_shows_each_page_not_just_the_first(crowded: None, vision: _Vision) -> None:
    shown, _, _ = _context("the pictures on pages 2 to 5")
    assert [item.page for item in shown] == [2, 3, 4, 5]


def test_a_named_page_with_more_pictures_than_the_limit_says_how_many_were_left_out(
    crowded: None, vision: _Vision
) -> None:
    shown, _, steps = _context("the pictures on page 1", limit=6)
    assert [item.page for item in shown] == [1] * 6
    assert "6 of 8 pictures sent" in steps["Pictures found"]["detail"]


def test_closest_pages_without_a_picture_are_reported_as_a_whole_pdf_spread(
    crowded: None, vision: _Vision
) -> None:
    shown, _, steps = _context("show the images", ["[Page 3]\nwords only"])
    assert [item.page for item in shown] == [1, 1, 2, 3, 4, 5]
    assert "spread over the whole PDF" in steps["Pictures found"]["detail"]


def test_a_page_with_no_picture_says_so(stored: None, vision: _Vision) -> None:
    shown, text, steps = _context("show the images on page 2")
    assert shown == [] and vision.requests == []
    assert "none are on the pages asked about" in text
    assert steps["Pictures found"]["status"] == "failed"


def test_a_page_the_pdf_does_not_have_is_named(stored: None, vision: _Vision) -> None:
    _, _, steps = _context("show the images on pages 3 and 40")
    assert "page 40 is not in it" in steps["Pictures found"]["detail"]


def test_a_failed_description_keeps_the_previews_and_says_what_failed(
    stored: None, vision: _Vision
) -> None:
    vision.status = 404
    shown, text, steps = _context("show the images")
    assert [item.description for item in shown] == [None, None]
    assert "no description is available" in text
    assert steps["Picture descriptions failed"]["status"] == "failed"
    assert "0 of 2 described" in steps["Picture descriptions failed"]["detail"]
    assert len(vision.requests) == 1


def test_with_no_vision_model_only_the_previews_are_shown(stored: None, vision: _Vision) -> None:
    shown, _, steps = _context("show the images", model="")
    assert len(shown) == 2 and vision.requests == []
    assert "Pictures not described" in steps


def test_a_pdf_without_stored_structure_says_the_pictures_cannot_be_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(library, "read_sidecar", lambda _name, _kind: None)
    monkeypatch.setattr(library, "read_upload", lambda _name: b"")
    shown, text, steps = _context("show the images")
    assert shown == [] and "could not be read" in text
    assert steps["Pictures not available"]["status"] == "failed"


def _ask(
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    intent_name: str,
    filename: str = "report.pdf",
):
    document = _document(filename)
    sent: list[str] = []
    asked = {"pictures": 0, "translated": 0}

    async def nothing(*_args: object, **_kwargs: object):
        return None

    async def get(_id: uuid.UUID):
        return document

    async def empty_list(*_args: object, **_kwargs: object) -> list[object]:
        return []

    async def empty_text(*_args: object, **_kwargs: object) -> str:
        return ""

    async def complete(messages: list[dict[str, Any]], **_kwargs: object):
        sent.append(messages[0]["content"])
        return SimpleNamespace(response_text="ok", status="success", error_message=None)

    async def translating(excerpts, *_args: object):
        asked["translated"] += 1
        return excerpts

    async def pictures(*_args: object, **_kwargs: object):
        asked["pictures"] += 1
        return [LibraryPicture(page=3, index=0, description="Blue square.")], "\n\nPICTURES HERE"

    for name, value in {
        "ensure_can_view": nothing,
        "get_document": get,
        "_current_chunks": empty_list,
        "_rank": empty_list,
        "_pdf_context": empty_text,
        "_in_chat_language": translating,
        "complete": complete,
        "_picture_context": pictures,
    }.items():
        monkeypatch.setattr(library, name, value)
    from app.intent.classify import intent_by_name

    answer = asyncio.run(
        library.ask_document(
            SimpleNamespace(id=document.owner_id),
            document.id,
            question,
            intent=intent_by_name(intent_name),
        )
    )
    return answer, sent, asked


def test_a_pictures_question_returns_the_pictures_and_their_descriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, sent, asked = _ask(monkeypatch, "show the images", "images")
    assert asked["pictures"] == 1 and "PICTURES HERE" in sent[0]
    assert asked["translated"] == 0
    assert [(item.page, item.description) for item in answer.images] == [(3, "Blue square.")]
    assert answer.intent == "images" and answer.intent_label == "Pictures"


@pytest.mark.parametrize("intent_name", ["lookup", "summary", "translate", "follow_up"])
def test_a_question_that_is_not_about_pictures_never_reads_them(
    monkeypatch: pytest.MonkeyPatch, intent_name: str
) -> None:
    answer, sent, asked = _ask(monkeypatch, "when is the deadline?", intent_name)
    assert asked["pictures"] == 0 and answer.images == []
    assert "PICTURES HERE" not in sent[0] and asked["translated"] == 1


def test_a_file_that_is_not_a_pdf_never_reads_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    answer, _, asked = _ask(monkeypatch, "show the image", "images", filename="notes.docx")
    assert asked["pictures"] == 0 and answer.images == [] and answer.intent == "lookup"


# --- serving and saving ---------------------------------------------------------------


def test_the_picture_endpoint_serves_a_png_to_someone_who_may_read_the_pdf(
    client, monkeypatch: pytest.MonkeyPatch, pdf: bytes, structure: dict[str, Any]
) -> None:
    from app.api.auth import current_user
    from app.repositories import uploads

    document = _document()

    async def can_view(_user, _id):
        return None

    async def get(_id):
        return document

    monkeypatch.setattr(library, "ensure_can_view", can_view)
    monkeypatch.setattr(uploads, "get_document", get)
    monkeypatch.setattr(library, "read_sidecar", lambda _name, _kind: structure)
    monkeypatch.setattr(library, "read_upload", lambda _name: pdf)
    client.app.dependency_overrides[current_user] = lambda: SimpleNamespace(
        id=document.owner_id, role="member"
    )
    try:
        first = pdf_images.pictures(structure)[0]
        base = f"/api/v1/library/{document.id}/pdf/pages"
        ok = client.get(f"{base}/{first.page}/images/{first.index}")
        assert ok.status_code == 200 and ok.headers["content-type"] == "image/png"
        assert Image.open(BytesIO(ok.content)).size[0] > 0
        assert client.get(f"{base}/2/images/0").status_code == 404
        assert client.get(f"{base}/3/images/99").status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_the_picture_endpoint_refuses_someone_without_access(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.auth import current_user

    async def denied(_user, _id):
        raise library_api.DocumentAccessError("no")

    monkeypatch.setattr(library, "ensure_can_view", denied)
    client.app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=uuid.uuid4())
    try:
        reply = client.get(f"/api/v1/library/{uuid.uuid4()}/pdf/pages/1/images/0")
        assert reply.status_code == 403
    finally:
        client.app.dependency_overrides.clear()


def test_the_pictures_are_saved_with_the_answer_so_a_reopened_chat_shows_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: dict[str, Any] = {}

    async def add_exchange(*_args: object, **kwargs: Any) -> None:
        saved.update(kwargs)

    async def vectors(*_args: object) -> tuple[None, None]:
        return None, None

    reviews: list[object] = []
    monkeypatch.setattr(library_api, "add_exchange", add_exchange)
    monkeypatch.setattr(library_api, "exchange_vectors", vectors)
    monkeypatch.setattr(
        library_api, "schedule_review", lambda user_id, settings: reviews.append(user_id)
    )
    result = LibraryAskResponse(
        conversation_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        filename="report.pdf",
        status="success",
        answer="Two pictures.",
        error_message=None,
        intent="images",
        intent_label="Pictures",
        excerpts=[],
        images=[LibraryPicture(page=3, index=0, description="Blue square.")],
    )
    prepared = SimpleNamespace(model_name="m", conversation_id=uuid.uuid4(), settings=object())
    person = SimpleNamespace(id=uuid.uuid4())
    asyncio.run(
        library_api._save_exchange(
            person,
            uuid.uuid4(),
            prepared,  # type: ignore[arg-type]
            SimpleNamespace(prompt="show images"),  # type: ignore[arg-type]
            result,
        )
    )
    assert saved["images"][0]["page"] == 3 and saved["images"][0]["description"] == "Blue square."
    assert reviews == [person.id]


# --- the router cannot add pictures to a text question -------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Explain what highest ratings and most views mean for a researcher.", "new_topic"),
        ("show me the screenshots of the toolbar", "images"),
    ],
)
def test_the_router_alone_cannot_turn_a_text_question_into_a_pictures_question(
    monkeypatch: pytest.MonkeyPatch, question: str, expected: str
) -> None:
    """The reported turn about ratings was routed to pictures by the model and got page 1 images."""
    from app.intent import resolve_intent
    from app.intent import router as router_module

    def answer(_request: httpx.Request) -> httpx.Response:
        content = json.dumps({"intent": "images", "needs_documents": True})
        return httpx.Response(200, json={"message": {"content": content}})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        router_module.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    assert asyncio.run(resolve_intent(question, None)).name == expected
