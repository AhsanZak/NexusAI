"""Right-to-left lines are read in logical order from page positions."""

from pathlib import Path

import pymupdf
import pytest

from app.documents.bidi_order import has_rtl, logical_line
from app.documents.pdf_structure import build_structure, render_text

FONT = Path("/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf")


def _span(text: str, x0: float, x1: float) -> dict:
    return {"text": text, "bbox": [x0, 0, x1, 10]}


def _chars(text: str, right: float, width: float = 5.0) -> dict:
    """One span holding the characters of a right-to-left run, laid out from the right."""
    chars = []
    for index, char in enumerate(text):
        x1 = right - index * width
        chars.append({"c": char, "bbox": [x1 - width, 0, x1, 10]})
    return {"chars": chars, "bbox": [right - width * len(text), 0, right, 10]}


def test_words_placed_left_to_right_are_read_right_to_left() -> None:
    # Measured from a real Urdu page: the pieces arrive in visual order.
    spans = [
        _span("میں", 75, 92),
        _span(" ", 92, 95),
        _span("منصوبوں", 95, 135),
        _span(" ", 135, 138),
        _span("ساتھی", 138, 167),
        _span(" ", 167, 170),
        _span("کے", 170, 180),
        _span(" ", 180, 183),
        _span("ویکیپیڈیا", 183, 221),
        _span(" ", 221, 224),
        _span("کو", 224, 233),
    ]
    assert logical_line(spans) == "کو ویکیپیڈیا کے ساتھی منصوبوں میں"


def test_letters_split_into_single_spans_are_put_back_in_word_order() -> None:
    # The word "کار" arrives as three spans listed ک, ا, ر but placed right to left.
    spans = [_span("ر", 236, 240), _span("ا", 240, 243), _span("ک", 243, 248)]
    assert logical_line(spans) == "کار"
    assert logical_line([spans[2], spans[1], spans[0]]) == "کار"


def test_a_closing_colon_written_first_but_placed_last_ends_the_line() -> None:
    # Measured from a real Arabic page: ":" is emitted first and sits at the far left.
    line = {
        "chars": [{"c": ":", "bbox": [247.5, 0, 250, 10]}] + _chars("في العام", 576.7)["chars"],
        "bbox": [247, 0, 577, 10],
    }
    assert logical_line([line]) == "في العام:"


def test_numbers_and_latin_words_inside_arabic_keep_their_own_direction() -> None:
    # Logical: "من عام 1934 إلى" . Visual, left to right: إلى 1934 عام من
    spans = [
        _span("إلى", 10, 30),
        _span(" ", 30, 33),
        _span("1934", 33, 55),
        _span(" ", 55, 58),
        _span("عام", 58, 78),
        _span(" ", 78, 81),
        _span("من", 81, 95),
    ]
    assert logical_line(spans) == "من عام 1934 إلى"
    mixed = [
        _span("كروزر", 10, 40),
        _span(" ", 40, 43),
        _span("Land Cruiser", 43, 100),
        _span(" ", 100, 103),
        _span("تويوتا", 103, 140),
    ]
    assert logical_line(mixed) == "تويوتا Land Cruiser كروزر"


def test_brackets_around_an_arabic_word_stay_around_it() -> None:
    spans = [_span(")", 5, 8), _span("راديو", 8, 30), _span("(", 30, 33)]
    assert logical_line(spans) == "(راديو)"


def test_a_left_to_right_line_is_never_reordered() -> None:
    spans = [_span("second", 50, 90), _span("first", 0, 40)]
    assert logical_line(spans) == "secondfirst"
    assert not has_rtl("English only 123")
    assert has_rtl("ab مرحبا")


def test_a_combining_mark_stays_with_its_letter() -> None:
    letters = _chars("كتَب", 100)
    assert logical_line([letters]) == "كتَب"


def test_arabic_presentation_forms_become_ordinary_letters() -> None:
    # U+FEE1 U+FE95 is the shaped glyph pair for "ت" "م" as some writers store it.
    assert logical_line([_span("\ufee1\ufe95", 0, 20)]) == "مت"
    assert logical_line([_span("\ufefb", 0, 10)]) == "لا"
    assert logical_line([_span("ﷲ", 0, 10)]) == "الله"


@pytest.mark.skipif(not FONT.is_file(), reason="Noto Naskh Arabic is not installed")
def test_a_pdf_written_in_visual_order_is_extracted_in_reading_order() -> None:
    sentence = ["تم", "استخدام", "الاسم", "من", "عام", "1934", "إلى", "عام", "1954"]
    document = pymupdf.open()
    page = document.new_page()
    font = pymupdf.Font(fontfile=str(FONT))
    writer = pymupdf.TextWriter(page.rect)
    # Visual order, as a browser writes it: the last word of the sentence is leftmost.
    visual = list(reversed(sentence))
    x = 72.0
    for word in visual:
        writer.append((x, 100), word, font=font, fontsize=12, right_to_left=True)
        x += font.text_length(word, fontsize=12)
        writer.append((x, 100), " ", font=font, fontsize=12)
        x += font.text_length(" ", fontsize=12)
    writer.write_text(page)
    text = render_text(build_structure(document.tobytes()))
    assert " ".join(sentence) in " ".join(text.split())
