"""Record lookup on synthetic clinical workbooks, beside the ERP sales tests."""

from __future__ import annotations

import time
from pathlib import Path

from openpyxl import Workbook

from app.documents.excel_book import ingest_excel, read_workbook
from app.documents.excel_records import retrieve_records

PATIENTS = Path(__file__).parent / "fixtures" / "patient_hearing_workbook.xlsx"
OPTICAL = Path(__file__).parent / "fixtures" / "optical_prescription_workbook.xlsx"

_PRESCRIPTION = (
    "Right ear: 250Hz 40dB, 500Hz 55dB, 1000Hz 70dB.\n"
    "Left ear: 250Hz 45dB, 500Hz 60dB, 1000Hz 75dB.\n"
    "Recommendation: behind-the-ear hearing aid, model HA-200, with noise reduction."
)


def _build_patient_workbook(path: Path) -> None:
    book = Workbook()
    patients = book.active
    assert patients is not None
    patients.title = "Patients"
    patients.append(["Patient_ID", "Name", "Age", "Location", "Diagnosis"])
    patients.append(["P1023", "Nora Saleh", 34, "Riyadh", "Sensorineural hearing loss"])
    patients.append(["P1024", "Hassan Ali", 70, "Jeddah", "Conductive hearing loss"])
    patients.append(["P1024", "Hassan Ali", 70, "Jeddah", "Conductive hearing loss"])
    patients.append(["P1025", "Lina George", 16, "Dammam", "Sensorineural hearing loss"])
    patients.append(["P1026", "Omar Nasser", 42, "Riyadh", "Normal hearing"])
    patients.append(["P1099", "No Records", 28, "Riyadh", ""])

    notes = book.create_sheet("Medical_Records")
    notes.append(["Record_ID", "Patient_ID", "Diagnosis", "Examination_Date", "Clinical_Notes"])
    notes.append([
        "R1",
        "P1023",
        "Sensorineural hearing loss",
        "2026-03-02",
        "Severe left-ear hearing loss. " + _PRESCRIPTION + "\nملاحظة: فقدان سمع حسي عصبي.",
    ])
    notes.append(["R2", "P1024", "Conductive hearing loss", "2026-04-01", "Mild conductive loss."])
    notes.append([
        "R3",
        "P1025",
        "Sensorineural hearing loss",
        "2026-05-11",
        "Severe left-ear hearing loss. Recommended a hearing aid.",
    ])
    notes.append(["R9", "P9999", "Unknown", "2026-01-01", "Unmatched patient identifier."])

    prescriptions = book.create_sheet("Prescriptions")
    prescriptions.append([
        "Prescription_ID",
        "Patient_ID",
        "Doctor_ID",
        "Prescription_Date",
        "Prescription_Details",
    ])
    prescriptions.append(["RX1", "P1023", "D1", "2026-03-02", _PRESCRIPTION])
    prescriptions.append(["RX2", "P1023", "D1", "2026-06-01", "Follow-up: continue HA-200."])
    prescriptions.append([
        "RX3",
        "P1025",
        "D2",
        "2026-05-11",
        "Prescribed a hearing aid, model HA-100.",
    ])

    doctors = book.create_sheet("Doctors")
    doctors.append(["Doctor_ID", "Doctor_Name", "Specialty"])
    doctors.append(["D1", "Dr Maya Haddad", "Audiology"])
    doctors.append(["D2", "Dr Samir Fadel", "ENT"])

    products = book.create_sheet("Products")
    products.append(["Product_ID", "Product_Name", "Technical_Specifications"])
    products.append(["HA-200", "BTE Nova", "16 channels, noise reduction, rechargeable"])
    products.append(["HA-100", "ITE Compact", "8 channels, basic noise reduction"])

    appointments = book.create_sheet("Appointments")
    appointments.append(["Appointment_ID", "Patient_ID", "Appointment_Type", "Appointment_Date"])
    appointments.append(["A1", "P1023", "Fitting", "2026-03-20"])

    sales = book.create_sheet("Sales")
    sales.append(["Transaction_ID", "Patient_ID", "Product_ID", "Date", "Quantity", "Price"])
    sales.append(["T1", "P1023", "HA-200", "2026-03-20", 1, 4200])
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def _build_optical_workbook(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Optical_Prescriptions"
    sheet.append([
        "Patient_ID",
        "Right_SPH",
        "Right_CYL",
        "Right_AXIS",
        "Right_ADD",
        "Left_SPH",
        "Left_CYL",
        "Left_AXIS",
        "Left_ADD",
        "Lens_Type",
        "Coating",
        "Doctor_Recommendation",
    ])
    sheet.append([
        "O2001",
        -2.25,
        -0.75,
        180,
        1.5,
        -2.0,
        -0.5,
        175,
        1.5,
        "Progressive",
        "Anti-reflective",
        "Recommend progressive lenses with an anti-reflective coating for daily driving.",
    ])
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def test_a_patient_record_keeps_the_full_prescription(tmp_path: Path) -> None:
    path = tmp_path / "patients.xlsx"
    _build_patient_workbook(path)
    book = read_workbook(path.name, path.read_bytes())
    result = retrieve_records(book, "Show the complete record for patient P1023.")
    assert result is not None and result.failed is False
    assert "Patients" in result.sheets
    assert "Prescriptions" in result.sheets
    assert "Medical_Records" in result.sheets
    assert "250Hz 40dB" in result.text
    assert "1000Hz 75dB" in result.text
    assert "HA-200" in result.text
    assert "فقدان سمع حسي عصبي" in result.text
    assert result.text.index("250Hz 40dB") < result.text.index("1000Hz 75dB")
    report = ingest_excel(path.name, path.read_bytes())[1]
    assert any("Prescription_Details" in item for item in report["long_text"])
    assert any("Patients.Patient_ID" in item for item in report["duplicate_keys"])
    assert report["relationships"]


def test_diagnosis_count_and_missing_fitting_use_original_rows(tmp_path: Path) -> None:
    path = tmp_path / "patients.xlsx"
    _build_patient_workbook(path)
    book = read_workbook(path.name, path.read_bytes())
    diagnosed = retrieve_records(
        book,
        "How many patients are diagnosed with sensorineural hearing loss?",
    )
    assert diagnosed is not None and diagnosed.failed is False
    assert diagnosed.rows_kept >= 2
    assert "P1023" in diagnosed.text
    assert "P1025" in diagnosed.text
    missing = retrieve_records(
        book,
        "Find patients prescribed a hearing aid who have no fitting appointment.",
    )
    assert missing is not None
    assert "P1025" in missing.text
    assert "P1023" not in missing.text.split("Missing identifiers:", 1)[-1]
    counted = retrieve_records(book, "Count patients by diagnosis, location and age group.")
    assert counted is not None and counted.sheets == ["Patients"]
    assert "0-17" in counted.text
    assert "65+" in counted.text
    duplicates = retrieve_records(book, "Find duplicate IDs and unmatched patient records.")
    assert duplicates is not None
    assert "P1024" in duplicates.text
    assert "P9999" in duplicates.text


def test_optical_eyes_stay_on_their_own_sides(tmp_path: Path) -> None:
    path = tmp_path / "optical.xlsx"
    _build_optical_workbook(path)
    book = read_workbook(path.name, path.read_bytes())
    result = retrieve_records(
        book,
        "Retrieve the right-eye and left-eye lens prescriptions for patient O2001 separately.",
    )
    assert result is not None and result.failed is False
    assert "Right_SPH: -2.25" in result.text
    assert "Left_SPH: -2" in result.text or "Left_SPH: -2.0" in result.text
    assert "Right eye:" in result.text and "Left eye:" in result.text
    right = result.text.split("Right eye:", 1)[1].split("Left eye:", 1)[0]
    left = result.text.split("Left eye:", 1)[1].split("\n", 1)[0]
    assert "Right_SPH=-2.25" in right
    assert "Left_SPH" not in right
    assert "Left_SPH=-2" in left
    assert "Right_SPH" not in left


def test_a_wide_sheet_still_finds_one_row(tmp_path: Path) -> None:
    path = tmp_path / "wide.xlsx"
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Visits"
    sheet.append(["Patient_ID", "Note"])
    for number in range(10_000):
        sheet.append([f"V{number:05d}", "routine visit"])
    sheet.append(["V10000", "target visit for the large sheet"])
    book.save(path)
    started = time.perf_counter()
    loaded = read_workbook(path.name, path.read_bytes())
    result = retrieve_records(loaded, "Show the complete record for patient V10000.")
    elapsed = time.perf_counter() - started
    assert result is not None and result.failed is False
    assert "target visit" in result.text
    assert result.rows_read == 10_001
    assert elapsed < 30


def test_saved_clinical_fixtures_match_the_builder() -> None:
    _build_patient_workbook(PATIENTS)
    _build_optical_workbook(OPTICAL)
    patient = read_workbook(PATIENTS.name, PATIENTS.read_bytes())
    result = retrieve_records(
        patient,
        "Retrieve the complete original prescription for patient P1023.",
    )
    assert result is not None and "model HA-200" in result.text
