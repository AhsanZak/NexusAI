"""The document profile describes a file and does not replace its rows."""

from pathlib import Path

import pytest

from app.documents.excel_book import read_workbook
from app.documents.excel_intelligence import dictionary_rules, file_hash
from app.documents.intelligence import (
    apply_corrections,
    build_profile,
    read_profile,
    select_profile_context,
    suggestions_from_text,
    validate_inference,
    write_profile,
)
from app.services.library import explanation_messages

FIXTURE = Path(__file__).parent / "fixtures" / "complex_erp_rag_test_workbook.xlsx"


def _profile(data: bytes) -> dict:
    return build_profile(
        document_id="document-1",
        filename=FIXTURE.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        data=data,
        extracted_text="workbook",
        uploaded_at="2026-11-29T13:14:24+00:00",
    )


def test_excel_profile_follows_the_workbook_structure(tmp_path: Path) -> None:
    data = FIXTURE.read_bytes()
    book = read_workbook(FIXTURE.name, data)
    profile = _profile(data)
    assert profile["status"] == "ready"
    assert profile["file_hash"] == file_hash(data)
    assert profile["source_of_truth"] == "original_document"
    assert {section["name"] for section in profile["schema"]} == set(book.names())
    assert profile["metadata"]["business_domain"] is None
    assert profile["metadata"]["language"] is None
    assert profile["metadata"]["reporting_period"] is None
    assert profile["statistics"]["not_authoritative_for_questions"] is True
    stated = {
        (rule["sheet"], rule["column_name"]): rule["statement"] for rule in dictionary_rules(book)
    }
    uncertain = 0
    for section in profile["schema"]:
        for field in section["fields"]:
            statement = stated.get((section["name"], field["name"]))
            if statement:
                assert field["description"] == statement
                assert field["provenance"] == "extracted"
                assert field["uncertain"] is False
            else:
                assert field["description"] is None
                assert field["uncertain"] is True
                uncertain += 1
            if field["currency"] and field["provenance"] != "extracted":
                assert field["unit_provenance"] == "inferred"
    assert uncertain > 0
    for link in profile["relationships"]:
        if link["relationship_type"] == "many_to_many" or not link["approved"]:
            assert link["safe_row_join"] is False
        if link["approved"]:
            assert link["safety"] == "direct"
            assert link["relationship_type"] in {"many_to_one", "one_to_one"}
    write_profile(tmp_path, "book.xlsx", profile)
    assert read_profile(tmp_path, "book.xlsx", data)["file_hash"] == profile["file_hash"]
    assert read_profile(tmp_path, "book.xlsx", b"different") is None


def test_chat_context_uses_named_sections_and_hides_cached_ranges() -> None:
    data = FIXTURE.read_bytes()
    profile = _profile(data)
    book = read_workbook(FIXTURE.name, data)
    named = book.names()[0]
    context = select_profile_context(profile, f"Explain the columns on {named}")
    assert "supplementary only" in context
    assert "Do not answer a count, total, average, or comparison from this profile." in context
    assert f"Section {named}:" in context
    assert "minimum" not in context
    other = next(name for name in book.names() if name != named)
    assert f"Section {other}:" not in context
    broad = select_profile_context(profile, "What is this file?")
    assert f"Section {named}:" not in broad
    assert named in broad


def test_a_confirmed_description_survives_regeneration_until_the_field_disappears() -> None:
    data = FIXTURE.read_bytes()
    profile = _profile(data)
    section = profile["schema"][0]
    field = section["fields"][0]
    apply_corrections(
        profile,
        [
            {
                "section": section["name"],
                "field": field["name"],
                "description": "Company-specific meaning supplied by the owner.",
                "human_name": field["human_name"],
            }
        ],
    )
    rebuilt = _profile(data)
    apply_corrections(rebuilt, profile["corrections"])
    kept = rebuilt["schema"][0]["fields"][0]
    assert kept["description"] == "Company-specific meaning supplied by the owner."
    assert kept["provenance"] == "manually_confirmed"
    apply_corrections(rebuilt, [{"section": "Missing", "field": "Missing", "description": "Gone"}])
    assert rebuilt["orphaned_corrections"][0]["field"] == "Missing"
    assert kept["provenance"] == "manually_confirmed"


def test_inferred_text_cannot_replace_an_extracted_or_unknown_field() -> None:
    data = FIXTURE.read_bytes()
    profile = _profile(data)
    extracted = next(
        field
        for section in profile["schema"]
        for field in section["fields"]
        if field["provenance"] == "extracted"
    )
    section_name = next(
        section["name"]
        for section in profile["schema"]
        if any(field["name"] == extracted["name"] and field["provenance"] == "extracted" for field in section["fields"])  # noqa: E501
    )
    validate_inference(
        profile,
        [
            {
                "section": section_name,
                "field": extracted["name"],
                "description": "A guessed meaning.",
                "uncertain": False,
            },
            {"section": "Missing", "field": "Missing", "description": "Invented", "uncertain": False},  # noqa: E501
        ],
    )
    current = next(
        field
        for section in profile["schema"]
        if section["name"] == section_name
        for field in section["fields"]
        if field["name"] == extracted["name"]
    )
    assert current["description"] == extracted["description"]
    assert current["provenance"] == "extracted"
    assert suggestions_from_text("no json here") == []


def test_tabular_text_and_calculation_context_stay_separate() -> None:
    text = "# Notes\n\n| Code | Amount |\n| --- | --- |\n| A | 2 |\n"
    profile = build_profile(
        document_id="document-2",
        filename="notes.txt",
        media_type="text/plain",
        data=text.encode(),
        extracted_text=text,
        uploaded_at=None,
    )
    assert profile["metadata"]["total_pages"] is None
    assert profile["schema"][0]["fields"][0]["name"] == "Code"
    assert profile["schema"][0]["fields"][0]["uncertain"] is True
    context = "Document intelligence profile, supplementary only."
    prompt = explanation_messages("How many rows?", "Calculated total=10.", context)[0]["content"]
    assert "Calculated total=10." in prompt
    assert "supplementary only" in prompt


def test_csv_profile_counts_records_without_inventing_a_domain() -> None:
    raw = b"Item,Value\nOne,1\nTwo,\n"
    profile = build_profile(
        document_id="document-3",
        filename="items.csv",
        media_type="text/csv",
        data=raw,
        extracted_text="Item,Value",
        uploaded_at=None,
    )
    assert profile["schema"][0]["records"] == 2
    assert profile["metadata"]["business_domain"] is None
    assert profile["schema"][0]["fields"][1]["missing_values"] == 1


@pytest.mark.parametrize("suffix", [".pdf", ".docx"])
def test_unavailable_structure_stays_null(suffix: str) -> None:
    profile = build_profile(
        document_id="document-4",
        filename=f"empty{suffix}",
        media_type="application/octet-stream",
        data=b"not a real document",
        extracted_text="",
        uploaded_at=None,
    )
    assert profile["metadata"]["total_figures"] is None or suffix == ".docx"
    assert profile["metadata"]["business_domain"] is None
    assert profile["metadata"]["language"] is None
