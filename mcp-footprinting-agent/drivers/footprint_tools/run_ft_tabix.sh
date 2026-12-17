#!/usr/bin/env bash
# footprint-tools TABIX — runs in biotools. Sort + bgzip + tabix the detect bedgraph
# (posterior reads the tabix-indexed file).
set -euo pipefail
OUTDIR=""
while [ $# -gt 0 ]; do case "$1" in --outdir) OUTDIR="$2"; shift 2;; *) echo "unknown arg: $1" >&2; exit 2;; esac; done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
BG="$OUTDIR/detect.bedgraph"; [ -s "$BG" ] || { echo "missing $BG (run calls first)" >&2; exit 3; }
sort-bed "$BG" > "$BG.sorted" && mv -f "$BG.sorted" "$BG"
bgzip -f -c "$BG" > "$BG.gz"
tabix -f -p bed "$BG.gz"
echo "[ft-tabix] -> $BG.gz"
