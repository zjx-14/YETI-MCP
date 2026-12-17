#!/usr/bin/env bash
# snATAC BEDPE fragments -> per-cell-type (or whole-library) pseudo-bulk BAMs +
# MACS2 peaks + bulk TOMLs. Route B ("faithful"): the ORIGINAL BEDPE is kept, so
# both mate blocks survive `bedtools bedpetobam` (unlike the fragments.tsv path,
# which collapses a fragment to 1bp endpoints via bed_layout.py).
#
# Runs inside the biotools image (bedtools + samtools + macs2 + python3).
#
#   run_bedpe_pseudobulk.sh --bedpe <sample.bedpe[.gz]> \
#     [--ann-table <sample\tbarcode\tcelltype TSV>] --sample <id> \
#     --outdir <dir> --chrom-sizes <hg38.chrom.sizes> \
#     [--mode by-celltype|library] [--min-cells 50] [--call-peaks 1] \
#     [--assay ATAC] [--threads 8] [--drivers /opt/mcp_drivers]
#
# by-celltype (default when --ann-table is given): split the sample's BEDPE by
# cell type, then build one pseudo-bulk per type under <outdir>/<slug>/.
# library: build a single pseudo-bulk from every fragment in <outdir>/.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRIVERS="$(cd "$HERE/.." && pwd)"

BEDPE=""; ANN_TABLE=""; SAMPLE="scatac"; OUTDIR=""; CHROM_SIZES=""
MODE=""; MIN_CELLS=50; CALL_PEAKS=1; ASSAY=""; GENOME_SIZE=""; THREADS=8
while [ $# -gt 0 ]; do
  case "$1" in
    --bedpe) BEDPE="$2"; shift 2;; --ann-table) ANN_TABLE="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --chrom-sizes) CHROM_SIZES="$2"; shift 2;; --mode) MODE="$2"; shift 2;;
    --min-cells) MIN_CELLS="$2"; shift 2;; --call-peaks) CALL_PEAKS="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --genome-size) GENOME_SIZE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --drivers) DRIVERS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# Unsubstituted {placeholders} (and empty) mean "not supplied".
for v in BEDPE ANN_TABLE CHROM_SIZES MODE SAMPLE ASSAY GENOME_SIZE; do
  case "${!v}" in ""|"{"*) printf -v "$v" '%s' "";; esac
done
[ -n "$BEDPE" ] && [ -n "$OUTDIR" ] && [ -n "$CHROM_SIZES" ] || {
  echo "usage: --bedpe --outdir --chrom-sizes required" >&2; exit 2; }
[ -n "$SAMPLE" ] || SAMPLE="scatac"
[ -n "$MODE" ] || { [ -n "$ANN_TABLE" ] && MODE="by-celltype" || MODE="library"; }
# Same aliases as assay_norm. Empty and unknown stay unresolved.
source "$HERE/../_lib/assay.sh"
raw="$ASSAY"
ASSAY=$(assay_norm "$raw") || {
  echo "[bedpe_pseudobulk] ERROR: assay ${raw:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
case "$CALL_PEAKS" in 1|true|TRUE|yes|YES) CALL_PEAKS=1;; *) CALL_PEAKS=0;; esac
if [ "$CALL_PEAKS" -eq 1 ] && [ -z "$GENOME_SIZE" ]; then
  echo "[bedpe_pseudobulk] ERROR: --genome-size is required when --call-peaks is 1. hs was not assumed." >&2
  exit 2
fi
[ -s "$BEDPE" ] || { echo "[bedpe_pseudobulk] missing BEDPE: $BEDPE" >&2; exit 2; }
[ -s "$CHROM_SIZES" ] || { echo "[bedpe_pseudobulk] missing chrom sizes: $CHROM_SIZES" >&2; exit 2; }
if [ "$MODE" = "by-celltype" ] && [ -z "$ANN_TABLE" ]; then
  echo "[bedpe_pseudobulk] mode=by-celltype requires --ann-table" >&2; exit 2
fi

BUILD="$DRIVERS/scatac_pseudobulk/build_bedpe_pseudobulk.sh"
SPLIT="$DRIVERS/scatac_pseudobulk/split_bedpe_by_celltype.py"
[ -f "$BUILD" ] || { echo "[bedpe_pseudobulk] missing $BUILD" >&2; exit 3; }
mkdir -p "$OUTDIR"

build_one() {  # <bedpe> <outdir> <bulk_name>
  local bedpe="$1" odir="$2" name="$3"
  local extra=()
  [ "$CALL_PEAKS" -eq 0 ] && extra=(--no-peaks)
  bash "$BUILD" --bedpe "$bedpe" --outdir "$odir" --name "$name" \
    --chrom-sizes "$CHROM_SIZES" --assay "$ASSAY" --genome-size "$GENOME_SIZE" \
    --threads "$THREADS" --drivers "$DRIVERS" "${extra[@]}"
}

if [ "$MODE" = "by-celltype" ]; then
  SPLIT_OUT="$OUTDIR/_split"
  mkdir -p "$SPLIT_OUT"
  python3 "$SPLIT" --bedpe "$BEDPE" --ann-table "$ANN_TABLE" \
    --sample "$SAMPLE" --outdir "$SPLIT_OUT"
  N=0; FAIL=0
  while IFS="$(printf '\t')" read -r SLUG CT NF NC; do
    [ "$SLUG" = "slug" ] && continue          # header
    [ -n "$SLUG" ] || continue
    case "${NC:-0}" in ''|*[!0-9]*) NC=0;; esac
    [ "$NC" -ge "$MIN_CELLS" ] || { echo "[bedpe_pseudobulk] skip $SLUG (n_cells=$NC < $MIN_CELLS)"; continue; }
    # One bad cell type (e.g. too few fragments for MACS2) must not sink the batch.
    if build_one "$SPLIT_OUT/$SLUG.bedpe.gz" "$OUTDIR/$SLUG" "${SAMPLE}_${SLUG}_pe_bulk"; then
      N=$((N + 1))
    else
      echo "[bedpe_pseudobulk] WARN: build failed for $SLUG" >&2
      FAIL=$((FAIL + 1))
    fi
  done < "$SPLIT_OUT/stats.tsv"
  echo "[bedpe_pseudobulk] built $N cell-type pseudo-bulks ($FAIL failed) under $OUTDIR"
  [ "$N" -gt 0 ] || { echo "[bedpe_pseudobulk] no pseudo-bulk produced" >&2; exit 4; }
else
  build_one "$BEDPE" "$OUTDIR" "${SAMPLE}_lib_pe_bulk"
  echo "[bedpe_pseudobulk] built library pseudo-bulk under $OUTDIR"
fi
