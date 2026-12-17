#!/usr/bin/env bash
# footprint-tools POSTERIOR — runs in the footprint_tools image.
# Writes samples_meta.tsv (from beta.txt + dm.json + detect.bedgraph.gz), then
# ftd posterior via ftd_launcher.py -> posterior_run.bedgraph.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3
OUTDIR=""; SAMPLE="sample"; THREADS=1; POST_FDR="0.05"; POST_CUTOFF="-1.0"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --posterior-fdr) POST_FDR="$2"; shift 2;; --post-cutoff) POST_CUTOFF="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
BGZ="$OUTDIR/detect.bedgraph.gz"; DM="$OUTDIR/dm.json"; BETA="$OUTDIR/beta.txt"
INTERVALS="$OUTDIR/intervals.sorted.bed"
for f in "$BGZ" "$DM" "$BETA" "$INTERVALS"; do [ -s "$f" ] || { echo "missing $f" >&2; exit 3; }; done
read -r BA BB _ < "$BETA"
[ -n "${BA:-}" ] && [ -n "${BB:-}" ] || { echo "could not parse beta params from $BETA" >&2; exit 3; }

META="$OUTDIR/samples_meta.tsv"
printf 'id\ttabix_file\tdm_file\tbeta_a\tbeta_b\n%s\t%s\t%s\t%s\t%s\n' "$SAMPLE" "$BGZ" "$DM" "$BA" "$BB" > "$META"

echo "[ft-posterior] posterior"
"$MCP_PY" "$HERE/ftd_launcher.py" posterior --fdr_cutoff "$POST_FDR" --post_cutoff "$POST_CUTOFF" \
  --n_threads "$THREADS" --outprefix "$OUTDIR/posterior_run" "$META" "$INTERVALS"
echo "[ft-posterior] done -> $OUTDIR/posterior_run.bedgraph"
