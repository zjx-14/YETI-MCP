#!/usr/bin/env bash
# scPrinter Step 4.8: seq2PRINT attribution -> TF-MoDISco -> FiNeMo hits.
set -euo pipefail
# Same unbuffered Python as the encode and PRINT stages. This image is
# started with --cleanenv, so the job shell cannot pass the variable in.
export PYTHONUNBUFFERED=1
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

OUTDIR=""; SAMPLE="sample"; CACHE=""; N_SEQLETS="1000000"; MAX_REGIONS="0"
PROGRESS_EVERY="300"; WINDOW="1000"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    --scprinter-data) CACHE="$2"; shift 2;; --n-seqlets) N_SEQLETS="$2"; shift 2;;
    --max-regions) MAX_REGIONS="$2"; shift 2;; --progress-every) PROGRESS_EVERY="$2"; shift 2;;
    --window) WINDOW="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
for value in CACHE N_SEQLETS MAX_REGIONS PROGRESS_EVERY WINDOW; do
  case "${!value}" in "{"*) printf -v "$value" '%s' "";; esac
done
[ -n "$OUTDIR" ] && [ -n "$CACHE" ] || { echo "--outdir and --scprinter-data are required" >&2; exit 2; }
N_SEQLETS="${N_SEQLETS:-1000000}"; MAX_REGIONS="${MAX_REGIONS:-0}"
PROGRESS_EVERY="${PROGRESS_EVERY:-300}"; WINDOW="${WINDOW:-1000}"

SEQ2="$OUTDIR/seq2print"; SOURCE_REGIONS="$SEQ2/regions.bed"
[ -s "$SOURCE_REGIONS" ] || { echo "missing seq2PRINT regions: $SOURCE_REGIONS" >&2; exit 3; }
MODEL="$(find "$SEQ2/model" -maxdepth 1 -type f -name '*.pt' -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -1 | cut -d' ' -f2-)"
[ -n "$MODEL" ] && [ -s "$MODEL" ] || { echo "missing trained seq2PRINT model under $SEQ2/model" >&2; exit 3; }

INPUT="$SEQ2/step4_8_input"; RESULT="$SEQ2/step4_8"
mkdir -p "$INPUT" "$RESULT"
REGIONS="$INPUT/regions.bed"
if [ "$MAX_REGIONS" -gt 0 ]; then
  head -n "$MAX_REGIONS" "$SOURCE_REGIONS" > "$REGIONS"
  echo "[scprinter-finemo] smoke subset: $(wc -l < "$REGIONS") regions"
else
  cp "$SOURCE_REGIONS" "$REGIONS"
fi
[ -s "$REGIONS" ] || { echo "empty Step 4.8 region set" >&2; exit 3; }

STEP48="$HERE/vendor/run_scprinter_step48.py"
[ -f "$STEP48" ] || { echo "[scprinter-finemo] missing $STEP48" >&2; exit 3; }
"$MCP_PY" "$STEP48" \
  --sample "$SAMPLE" --model "$MODEL" --regions "$REGIONS" --cache "$CACHE" \
  --output "$RESULT" --n-seqlets "$N_SEQLETS" --window "$WINDOW" \
  --progress-every "$PROGRESS_EVERY" --overwrite
"$MCP_PY" "$HERE/scprinter_finemo_to_bed.py" --outdir "$OUTDIR" --sample "$SAMPLE"

