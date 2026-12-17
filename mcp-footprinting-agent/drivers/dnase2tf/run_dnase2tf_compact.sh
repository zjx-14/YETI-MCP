#!/usr/bin/env bash
# DNase2TF COMPACT — runs in the dnase2tf image (bam2compact.sh is in-image).
# narrowPeak -> BED3, then BAM -> compact cut file (deterministic sidecar).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; OUTDIR=""; ASSAY=""; PRE_SHIFTED=""
while [ $# -gt 0 ]; do
  case "$1" in --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;; esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
for r in BAM PEAKS OUTDIR; do [ -n "${!r}" ] || { echo "missing --$(echo "$r"|tr A-Z a-z)" >&2; exit 2; }; done
mkdir -p "$OUTDIR"

# narrowPeak (or any >=3-col BED, optionally gz) -> BED3
PK="$PEAKS"; [ "${PK##*.}" = "gz" ] && { gunzip -c "$PK" > "$OUTDIR/peaks_in.bed"; PK="$OUTDIR/peaks_in.bed"; }
grep -vE '^(#|track|browser)' "$PK" | awk 'NF>=3{print $1"\t"$2"\t"$3}' > "$OUTDIR/peaks_for_dnase2tf.bed"
[ -s "$OUTDIR/peaks_for_dnase2tf.bed" ] || { echo "no valid BED rows in $PEAKS" >&2; exit 1; }

# BAM -> compact (bam2compact.sh prints "<sam> <compact>"; use deterministic sidecar)
SAM="$OUTDIR/bam2compact_work.sam"; rm -f "$SAM"
bam2compact.sh "$BAM" "$SAM" || { echo "bam2compact.sh failed" >&2; exit 1; }
COMPACT="$OUTDIR/bam2compact_work_compact.txt"
[ -s "$COMPACT" ] || { echo "compact file not produced: $COMPACT" >&2; exit 1; }
rm -f "$SAM"

# DNase2TF reads a cut site off each compact record: the start for F reads, the end
# for R reads. That is the DNase-seq convention; for Tn5 libraries move both onto
# the insertion centre first (see drivers/_lib/assay.sh). No-op for DNase-seq.
assay_report dnase2tf "$ASSAY" "DNase-seq"
assay_shift_stranded "$COMPACT" "$COMPACT.shifted" "$ASSAY" 4 && mv -f "$COMPACT.shifted" "$COMPACT"
[ -s "$COMPACT" ] || { echo "no reads left after the assay shift" >&2; exit 1; }
echo "[dnase2tf-compact] -> $COMPACT (stem bam2compact_work)"
