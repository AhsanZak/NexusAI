#!/usr/bin/env bash
# Builds the separate OCR environment used for scanned PDF pages (PaddleOCR-VL and PP-OCR).
# It is kept apart because PaddleOCR pins other versions of numpy, pyyaml and OpenCV than the API.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="${1:-$here/../.ocr-venv}"

uv venv --python 3.12 "$target"
VIRTUAL_ENV="$target" uv pip install -r "$here/requirements.txt"
echo "OCR environment ready at $target"
echo "First use downloads about 2 GB of model files into ~/.paddlex."
