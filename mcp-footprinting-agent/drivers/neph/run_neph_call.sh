#!/usr/bin/env bash
# Neph CALL — runs in the fp2012 image, which has fp2012 + awk/xargs and nothing else.
# Consumes the per-chromosome cleavage vectors written by run_neph_prep.sh.
set -euo pipefail

OUTDIR=""; THREADS=8; FLANKMIN=3; FLANKMAX=10; CENTERMIN=6; CENTERMAX=40
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --flankmin) FLANKMIN="$2"; shift 2;; --flankmax) FLANKMAX="$2"; shift 2;;
    --centermin) CENTERMIN="$2"; shift 2;; --centermax) CENTERMAX="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
source "$(cd "$(dirname "$0")" && pwd)/../_lib/apply_method_config.sh" "$OUTDIR"
CHRDIR="$OUTDIR/chrom_txt"; FPDIR="$OUTDIR/footprints"; mkdir -p "$FPDIR"
[ -s "$OUTDIR/chrom.list" ] || { echo "[neph-call] missing $OUTDIR/chrom.list — run prep first" >&2; exit 3; }
PREFIX="$(cat "$OUTDIR/prefix.txt")"

export CHRDIR FPDIR PREFIX FLANKMIN FLANKMAX CENTERMIN CENTERMAX
run_fp() {
  local chrom="$1"
  local inp="$CHRDIR/${PREFIX}.${chrom}.txt"
  local out="$FPDIR/${PREFIX}.${chrom}.footprints.txt"
  [ -s "$inp" ] || return 0
  fp2012 --flankmin "$FLANKMIN" --flankmax "$FLANKMAX" \
         --centermin "$CENTERMIN" --centermax "$CENTERMAX" "$inp" > "$out" \
    || { rm -f "$out"; echo "fp2012 failed on $chrom" >&2; }
}
export -f run_fp
echo "[neph-call] fp2012"
xargs -a "$OUTDIR/chrom.list" -P "$THREADS" -I{} bash -c 'run_fp "$@"' _ {}
echo "[neph-call] done -> $FPDIR"
