#!/usr/bin/env bash
# scPrinter PRINT mode — runs in the scprinter image, CPU only.
#
# Ports encode_driver.py's print_footprint_mode branch: after steps 4.1-4.4 have
# built the printer (run_scprinter_encode.sh --stop-after seq_model_config), this
# runs the vendored print_footprint.py, which calls tl.get_footprint_score
# directly on the insertion profile + Tn5 bias + dispersion model and thresholds
# the per-base track into footprints.
#
# Why this exists alongside the seq2print flow: it needs no GPU and no training,
# and it deliberately avoids seq2PRINTDataset.cache(), which never completes on
# bulk data (upstream scPrinter issue #112).
#
# Scales: the default is the single TF-scale mode (radius 10 ~ 20bp). Upstream
# measured that mixing in nucleosome-size scales and taking the max inflates
# coverage badly (single TF scale ~5.5% of region bases, HINT-like; modes 2,10,20
# ~45%), so do not widen --modes without re-checking coverage.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

OUTDIR=""; SAMPLE="sample"; THREADS=16; CACHE=""; GROUP=""; OUT_BED=""
MODES="10"; SCORE_MIN="2.0"; MIN_LEN="10"; REGION_WIDTH="800"; GENOME="hg38"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --scprinter-data) CACHE="$2"; shift 2;;
    --group-name) GROUP="$2"; shift 2;; --modes) MODES="$2"; shift 2;;
    --score-min) SCORE_MIN="$2"; shift 2;; --min-len) MIN_LEN="$2"; shift 2;;
    --region-width) REGION_WIDTH="$2"; shift 2;; --genome) GENOME="$2"; shift 2;;
    --out-bed) OUT_BED="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
case "$CACHE" in "{"*) CACHE="";; esac
case "$GROUP" in ""|"{"*) GROUP="$SAMPLE";; esac
case "$GENOME" in "{"*) GENOME="hg38";; esac

WORK="$OUTDIR/seq2print"
REGIONS="$WORK/regions.bed"
# The encode step names the printer after the sample; accept both spellings.
H5AD=""
for c in "$WORK/${SAMPLE}_bulk_scprinter.h5ad" "$WORK/${SAMPLE}_scprinter.h5ad"; do
  [ -s "$c" ] && { H5AD="$c"; break; }
done
[ -n "$H5AD" ] || {
  echo "[scprinter-print] ERROR: no printer h5ad under $WORK" >&2
  echo "[scprinter-print] Run the encode step with --stop-after seq_model_config first." >&2
  exit 3; }
[ -s "$REGIONS" ] || { echo "[scprinter-print] ERROR: missing $REGIONS" >&2; exit 3; }

if [ -z "$CACHE" ]; then
  echo "[scprinter-print] ERROR: --scprinter-data is required (compute nodes have no" >&2
  echo "[scprinter-print] network, so the genome + bias model must be pre-staged)." >&2
  exit 3
fi
[ -d "$CACHE" ] || { echo "[scprinter-print] SCPRINTER_DATA not a directory: $CACHE" >&2; exit 3; }

export SCPRINTER_DATA="$CACHE"
export POOCH_ALLOW_UPDATES="0"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
export PYTHONUNBUFFERED=1

case "$OUT_BED" in ""|"{"*) OUT_BED="$OUTDIR/footprints.bed";; esac
mkdir -p "$(dirname "$OUT_BED")"
echo "[scprinter-print] printer=$H5AD modes=$MODES score_min=$SCORE_MIN min_len=$MIN_LEN"
PRINT_FP="$HERE/vendor/print_footprint.py"
[ -f "$PRINT_FP" ] || { echo "[scprinter-print] missing $PRINT_FP" >&2; exit 3; }
"$MCP_PY" "$PRINT_FP" \
  --printer "$H5AD" --regions "$REGIONS" --out-bed "$OUT_BED" \
  --scprinter-data "$CACHE" --group-name "$GROUP" --region-width "$REGION_WIDTH" \
  --modes "$MODES" --score-min "$SCORE_MIN" --min-len "$MIN_LEN" \
  --n-jobs "$THREADS" --genome "$GENOME"

echo "[scprinter-print] done: $(wc -l < "$OUT_BED" | tr -d ' ') footprints -> $OUT_BED"
