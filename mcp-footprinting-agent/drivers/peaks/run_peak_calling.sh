#!/usr/bin/env bash
# Peak calling — runs in the biotools image.
#
# MACS2 is in biotools (2.2.9.1); the scprinter image ships macs3 only, so this
# stage is pinned to biotools rather than run inside a caller's own image.
#
# The recipe is the validated pipeline's (access_atac_prep/pipeline.py step3 and
# runners/run_scatac_pseudobulk.py):
#   macs2 callpeak -t <bam> -f BAMPE -g <hs|mm> -n <sample> --outdir <out>/peaks \
#     --nomodel --shift -100 --extsize 200 -q 0.05
#
# Two deviations, both to avoid a silent failure rather than to change results:
#   * -f BAMPE is only used when the BAM actually has paired reads. MACS2 errors
#     out on BAMPE with single-end input, and a lot of DNase data is single-end.
#   * --shift/--extsize describe the Tn5 nucleosome-free window. They are kept
#     for Tn5 assays and dropped for DNase, where the read 5' end is already the
#     cut and an artificial 200bp extension would blur the signal.
# Paired input also gets --keep-dup all, matching utils/scatac_pseudobulk.py
# macs2_callpeaks. Single-end DNase does not.
# Override the whole lot with --macs-args if you need the exact upstream string.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"

BAM=""; OUTDIR=""; SAMPLE="sample"; ASSAY=""; GENOME_SIZE=""; QVALUE="0.05"
MACS_ARGS=""; THREADS=8
BLACKLIST=""; CHROMS=""; MIN_WIDTH=0; MAX_WIDTH=0; RESIZE=0; TOP_N=0; MAX_REGIONS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --genome-size) GENOME_SIZE="$2"; shift 2;; --qvalue) QVALUE="$2"; shift 2;;
    --macs-args) MACS_ARGS="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --blacklist) BLACKLIST="$2"; shift 2;; --chroms) CHROMS="$2"; shift 2;;
    --min-width) MIN_WIDTH="$2"; shift 2;; --max-width) MAX_WIDTH="$2"; shift 2;;
    --resize) RESIZE="$2"; shift 2;; --top-n) TOP_N="$2"; shift 2;;
    --max-regions) MAX_REGIONS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --outdir required" >&2; exit 2; }
# MACS2 cannot read a fragments file or a CRAM; step 1 converted it, and without
# this the raw path is used and MACS2 dies in its BAM parser with
# "struct.error: unpack requires a buffer of 4 bytes", which names nothing.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/_lib/resolve_inputs.sh"
resolve_inputs
# Unsubstituted {placeholders} mean "not supplied".
for v in MACS_ARGS BLACKLIST CHROMS GENOME_SIZE QVALUE ASSAY; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
if [ -z "$GENOME_SIZE" ]; then
  echo "[peaks] ERROR: --genome-size is required. hs was not assumed." >&2
  exit 2
fi
if [ -z "$ASSAY" ]; then
  echo "[peaks] ERROR: --assay is required. ATAC was not assumed." >&2
  exit 2
fi
assay_norm "$ASSAY" >/dev/null || {
  echo "[peaks] ERROR: assay $ASSAY is unresolved. DNASE was not assumed." >&2
  exit 2
}
[ -n "$QVALUE" ] || QVALUE="0.05"
for v in MIN_WIDTH MAX_WIDTH RESIZE TOP_N MAX_REGIONS; do
  case "${!v}" in ""|"{"*) printf -v "$v" '%s' "0";; esac
done

command -v macs2 >/dev/null 2>&1 || {
  echo "[peaks] ERROR: macs2 not found in this image." >&2
  echo "[peaks] This stage must run in biotools (macs2 2.2.9.1); the scprinter" >&2
  echo "[peaks] image ships macs3 only." >&2
  exit 3; }

command -v samtools >/dev/null 2>&1 || {
  echo "[peaks] ERROR: samtools is required to read the BAM before MACS2." >&2
  echo "[peaks] Single-end (-f BAM) was not assumed." >&2
  exit 3
}
PKDIR="$OUTDIR/peaks"; mkdir -p "$PKDIR"
if [ ! -f "${BAM}.bai" ]; then
  samtools index "$BAM"
fi

# --- paired-end detection: MACS2 errors on -f BAMPE with single-end input ---
FMT="BAM"
NPAIR=$(samtools view -c -f 1 "$BAM" 2>/dev/null | head -1 || echo 0)
[ "${NPAIR:-0}" -gt 0 ] 2>/dev/null && FMT="BAMPE"

A="$(assay_norm "$ASSAY")"
assay_report peaks "$A" "MACS2"
if [ -n "$MACS_ARGS" ]; then
  # shellcheck disable=SC2206
  EXTRA=($MACS_ARGS)
  echo "[peaks] using caller-supplied --macs-args: $MACS_ARGS"
elif assay_is_tn5 "$A"; then
  EXTRA=(--nomodel --shift -100 --extsize 200)
else
  # DNase: the 5' end already is the cut; do not extend it into a 200bp window.
  EXTRA=(--nomodel)
  echo "[peaks] non-Tn5 assay: dropping the Tn5 --shift/--extsize window"
fi
# Paired pseudo-bulk keeps duplicate fragments. The benchmark scATAC caller
# passes --keep-dup all whenever the BAM is paired; single-end DNase does not.
if [ "$FMT" = "BAMPE" ]; then
  EXTRA+=(--keep-dup all)
fi

echo "[peaks] macs2 callpeak -f $FMT -g $GENOME_SIZE -q $QVALUE ${EXTRA[*]}"
macs2 callpeak -t "$BAM" -f "$FMT" -g "$GENOME_SIZE" -n "$SAMPLE" --outdir "$PKDIR" \
  "${EXTRA[@]}" -q "$QVALUE"

RAW="$PKDIR/${SAMPLE}_peaks.narrowPeak"
[ -s "$RAW" ] || { echo "[peaks] ERROR: MACS2 produced no peaks -> $RAW" >&2; exit 1; }
echo "[peaks] MACS2 called $(wc -l < "$RAW" | tr -d ' ') peaks"

# --- filter / subset / resize ---
OUT="$OUTDIR/peaks.narrowPeak"
python3 "$HERE/filter_peaks.py" --in-peaks "$RAW" --out-peaks "$OUT" \
  --blacklist "$BLACKLIST" --chroms "$CHROMS" \
  --min-width "$MIN_WIDTH" --max-width "$MAX_WIDTH" --resize "$RESIZE" \
  --top-n "$TOP_N" --max-regions "$MAX_REGIONS"

cp -f "$OUT" "$OUTDIR/peaks.bed"
echo "[peaks] done: $(wc -l < "$OUT" | tr -d ' ') peaks -> $OUT"
