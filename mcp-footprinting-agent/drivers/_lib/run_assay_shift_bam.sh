#!/usr/bin/env bash
# Assay-normalize a BAM for callers that read it directly and expose no assay
# switch. Runs in the biotools helper image (needs pysam + samtools).
#
# DNase-seq  -> no shift is needed, so we publish the input path unchanged and
#               the caller step reads the original BAM.
# Tn5 assays -> tn5_shift_bam.py rewrites POS (+4 / -4), then sort + index.
#
# Writes <outdir>/assay_bam.path holding the BAM the caller step should use, so
# the next step never has to re-derive the assay decision.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/assay.sh"
source "$HERE/resolve_inputs.sh"

BAM=""; OUTDIR=""; ASSAY=""; TAG="assay-shift"; PRE_SHIFTED=""; THREADS=4
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --tag) TAG="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
# Shift the NORMALISED bam, not the raw input: a CRAM or fragments file reaching
# tn5_shift_bam.py here would either fail or get shifted a second time. This must
# precede assay_resolve — it can set PRE_SHIFTED, which is what assay_resolve reads.
resolve_inputs
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
PTR="$OUTDIR/assay_bam.path"

assay_report "$TAG" "$ASSAY" "DNase-style cut sites"
if ! assay_is_tn5 "$ASSAY"; then
  printf '%s\n' "$BAM" > "$PTR"
  command -v samtools >/dev/null 2>&1 && [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true
  echo "[$TAG] using the input BAM unchanged -> $BAM"
  exit 0
fi

RAW="$OUTDIR/assay_shifted.unsorted.bam"
OUT="$OUTDIR/assay_shifted.bam"
python3 "$HERE/tn5_shift_bam.py" --bam "$BAM" --out "$RAW" --assay "$ASSAY" --tag "$TAG"
# POS moved by up to 4 bp, so coordinate order is no longer guaranteed.
samtools sort -@ "$THREADS" -o "$OUT" "$RAW"
samtools index "$OUT"
rm -f "$RAW"
# Verify what we are about to hand downstream. A failed sort, a full disk, or a
# bind mount that has not flushed all leave a BAM that only fails later, inside
# the caller, as an opaque "truncated file". quickcheck is cheap and turns that
# into a clear error here. sync first: on a docker bind mount (macOS especially)
# the next container can otherwise observe a partially written file.
sync 2>/dev/null || true
if ! samtools quickcheck -v "$OUT" 2>/dev/null; then
  echo "[$TAG] ERROR: the shifted BAM did not pass samtools quickcheck: $OUT" >&2
  echo "[$TAG] It is truncated or malformed — refusing to hand it to the caller." >&2
  exit 1
fi
printf '%s\n' "$OUT" > "$PTR"
echo "[$TAG] assay-normalized BAM -> $OUT"
