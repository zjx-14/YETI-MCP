#!/bin/bash
# MCP preparation entrypoint. Builds the existing driver command and execs it.
# --print-only writes that command to stdout and does not run the driver.
# Scientific flags come from argv. Address paths come from MCP_* environment.
set -euo pipefail

PRINT_ONLY=0
STAGE=""
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --print-only) PRINT_ONLY=1; shift ;;
    --stage) STAGE="${2:-}"; shift 2 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

: "${MCP_EXECUTION_ROOT:?MCP_EXECUTION_ROOT is required}"
: "${MCP_INPUT_DIR:?MCP_INPUT_DIR is required}"
: "${MCP_OUTPUT_DIR:?MCP_OUTPUT_DIR is required}"
: "${MCP_SAMPLE:?MCP_SAMPLE is required}"
: "${STAGE:?--stage is required}"

opt() {
  local key="$1" value=""
  local i=0
  while [ "$i" -lt "${#ARGS[@]}" ]; do
    if [ "${ARGS[$i]}" = "$key" ]; then
      value="${ARGS[$((i + 1))]:-}"
      printf '%s' "$value"
      return 0
    fi
    i=$((i + 1))
  done
  return 1
}

under_input() {
  local rel="$1"
  case "$rel" in
    @output/*) printf '%s/%s' "${MCP_OUTPUT_DIR%/}" "${rel#@output/}" ;;
    /*) printf '%s' "$rel" ;;
    *) printf '%s/%s' "${MCP_INPUT_DIR%/}" "$rel" ;;
  esac
}

DRIVERS="${MCP_EXECUTION_ROOT%/}/drivers"
OUT="${MCP_OUTPUT_DIR%/}"
cmd=()

case "$STAGE" in
  deaminase_prep)
    r1="$(opt --fastq-r1)" || { echo "deaminase_prep requires --fastq-r1" >&2; exit 2; }
    r2="$(opt --fastq-r2)" || { echo "deaminase_prep requires --fastq-r2" >&2; exit 2; }
    : "${MCP_BWA_INDEX:?MCP_BWA_INDEX is required for deaminase_prep}"
    cmd=(bash "$DRIVERS/deaminase/run_deaminase_prep.sh"
      --fastq-r1 "$(under_input "$r1")"
      --fastq-r2 "$(under_input "$r2")"
      --bwa-index "$MCP_BWA_INDEX"
      --outdir "$OUT/deaminase_prep"
      --sample "$MCP_SAMPLE")
    if mapq="$(opt --mapq-min)"; then cmd+=(--mapq-min "$mapq"); fi
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  pseudocutsite)
    bam="$(opt --bam)" || { echo "pseudocutsite requires --bam" >&2; exit 2; }
    peaks="$(opt --peaks)" || { echo "pseudocutsite requires --peaks" >&2; exit 2; }
    cmd=(bash "$DRIVERS/deaminase/run_pseudocutsite.sh"
      --bam "$(under_input "$bam")"
      --peaks "$(under_input "$peaks")"
      --outdir "$OUT/pseudocutsite")
    if [ -n "${MCP_CHROM_SIZES:-}" ]; then cmd+=(--chrom-sizes "$MCP_CHROM_SIZES"); fi
    if cov="$(opt --min-coverage)"; then cmd+=(--min-coverage "$cov"); fi
    if paired="$(opt --paired-end)"; then cmd+=(--paired-end "$paired"); fi
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  downsample)
    bam="$(opt --bam)" || { echo "downsample requires --bam" >&2; exit 2; }
    pct="$(opt --pct)" || { echo "downsample requires --pct" >&2; exit 2; }
    seed="$(opt --seed)" || { echo "downsample requires --seed" >&2; exit 2; }
    cmd=(bash "$DRIVERS/downsample/run_downsample.sh"
      --bam "$(under_input "$bam")"
      --outdir "$OUT/downsample"
      --pct "$pct"
      --seed "$seed"
      --sample "$MCP_SAMPLE")
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  peaks)
    bam="$(opt --bam)" || { echo "peaks requires --bam" >&2; exit 2; }
    cmd=(bash "$DRIVERS/peaks/run_peak_calling.sh"
      --bam "$(under_input "$bam")"
      --outdir "$OUT/peaks"
      --sample "$MCP_SAMPLE")
    if assay="$(opt --assay)"; then cmd+=(--assay "$assay"); fi
    if gsize="$(opt --genome-size)"; then cmd+=(--genome-size "$gsize"); fi
    if qv="$(opt --qvalue)"; then cmd+=(--qvalue "$qv"); fi
    if [ -n "${MCP_BLACKLIST:-}" ]; then cmd+=(--blacklist "$MCP_BLACKLIST"); fi
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  scatac_pseudobulk)
    frag="$(opt --fragments)" || { echo "scatac_pseudobulk requires --fragments" >&2; exit 2; }
    : "${MCP_CHROM_SIZES:?MCP_CHROM_SIZES is required for scatac_pseudobulk}"
    cmd=(bash "$DRIVERS/scatac_pseudobulk/run_scatac_pseudobulk.sh"
      --fragments "$(under_input "$frag")"
      --outdir "$OUT/scatac_pseudobulk"
      --chrom-sizes "$MCP_CHROM_SIZES"
      --sample "$MCP_SAMPLE")
    if mode="$(opt --mode)"; then cmd+=(--mode "$mode"); fi
    if cells="$(opt --min-cells)"; then cmd+=(--min-cells "$cells"); fi
    if peaks="$(opt --call-peaks)"; then cmd+=(--call-peaks "$peaks"); fi
    if assay="$(opt --assay)"; then cmd+=(--assay "$assay"); fi
    if gsize="$(opt --genome-size)"; then cmd+=(--genome-size "$gsize"); fi
    if paired="$(opt --paired-end)"; then cmd+=(--paired-end "$paired"); fi
    if bc="$(opt --barcodes)"; then cmd+=(--barcodes "$(under_input "$bc")"); fi
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  bedpe_pseudobulk)
    bedpe="$(opt --bedpe)" || { echo "bedpe_pseudobulk requires --bedpe" >&2; exit 2; }
    : "${MCP_CHROM_SIZES:?MCP_CHROM_SIZES is required for bedpe_pseudobulk}"
    cmd=(bash "$DRIVERS/scatac_pseudobulk/run_bedpe_pseudobulk.sh"
      --bedpe "$(under_input "$bedpe")"
      --outdir "$OUT/bedpe_pseudobulk"
      --chrom-sizes "$MCP_CHROM_SIZES"
      --sample "$MCP_SAMPLE")
    if ann="$(opt --ann-table)"; then cmd+=(--ann-table "$(under_input "$ann")"); fi
    if mode="$(opt --mode)"; then cmd+=(--mode "$mode"); fi
    if cells="$(opt --min-cells)"; then cmd+=(--min-cells "$cells"); fi
    if peaks="$(opt --call-peaks)"; then cmd+=(--call-peaks "$peaks"); fi
    if assay="$(opt --assay)"; then cmd+=(--assay "$assay"); fi
    if gsize="$(opt --genome-size)"; then cmd+=(--genome-size "$gsize"); fi
    if threads="$(opt --threads)"; then cmd+=(--threads "$threads"); fi
    ;;
  *)
    echo "unsupported preparation stage: $STAGE" >&2
    exit 2
    ;;
esac

if [ "$PRINT_ONLY" -eq 1 ]; then
  printf '%q ' "${cmd[@]}"
  printf '\n'
  exit 0
fi
exec "${cmd[@]}"
