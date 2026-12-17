#!/usr/bin/env bash
# scPrinter ENCODE — runs in the scprinter image on a GPU.
#
# Sets the BULK_* / SCPRINTER_* environment contract from encode_driver.py and
# runs the vendored bulk_encode_scprinter.py, which performs steps 4.1-4.7:
#   4.1 import_fragments      4.5 seq2print_train (GPU)
#   4.2 rename obs_names      4.6 seq_tfbs_seq2print (GPU)
#   4.3 sync_footprints       4.7 printer.close
#   4.4 seq_model_config
#
# THE SHIFT DECLARATION. scPrinter's plus_shift / minus_shift describe the shift
# ALREADY PRESENT in the input, not one to apply — the same contract as our
# --pre-shifted. Mirroring _resolve_import_shift_policy() upstream:
#
#   paired Tn5        prep wrote +4/-5 fragment endpoints  -> declare 4 / -5
#   single-end cuts   prep wrote unshifted BED6 cuts       -> declare 4 / -4, which
#                     makes scPrinter's own extra shift 0/-1 and so preserves the
#                     biological 5' cut at start (+) and end-1 (-)
#
# auto_detect_shift is disabled in both cases: we know what prep wrote, and
# letting scPrinter guess from the data can silently disagree.
#
# NOTE ON +4/-4: scPrinter internally converts +4/-5 to +4/-4 because +4/-4 sits
# closer to models of Tn5 sequence bias. That conversion is scPrinter's own and
# must NOT be duplicated by us (see drivers/_lib/assay.sh).
#
# Compute nodes have no network: SCPRINTER_DATA must point at a pre-staged
# scprinter cache holding the genome FASTA/GTF and the hg38 bias model.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

OUTDIR=""; SAMPLE="sample"; THREADS=8; GPU="0"; PROJECT=""; CACHE=""
MIN_FRAGMENTS="50"; MIN_TSSE="7"; STOP_AFTER=""; EPOCHS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --gpu-device) GPU="$2"; shift 2;;
    --project) PROJECT="$2"; shift 2;; --scprinter-data) CACHE="$2"; shift 2;;
    --min-fragments) MIN_FRAGMENTS="$2"; shift 2;; --min-tsse) MIN_TSSE="$2"; shift 2;;
    --stop-after) STOP_AFTER="$2"; shift 2;; --epochs) EPOCHS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
source "$(cd "$(dirname "$0")" && pwd)/../_lib/apply_method_config.sh" "$OUTDIR"
case "$CACHE" in "{"*) CACHE="";; esac
case "$PROJECT" in ""|"{"*) PROJECT="scPrinter_seq_${SAMPLE}_bulk";; esac
case "$EPOCHS" in "{"*) EPOCHS="";; esac
if [ -n "$EPOCHS" ]; then
  case "$EPOCHS" in *[!0-9]*|0) echo "--epochs must be a positive integer" >&2; exit 2;; esac
  export SCPRINTER_TRAIN_EPOCHS="$EPOCHS"
fi

WORK="$OUTDIR/seq2print"
FRAGS="$OUTDIR/staging/${SAMPLE}_frags.tsv.gz"
REGIONS="$WORK/regions.bed"
for f in "$FRAGS" "$REGIONS"; do
  [ -s "$f" ] || { echo "[scprinter] missing $f — run the prep step first" >&2; exit 3; }
done

# --- shift declaration, from what prep actually wrote ---
if [ ! -s "$OUTDIR/assay_resolved.txt" ]; then
  echo "[scprinter] ERROR: assay_resolved.txt is missing. ATAC was not assumed." >&2
  exit 2
fi
raw="$(cat "$OUTDIR/assay_resolved.txt")"
source "$HERE/../_lib/assay.sh"
A="$(assay_norm "$raw")" || {
  echo "[scprinter] ERROR: assay ${raw:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
case "$A" in
  DNASE|PSEUDOCUTSITE) PLUS=4; MINUS=-4
    echo "[scprinter] assay=$A: prep wrote unshifted single-end cuts -> declaring plus_shift=4 minus_shift=-4"
    echo "[scprinter]   (scPrinter's residual becomes 0/-1, preserving the true 5' cut)" ;;
  *)                   PLUS=4; MINUS=-5
    echo "[scprinter] assay=$A: prep wrote +4/-5 fragment endpoints -> declaring plus_shift=4 minus_shift=-5" ;;
esac

if [ -n "$CACHE" ]; then
  [ -d "$CACHE" ] || { echo "[scprinter] SCPRINTER_DATA not a directory: $CACHE" >&2; exit 3; }
  export SCPRINTER_DATA="$CACHE"
else
  echo "[scprinter] WARNING: no --scprinter-data cache given. Compute nodes have no" >&2
  echo "[scprinter]          network, so genome/bias downloads will fail." >&2
fi

export BULK_WORK_ROOT="$OUTDIR"
export BULK_SEQ2PRINT_DIR="$WORK"
export BULK_FRAGMENTS="$FRAGS"
export BULK_REGIONS_BED="$REGIONS"
export BULK_SAMPLE_NAME="$SAMPLE"
export BULK_THREADS="$THREADS"
export BULK_SEQ2PRINT_PROJECT="$PROJECT"
export BULK_GPU_DEVICE="$GPU"
export BULK_USE_WANDB="0"
export CUDA_VISIBLE_DEVICES="$GPU"
export SCPRINTER_MIN_FRAGMENTS="$MIN_FRAGMENTS"
export SCPRINTER_MIN_TSSE="$MIN_TSSE"
export SCPRINTER_IMPORT_AUTO_DETECT_SHIFT="0"
export SCPRINTER_IMPORT_PLUS_SHIFT="$PLUS"
export SCPRINTER_IMPORT_MINUS_SHIFT="$MINUS"
export SCPRINTER_IMPORT_LOW_MEMORY="0"
# Offline defaults — compute nodes have no network.
export NUMBA_DISABLE_JIT_CACHE="${NUMBA_DISABLE_JIT_CACHE:-1}"
export POOCH_ALLOW_UPDATES="${POOCH_ALLOW_UPDATES:-0}"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
export TRANSFORMERS_OFFLINE="${TRANSFORMERS_OFFLINE:-1}"
export WANDB_MODE="${WANDB_MODE:-offline}"
export PYTHONUNBUFFERED=1
[ -n "$STOP_AFTER" ] && case "$STOP_AFTER" in "{"*) ;; *) export SCPRINTER_ENCODE_STOP_AFTER="$STOP_AFTER";; esac

# The upstream host driver creates these before entering the image. The vendored
# in-container pipeline writes config_save_path directly and does not create its
# parent itself, so a standalone MCP run must establish the same directory tree.
mkdir -p "$WORK/configs" "$WORK/model" "$WORK/temp" "$WORK/log"
cd "$WORK"
echo "[scprinter] bulk_encode_scprinter.py (steps 4.1-4.7) sample=$SAMPLE threads=$THREADS gpu=$GPU"
BULK_ENCODE="$HERE/vendor/bulk_encode_scprinter.py"
[ -f "$BULK_ENCODE" ] || { echo "[scprinter] missing $BULK_ENCODE" >&2; exit 3; }
"$MCP_PY" "$BULK_ENCODE"
echo "[scprinter] encode done -> $WORK"
