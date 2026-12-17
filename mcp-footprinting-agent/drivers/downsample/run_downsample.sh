#!/usr/bin/env bash
# Subsample an aligned BAM to ~pct% of reads (samtools view --subsample).
#
# Dedicated MCP port of pipeline utils/downsample.downsample_bam_reads — no
# shared-cache / TOML machinery; one BAM in, one indexed BAM out.
#
# Registry:
#   bash {drivers}/downsample/run_downsample.sh --bam {bam} --outdir {outdir} \
#        --pct {pct} --seed {seed} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; OUTDIR=""; PCT="50"; SEED="1"; THREADS=4; SAMPLE="downsample"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --pct) PCT="$2"; shift 2;; --seed) SEED="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --bam --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
resolve_inputs
for v in PCT SEED; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
[ -n "$PCT" ] || PCT=50
[ -n "$SEED" ] || SEED=1

command -v samtools >/dev/null 2>&1 || {
  echo "[downsample] samtools not found" >&2; exit 3; }

OUT_BAM="$OUTDIR/downsampled.bam"
PCT_INT="${PCT%%.*}"
if [ "$PCT_INT" -ge 100 ] 2>/dev/null; then
  echo "[downsample] pct>=100 — linking source BAM"
  ln -sf "$BAM" "$OUT_BAM" 2>/dev/null || cp -f "$BAM" "$OUT_BAM"
  [ -f "${BAM}.bai" ] && ln -sf "${BAM}.bai" "${OUT_BAM}.bai" 2>/dev/null \
    || samtools index -@ "$THREADS" "$OUT_BAM"
else
  # samtools --subsample is a probability in (0,1]; keep ~pct% of reads.
  FRAC=$(awk -v p="$PCT" 'BEGIN{f=p/100; if(f<=0)f=0.000001; if(f>1)f=1; printf "%.6f", f}')
  echo "[downsample] samtools view --subsample $FRAC --subsample-seed $SEED"
  samtools view -@ "$THREADS" -b \
    --subsample "$FRAC" --subsample-seed "$SEED" \
    -o "$OUT_BAM" "$BAM"
  samtools index -@ "$THREADS" "$OUT_BAM"
fi

N=$(samtools view -c "$OUT_BAM" 2>/dev/null || echo 0)
python3 - <<PY
import json
from pathlib import Path
Path("$OUTDIR/summary.json").write_text(json.dumps({
    "sample": "$SAMPLE",
    "source_bam": "$BAM",
    "out_bam": "$OUT_BAM",
    "pct": float("$PCT"),
    "seed": int("$SEED"),
    "n_reads": int("$N"),
}, indent=2) + "\n")
PY
echo "[downsample] wrote $OUT_BAM ($N reads)"
