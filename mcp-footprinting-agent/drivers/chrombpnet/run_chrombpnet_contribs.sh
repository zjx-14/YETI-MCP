#!/usr/bin/env bash
# ChromBPNet Fi-NeMo chain, Stage A — all-peaks profile contributions.
# Runs in the chrombpnet image (GPU). Port of stage A of the validated
# tmp_scripts/chrombpnet_contribs_finemo.sh.
#
# Produces <outdir>/hit_calling/full_peaks.profile_scores.h5 (+ .interpreted_regions.bed),
# which Stage B (finemo, separate image) consumes.
#
# Registry command (step 2 of ChromBPNet):
#   bash {drivers}/chrombpnet/run_chrombpnet_contribs.sh --outdir {outdir} \
#        --genome-fasta {genome_fasta} --chrom-sizes {chrom_sizes}
set -euo pipefail
export PYTHONNOUSERSITE=1

OUTDIR=""; REF=""; CHROM_SIZES=""; GPU_DEVICE="0"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;;
    --genome-fasta) REF="$2"; shift 2;;
    --chrom-sizes) CHROM_SIZES="$2"; shift 2;;
    --gpu-device) GPU_DEVICE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] && [ -n "$REF" ] && [ -n "$CHROM_SIZES" ] || {
  echo "[cf] --outdir, --genome-fasta and --chrom-sizes are required" >&2; exit 2; }

export CUDA_VISIBLE_DEVICES="$GPU_DEVICE"
MODELDIR="$OUTDIR/chrombpnet_model"
HITDIR="$OUTDIR/hit_calling"
MODEL_H5="$MODELDIR/models/chrombpnet_nobias.h5"
PEAKS="$MODELDIR/auxiliary/filtered.peaks.bed"
OP="$HITDIR/full_peaks"

for f in "$MODEL_H5" "$PEAKS"; do
  [ -f "$f" ] || { echo "[cf] MISSING: $f (run the ChromBPNet training step first)" >&2; exit 3; }
done
mkdir -p "$HITDIR"

echo "[cf] model=$MODEL_H5"
echo "[cf] peaks=$PEAKS ($(wc -l < "$PEAKS" | tr -d ' ') regions)"

if [ -f "$OP.profile_scores.h5" ]; then
  echo "[cf] contribs present -> $OP.profile_scores.h5 (skip)"
  exit 0
fi

echo "[cf] === Stage A: chrombpnet contribs_bw (GPU) @ $(date) ==="
t=$SECONDS
# The trailing .bw write via pyBigWig can crash on non-lexically-sorted peaks
# ("entries out of order"); Fi-NeMo needs only the .h5, so a non-zero exit is
# tolerated as long as the h5 landed.
chrombpnet contribs_bw -m "$MODEL_H5" -r "$PEAKS" -g "$REF" -c "$CHROM_SIZES" \
  -pc profile -op "$OP" \
  || echo "[cf] contribs_bw exit $? (bigwig write may have failed; verifying h5 ...)"
[ -f "$OP.profile_scores.h5" ] || { echo "[cf] FATAL: no $OP.profile_scores.h5" >&2; exit 4; }
echo "[cf] contribs done in $((SECONDS-t))s (h5 present)"
