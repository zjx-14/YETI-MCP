#!/usr/bin/env bash
# Peaks ∩ FIMO (PWM-in-OCR baseline) — dedicated MCP driver.
#
# Registry:
#   bash {drivers}/peaks_fimo/run_peaks_fimo.sh \
#        --peaks {peaks} --fimo-root {fimo_root} --tf-list {tf_list} \
#        --outdir {outdir} --sample {sample}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PEAKS=""; FIMO_ROOT=""; TF_LIST=""; OUTDIR=""; SAMPLE="peaks_fimo"
while [ $# -gt 0 ]; do
  case "$1" in
    --peaks) PEAKS="$2"; shift 2;; --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$PEAKS" ] && [ -n "$FIMO_ROOT" ] && [ -n "$TF_LIST" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --peaks --fimo-root --tf-list --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"

python3 "$HERE/peaks_fimo_cli.py" \
  --peaks "$PEAKS" --fimo-root "$FIMO_ROOT" --tf-list "$TF_LIST" \
  --outdir "$OUTDIR" --sample "$SAMPLE"
