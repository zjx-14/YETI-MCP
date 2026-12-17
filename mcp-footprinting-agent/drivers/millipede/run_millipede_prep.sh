#!/usr/bin/env bash
# MILLIPEDE PREP phase — runs in the biotools image (needs pysam/bedtools).
# Builds MILLIPEDE input matrices + test.sites.bed per TF via prepare_millipede_data.py
# (verbatim from the validated pipeline). Distinct from BinDNase: cut-count matrix +
# PWM specificity + labels + a single sites.bed per split.
# FIMO tree layout: <fimo-root>/<TF>/<ACCESSION>/fimo.tsv
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; CHIP=""; TFS=""; FIMO_ROOT=""; CELLTYPE="sample"; OUTDIR=""
FLANK=100; MAPQ=1; SEED=0; ASSAY=""; PRE_SHIFTED=""
# Pipeline default: unsupervised (FIMO∩peaks, no ChIP). Use --mode supervised for glm.
MODE="unsupervised"
DEFAULT_TRAIN_CHROMS="chr1,chr2,chr3,chr4,chr5,chr6,chr7,chr8,chr9,chr10,chr11,chr12,chr13,chr14,chr15,chr16"
DEFAULT_TEST_CHROMS="chr17,chr18,chr19,chr20,chr21,chr22,chrX"
TRAIN_CHROMS="$DEFAULT_TRAIN_CHROMS"; TEST_CHROMS="$DEFAULT_TEST_CHROMS"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --chip-bed) CHIP="$2"; shift 2;;
    --tfs) TFS="$2"; shift 2;; --fimo-root) FIMO_ROOT="$2"; shift 2;; --celltype) CELLTYPE="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --flank) FLANK="$2"; shift 2;; --mapq) MAPQ="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --seed) SEED="$2"; shift 2;; --mode) MODE="$2"; shift 2;;
    --train-chroms) TRAIN_CHROMS="$2"; shift 2;; --test-chroms) TEST_CHROMS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
# Unsubstituted registry placeholders count as unset.
case "${CHIP:-}" in ""|"{"*) CHIP="";; esac
case "${MODE:-}" in ""|"{"*) MODE="unsupervised";; esac
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
for req in BAM PEAKS TFS FIMO_ROOT OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]')" >&2; exit 2; }
done
if [ "$MODE" = "supervised" ]; then
  [ -n "$CHIP" ] || { echo "missing --chip-bed (required for --mode supervised)" >&2; exit 2; }
fi

DATA="$OUTDIR/data"; mkdir -p "$DATA"
command -v samtools >/dev/null 2>&1 && [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true

PREP_EXTRA=(--mode "$MODE" --assay "$ASSAY" --seed "$SEED")
if [ "$MODE" = "supervised" ]; then
  # Resolve the held-out split against chromosomes present in the peaks.
  source "$HERE/../_lib/chrom_split.sh"
  chrom_split_unset "$TRAIN_CHROMS" && TRAIN_CHROMS="$DEFAULT_TRAIN_CHROMS"
  chrom_split_unset "$TEST_CHROMS"  && TEST_CHROMS="$DEFAULT_TEST_CHROMS"
  resolve_chrom_split "$PEAKS" "$TRAIN_CHROMS" "$TEST_CHROMS" || exit 2
  TRAIN_CHROMS="$RESOLVED_TRAIN_CHROMS"; TEST_CHROMS="$RESOLVED_TEST_CHROMS"
  PREP_EXTRA+=(--chip-bed "$CHIP" --train-chroms "$TRAIN_CHROMS" --test-chroms "$TEST_CHROMS")
fi

IFS=',' read -ra TF_ARR <<< "$TFS"
for TF in "${TF_ARR[@]}"; do
  TF="$(echo "$TF" | xargs)"; [ -n "$TF" ] || continue
  FIMO_TSV=$(find "$FIMO_ROOT/$TF" -name fimo.tsv 2>/dev/null | sort | head -1 || true)
  if [ -z "$FIMO_TSV" ]; then echo "[$TF] no FIMO table under $FIMO_ROOT/$TF — skipping" >&2; continue; fi
  echo "[$TF] prepare (biotools, mode=$MODE)"
  python3 "$HERE/prepare_millipede_data.py" --tf "$TF" --celltype "$CELLTYPE" \
    --fimo-tsv "$FIMO_TSV" --bam "$BAM" --peaks "$PEAKS" \
    --out-dir "$DATA" --flank "$FLANK" --mapq "$MAPQ" \
    "${PREP_EXTRA[@]}" \
    || echo "[$TF] prepare failed — skipping" >&2
done
echo "[millipede-prep] done -> $DATA"
