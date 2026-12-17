#!/usr/bin/env bash
# CPU TraceBIND. The R driver is vendored beside this script.
# This entrypoint does not request a GPU and does not call the GPU image.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"
source "$HERE/../_lib/assay.sh"

BAM=""; PEAKS=""; OUTDIR=""; REF_FASTA=""; THREADS=4; ASSAY=""; PRE_SHIFTED=""
STEP12_WORKERS="4"; STEP12_SERIAL="0"; BARCODE_TAG="CB"
MITO_FDR_SEEDS="1:100"; SKIP_MITO_FDR="0"; MAX_PEAKS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --ref-fasta) REF_FASTA="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] && [ -n "$REF_FASTA" ] || {
  echo "usage: --bam --peaks --outdir --ref-fasta required" >&2; exit 2;
}
mkdir -p "$OUTDIR"
resolve_inputs
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"

RSCRIPT="Rscript"
command -v "$RSCRIPT" >/dev/null 2>&1 || { [ -x /opt/R/4.2.0/bin/Rscript ] && RSCRIPT=/opt/R/4.2.0/bin/Rscript; }
command -v "$RSCRIPT" >/dev/null 2>&1 || { echo "Rscript not found" >&2; exit 3; }

export OMP_NUM_THREADS="$THREADS" MKL_NUM_THREADS="$THREADS" OPENBLAS_NUM_THREADS="$THREADS"
export TRACEBIND_STEP12_WORKERS="$STEP12_WORKERS"
export TRACEBIND_BARCODE_TAG="$BARCODE_TAG"
export TRACEBIND_MITO_FDR_SEEDS="$MITO_FDR_SEEDS"
case "$STEP12_SERIAL" in 1|true|TRUE|yes) export TRACEBIND_STEP12_SERIAL=1;; esac
case "$SKIP_MITO_FDR" in 1|true|TRUE|yes) export TRACEBIND_SKIP_MITO_FDR=1;; esac
if [ -n "$MAX_PEAKS" ] && [ "$MAX_PEAKS" != "0" ]; then
  export TRACEBIND_MAX_PEAKS="$MAX_PEAKS"
fi

A="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
case "$A" in
  SCATAC) export TRACEBIND_SC_ATAC=1;;
esac
echo "[tracebind] CPU image, assay=$A, step12_workers=$STEP12_WORKERS"

"$RSCRIPT" "$HERE/tracebind_pipeline.R" "$OUTDIR" "$BAM" "$PEAKS" "$REF_FASTA" "$THREADS"

BED="$OUTDIR/results/footprints.bed"
if [ -s "$BED" ]; then
  cp "$BED" "$OUTDIR/footprints.bed"
else
  : > "$OUTDIR/footprints.bed"
  echo "[tracebind] no binding sites; wrote an empty footprints.bed"
fi
