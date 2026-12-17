#!/bin/sh
# Build the published tutorial.
# English is the site root. Chinese is the zh/ edition.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
OUT="$ROOT/docs/build/html"
PY="${YETI_DOCS_PYTHON:-python3}"
rm -rf "$OUT"
"$PY" -m sphinx -b html "$ROOT/docs/rtd" "$OUT"
"$PY" -m sphinx -b html "$ROOT/docs/rtd/zh" "$OUT/zh"
rm -rf "$OUT/_sources" "$OUT/.jupyter_cache" "$OUT/zh/_sources" "$OUT/zh/.jupyter_cache"
echo "docs html: $OUT/index.html"
