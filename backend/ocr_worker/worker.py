"""Reads page images with PaddleOCR. It runs in backend/.ocr-venv, never in the API process.

The API starts one worker per OCR job. Each finished page is one stdout line that starts
with the marker below, so engine log lines on the same stream are ignored.
"""

import argparse
import json
import sys
import time

MARKER = "@@RESULT@@ "
KEEP = {
    "paddleocr-vl": ("parsing_res_list", "width", "height"),
    "pp-ocr": ("rec_texts", "rec_boxes", "rec_scores"),
}


def emit(payload: dict) -> None:
    sys.stdout.write(MARKER + json.dumps(payload, default=_plain) + "\n")
    sys.stdout.flush()


def _plain(value):
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def load_engine(name: str, device: str):
    if name == "paddleocr-vl":
        from paddleocr import PaddleOCRVL

        return PaddleOCRVL(device=device)
    if name == "pp-ocr":
        from paddleocr import PaddleOCR

        return PaddleOCR(
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            device=device,
            enable_mkldnn=False,
        )
    raise SystemExit(f"Unknown OCR engine: {name}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args()
    with open(args.manifest, encoding="utf-8") as handle:
        pages = json.load(handle)["pages"]
    emit({"event": "loading"})
    engine = load_engine(args.engine, args.device)
    emit({"event": "ready"})
    for item in pages:
        started = time.monotonic()
        try:
            result = list(engine.predict(item["image"]))[0].json
            raw = result.get("res", result)
            kept = {key: raw[key] for key in KEEP[args.engine] if key in raw}
            emit(
                {
                    "page": item["page"],
                    "ok": True,
                    "raw": kept,
                    "seconds": time.monotonic() - started,
                }
            )
        except Exception as exc:
            message = " ".join(str(exc).split())[:300]
            emit({"page": item["page"], "ok": False, "error": f"{type(exc).__name__}: {message}"})


if __name__ == "__main__":
    main()
