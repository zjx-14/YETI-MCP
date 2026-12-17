#!/usr/bin/env bash
# BinDNase PREP phase — runs in the biotools image (needs pysam/bedtools).
# Builds the 8 matrices + test-site BEDs per TF via prepare_bindnase_data.py.
# FIMO tree layout: <fimo-root>/<TF>/<ACCESSION>/fimo.tsv
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; CHIP=""; TFS=""; FIMO_ROOT=""; CELLTYPE="sample"; OUTDIR=""; FLANK=98; MAPQ=1; ASSAY=""; PRE_SHIFTED=""
DEFAULT_TRAIN_CHROMS="chr1,chr2,chr3,chr4,chr5,chr6,chr7,chr8,chr9,chr10,chr11,chr12,chr13,chr14,chr15,chr16"
DEFAULT_TEST_CHROMS="chr17,chr18,chr19,chr20,chr21,chr22,chrX"
TRAIN_CHROMS="$DEFAULT_TRAIN_CHROMS"; TEST_CHROMS="$DEFAULT_TEST_CHROMS"
CHROM_MODE="holdout"; TRAIN_BAM=""; TRAIN_PEAKS=""; TRAIN_CHIP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --chip-bed) CHIP="$2"; shift 2;;
    --tfs) TFS="$2"; shift 2;; --fimo-root) FIMO_ROOT="$2"; shift 2;; --celltype) CELLTYPE="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --flank) FLANK="$2"; shift 2;; --mapq) MAPQ="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --train-chroms) TRAIN_CHROMS="$2"; shift 2;; --test-chroms) TEST_CHROMS="$2"; shift 2;;
    --chrom-mode) CHROM_MODE="$2"; shift 2;;
    --train-bam) TRAIN_BAM="$2"; shift 2;; --train-peaks) TRAIN_PEAKS="$2"; shift 2;;
    --train-chip-bed) TRAIN_CHIP="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
# Resolve the held-out split against the chromosomes actually present in the peaks
# (see drivers/_lib/chrom_split.sh).
source "$HERE/../_lib/chrom_split.sh"
chrom_split_unset "$TRAIN_CHROMS" && TRAIN_CHROMS="$DEFAULT_TRAIN_CHROMS"
chrom_split_unset "$TEST_CHROMS"  && TEST_CHROMS="$DEFAULT_TEST_CHROMS"
chrom_split_unset "$CHROM_MODE" && CHROM_MODE="holdout"
chrom_split_unset "$TRAIN_BAM" && TRAIN_BAM=""
chrom_split_unset "$TRAIN_PEAKS" && TRAIN_PEAKS=""
chrom_split_unset "$TRAIN_CHIP" && TRAIN_CHIP=""
if [ "$CHROM_MODE" = "cross_cell" ]; then
  [ -n "$TRAIN_BAM" ] && [ -n "$TRAIN_PEAKS" ] && [ -n "$TRAIN_CHIP" ] || {
    echo "cross_cell requires --train-bam --train-peaks --train-chip-bed" >&2; exit 2; }
  TRAIN_CHROMS="${DEFAULT_TRAIN_CHROMS},${DEFAULT_TEST_CHROMS}"
  TEST_CHROMS="$TRAIN_CHROMS"
fi

for req in BAM PEAKS CHIP TFS FIMO_ROOT OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]')" >&2; exit 2; }
done
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
if [ "$CHROM_MODE" != "cross_cell" ]; then
  resolve_chrom_split "$PEAKS" "$TRAIN_CHROMS" "$TEST_CHROMS" || exit 2
  TRAIN_CHROMS="$RESOLVED_TRAIN_CHROMS"; TEST_CHROMS="$RESOLVED_TEST_CHROMS"
fi

DATA="$OUTDIR/data"; mkdir -p "$DATA"
if [ "$CHROM_MODE" = "cross_cell" ]; then
  mkdir -p "$OUTDIR/cross_cell_train/data"
fi
# index the BAM if needed (biotools has samtools)
command -v samtools >/dev/null 2>&1 && [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true

IFS=',' read -ra TF_ARR <<< "$TFS"
for TF in "${TF_ARR[@]}"; do
  TF="$(echo "$TF" | xargs)"; [ -n "$TF" ] || continue
  FIMO_TSV=$(find "$FIMO_ROOT/$TF" -name fimo.tsv 2>/dev/null | sort | head -1 || true)
  if [ -z "$FIMO_TSV" ]; then echo "[$TF] no FIMO table under $FIMO_ROOT/$TF — skipping" >&2; continue; fi
  echo "[$TF] prepare (biotools)"
  if [ "$CHROM_MODE" = "cross_cell" ]; then
    python3 "$HERE/prepare_bindnase_data.py" --tf "$TF" --celltype "$CELLTYPE" \
      --fimo-tsv "$FIMO_TSV" --bam "$TRAIN_BAM" --peaks "$TRAIN_PEAKS" --chip-bed "$TRAIN_CHIP" \
      --out-dir "$OUTDIR/cross_cell_train/data" --flank "$FLANK" --mapq "$MAPQ" --assay "$ASSAY" \
      --train-chroms "$TRAIN_CHROMS" --test-chroms "$TEST_CHROMS" --site-role train \
      || { echo "[$TF] train prepare failed — skipping" >&2; continue; }
    python3 "$HERE/prepare_bindnase_data.py" --tf "$TF" --celltype "$CELLTYPE" \
      --fimo-tsv "$FIMO_TSV" --bam "$BAM" --peaks "$PEAKS" --chip-bed "$CHIP" \
      --out-dir "$DATA" --flank "$FLANK" --mapq "$MAPQ" --assay "$ASSAY" \
      --train-chroms "$TRAIN_CHROMS" --test-chroms "$TEST_CHROMS" --site-role predict \
      || echo "[$TF] predict prepare failed — skipping" >&2
  else
    python3 "$HERE/prepare_bindnase_data.py" --tf "$TF" --celltype "$CELLTYPE" \
      --fimo-tsv "$FIMO_TSV" --bam "$BAM" --peaks "$PEAKS" --chip-bed "$CHIP" \
      --out-dir "$DATA" --flank "$FLANK" --mapq "$MAPQ" --assay "$ASSAY" \
      --train-chroms "$TRAIN_CHROMS" --test-chroms "$TEST_CHROMS" \
      || echo "[$TF] prepare failed — skipping" >&2
  fi
done
echo "[bindnase-prep] done -> $DATA"
