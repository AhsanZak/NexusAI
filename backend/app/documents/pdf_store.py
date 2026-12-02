"""Files kept beside an uploaded document: its structure and its LLM enrichment."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

STRUCTURE = "structure"
ENRICHMENT = "enrichment"


def upload_dir() -> Path:
    folder = Path(__file__).resolve().parents[3] / "data" / "documents" / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def sidecar(storage_name: str, kind: str) -> Path:
    return upload_dir() / f"{Path(storage_name).name}.{kind}.json"


def read_sidecar(storage_name: str, kind: str) -> dict[str, Any] | None:
    path = sidecar(storage_name, kind)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def write_sidecar(storage_name: str, kind: str, payload: dict[str, Any]) -> None:
    """Write through a temporary file so a reader never sees half a document."""
    path = sidecar(storage_name, kind)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def read_upload(storage_name: str) -> bytes | None:
    path = upload_dir() / Path(storage_name).name
    return path.read_bytes() if path.is_file() else None
