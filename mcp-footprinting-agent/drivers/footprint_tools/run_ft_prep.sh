#!/usr/bin/env bash
# footprint-tools PREP — runs in biotools. Index BAM/FASTA + sorted BED3 intervals.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"
BAM=""; PEAKS=""; REF=""; OUTDIR=""; THREADS=8
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --ref-fasta) REF="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
for r in BAM PEAKS REF OUTDIR; do [ -n "${!r}" ] || { echo "missing --$(echo "$r"|tr A-Z_ a-z-)" >&2; exit 2; }; done
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
mkdir -p "$OUTDIR"
[ -f "${REF}.fai" ] || samtools faidx "$REF"
[ -f "${BAM}.bai" ] || [ -f "${BAM}.csi" ] || samtools index -@ "$THREADS" "$BAM"
awk 'BEGIN{OFS="\t"} !/^#/ && NF>=3 {print $1,$2,$3}' "$PEAKS" | sort-bed - > "$OUTDIR/intervals.sorted.bed"
echo "[ft-prep] intervals: $(wc -l < "$OUTDIR/intervals.sorted.bed") -> $OUTDIR/intervals.sorted.bed"
