#!/usr/bin/env bash
# ChromBPNet Fi-NeMo chain, Stages B-D — hit calling and the canonical footprints.bed.
# Runs in the FINEMO image (GPU, torch cu124). Port of stages B/C of the validated
# tmp_scripts/chrombpnet_contribs_finemo.sh plus build_finemo_bed from
# scripts/chrombpnet_finemo/chrombpnet_finemo_evaluate.py.
#
#   B  finemo extract-regions-chrombpnet-h5   -> regions.allpeaks.npz
#   C  finemo call-hits (-t 0.3 -l 0.7 -d cuda) -> hits.allpeaks/hits_unique.tsv
#   D  hits_unique.tsv -> footprints.bed (BED6, score = hit coefficient)
#
# PYTHONNOUSERSITE=1 is set for the same reason the pipeline passes --no-home:
# a host ~/.local torch would otherwise shadow the image's cu124 build and force CPU.
#
# Registry command (step 3 of ChromBPNet):
#   bash {drivers}/chrombpnet/run_finemo_hits.sh --outdir {outdir}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUTDIR=""; THRESHOLD="0.3"; LAMBDA="0.7"; WIDTH=1000; DEVICE="cuda"; MODISCO_H5=""
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;;
    --threshold) THRESHOLD="$2"; shift 2;;
    --lambda) LAMBDA="$2"; shift 2;;
    --width) WIDTH="$2"; shift 2;;
    --device) DEVICE="$2"; shift 2;;
    --modisco-h5) MODISCO_H5="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "[cf] --outdir is required" >&2; exit 2; }

export PYTHONNOUSERSITE=1

MODELDIR="$OUTDIR/chrombpnet_model"
HITDIR="$OUTDIR/hit_calling"
OP="$HITDIR/full_peaks"
REG="$HITDIR/regions.allpeaks.npz"
HITS="$HITDIR/hits.allpeaks"
[ -n "$MODISCO_H5" ] || \
  MODISCO_H5="$MODELDIR/auxiliary/interpret_subsample/modisco_results_profile_scores.h5"

[ -f "$OP.profile_scores.h5" ] || {
  echo "[cf] MISSING: $OP.profile_scores.h5 — run the contribs step first" >&2; exit 3; }
[ -f "$MODISCO_H5" ] || {
  echo "[cf] MISSING modisco results: $MODISCO_H5" >&2
  echo "[cf] Fi-NeMo calls hits against TF-MoDISco motifs. Either let the ChromBPNet" >&2
  echo "[cf] pipeline produce them under auxiliary/interpret_subsample/, or pass an" >&2
  echo "[cf] existing file with --modisco-h5." >&2
  exit 3; }

command -v finemo >/dev/null || {
  echo "[cf] 'finemo' not found — this step must run in the finemo image" >&2; exit 1; }

# --- Stage B: extract regions ---------------------------------------------------
if [ ! -f "$REG" ]; then
  echo "[cf] === Stage B: finemo extract-regions @ $(date) ==="; t=$SECONDS
  finemo extract-regions-chrombpnet-h5 -c "$OP.profile_scores.h5" \
    -p "$OP.interpreted_regions.bed" -w "$WIDTH" -o "$REG"
  echo "[cf] extract done in $((SECONDS-t))s"
else
  echo "[cf] regions present -> $REG (skip)"
fi

# --- Stage C: call hits ---------------------------------------------------------
echo "[cf] === Stage C: finemo call-hits @ $(date) ==="; t=$SECONDS
finemo call-hits -r "$REG" -m "$MODISCO_H5" -t "$THRESHOLD" -l "$LAMBDA" \
  -d "$DEVICE" -o "$HITS"
echo "[cf] call-hits done in $((SECONDS-t))s"
[ -f "$HITS/hits_unique.tsv" ] || { echo "[cf] FATAL: no $HITS/hits_unique.tsv" >&2; exit 4; }
echo "[cf] hits: $(wc -l < "$HITS/hits_unique.tsv" | tr -d ' ') loci"

# --- Stage D: canonical footprints.bed ------------------------------------------
python3 "$DRIVERS_DIR/finemo_hits_to_bed.py" \
  --hits "$HITS/hits_unique.tsv" --out "$OUTDIR/footprints.bed"
echo "[cf] DONE @ $(date)"
