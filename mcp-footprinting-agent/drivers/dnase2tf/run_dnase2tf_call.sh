#!/usr/bin/env bash
# DNase2TF CALL — runs in the dnase2tf image (has R pkg {dnase2tf}).
# Runs the vendored dnase2tf_cli.R (sources dnase2tf_patch.R beside it) over the
# per-chromosome compact files. Needs assemseqdir (per-chr genome seq) + a prebuilt
# PeakSeq mappability dir (mapfiledir: chr1b.out, chr2b.out, ...).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUTDIR=""; ASSEMSEQDIR=""; MAPDIR=""; BIAS="dimer"; THREADS=16; STEM="bam2compact_work"
MAXW="30"; MINW="6"; Z_THRESHOLD="2.0"; FDRS="0.01"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --assemseqdir) ASSEMSEQDIR="$2"; shift 2;; --mapdir) MAPDIR="$2"; shift 2;;
    --biascorrection) BIAS="$2"; shift 2;; --threads) THREADS="$2"; shift 2;; --stem) STEM="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
[ -d "$ASSEMSEQDIR" ] || { echo "assemseqdir not found: '$ASSEMSEQDIR' — set references.assemseqdir" >&2; exit 3; }
[ -d "$MAPDIR" ] || { echo "mapdir (prebuilt PeakSeq mappability) not found: '$MAPDIR' — set references.mapdir" >&2; exit 3; }
ls "$OUTDIR/${STEM}_chr"*.txt >/dev/null 2>&1 || { echo "no per-chr compact files ${STEM}_chr*.txt (run split first)" >&2; exit 3; }
PEAKS_BED="$OUTDIR/peaks_for_dnase2tf.bed"
[ -s "$PEAKS_BED" ] || { echo "peaks BED missing: $PEAKS_BED" >&2; exit 3; }
# Peak chromosomes with no compact file (chrY on an ENCODE bulk ATAC BED) make
# fread() fail inside mclapply and that core's other chromosomes are dropped.
python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
from compact import drop_peak_rows_without_compact
from pathlib import Path
dropped = drop_peak_rows_without_compact(
    Path(sys.argv[2]), str(Path(sys.argv[3]) / sys.argv[4])
)
if dropped:
    print("[dnase2tf-call] dropped peak chromosomes with no compact file: " + ",".join(dropped), flush=True)
' "$HERE" "$PEAKS_BED" "$OUTDIR" "$STEM"

echo "[dnase2tf-call] Rscript dnase2tf_cli.R (bias=$BIAS)"
Rscript "$HERE/dnase2tf_cli.R" \
  "datafilepath=$OUTDIR/$STEM" \
  "filename=$OUTDIR/peaks_for_dnase2tf.bed" \
  "mapfiledir=$MAPDIR" \
  "outputfilepath=$OUTDIR/dnase2tf_footprints" \
  "biascorrection=$BIAS" \
  "assemseqdir=$ASSEMSEQDIR" \
  "numworker=$THREADS" \
  "maxw=$MAXW" \
  "minw=$MINW" \
  "z_threshold=$Z_THRESHOLD" \
  "FDRs=$FDRS"
echo "[dnase2tf-call] done -> $OUTDIR/dnase2tf_footprints*"
