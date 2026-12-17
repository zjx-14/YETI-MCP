#!/usr/bin/env bash
# Restrict FIMO to accessible peaks (pipeline default restrict_to_peaks=true).
# Runs in biotools (Python 3) before the msCentipede image step — same order as
# pipelines/mscentipede/mscentipede_learn_infer.py (peaks_filter then converter).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"

FIMO=""; PEAKS=""; OUTDIR=""; MOTIF_ID=""; RESTRICT=1
while [ $# -gt 0 ]; do
  case "$1" in
    --fimo) FIMO="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --motif-id) MOTIF_ID="$2"; shift 2;;
    --restrict-to-peaks) RESTRICT="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$FIMO" ] && [ -n "$OUTDIR" ] || { echo "usage: --fimo --outdir required" >&2; exit 2; }
resolve_inputs

if [ -d "$FIMO" ]; then
  F=$(find -L "$FIMO" \( -name 'fimo.tsv' -o -name 'fimo.tsv.gz' \) 2>/dev/null | sort | head -1 || true)
  [ -n "$F" ] || { echo "no fimo.tsv under $FIMO" >&2; exit 3; }
  FIMO="$F"
fi
[ -f "$FIMO" ] || { echo "FIMO file not found: $FIMO" >&2; exit 3; }

WORK="$OUTDIR/motif/mscentipede_fimo"; mkdir -p "$WORK"
POINT="$WORK/fimo.for_call.path"

case "$RESTRICT" in
  0|false|FALSE|no|NO|off|OFF) RESTRICT=0;;
  *) RESTRICT=1;;
esac

if [ "$RESTRICT" = "1" ]; then
  [ -n "$PEAKS" ] && [ -f "$PEAKS" ] || {
    echo "restrict_to_peaks=true (pipeline default) requires --peaks" >&2
    exit 2
  }
  if [[ "$FIMO" == *.gz ]]; then
    FILTERED="$WORK/fimo.in_peaks.tsv.gz"
  else
    FILTERED="$WORK/fimo.in_peaks.tsv"
  fi
  echo "[mscentipede-fimo] filter FIMO to peaks ($PEAKS)"
  ARGS=(python3 "$HERE/filter_fimo_cli.py" --fimo "$FIMO" --peaks "$PEAKS" --out "$FILTERED")
  [ -n "$MOTIF_ID" ] && ARGS+=(--motif-id "$MOTIF_ID")
  "${ARGS[@]}"
  printf '%s\n' "$FILTERED" > "$POINT"
else
  echo "[mscentipede-fimo] restrict_to_peaks=false — using genome-wide FIMO"
  printf '%s\n' "$FIMO" > "$POINT"
fi
echo "[mscentipede-fimo] wrote $POINT"
