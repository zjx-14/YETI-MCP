#!/usr/bin/env bash
# footprint-tools MERGE — biotools. Canonical evaluate BED is denovo FDR 0.01
# scored with detect.bedgraph -log10(FDR) (pipeline ft_bed.py). Posterior merge
# is retained as a sidecar and is never copied to footprints.bed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUTDIR=""; COL=4; THRESH="0.01"; FDR_LIST="0.001,0.01,0.05"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;;
    --col) COL="$2"; shift 2;;
    --thresh) THRESH="$2"; shift 2;;
    --fdr-list) FDR_LIST="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"

# Sidecar posterior merge (not canonical).
PB="$OUTDIR/posterior_run.bedgraph"
if [ -s "$PB" ]; then
  PDIR="$OUTDIR/footprints_posterior"; mkdir -p "$PDIR"
  MERGED="$PDIR/interval.posterior.merged.bed"
  SCALE=$(awk -v col="$COL" 'NR<=5000 && !/^#/ && !/^track/ {v=$col+0; if(v>m)m=v} END{print (m<=1)?"prob":"neglog"}' "$PB")
  echo "[ft-merge] posterior sidecar scale=$SCALE (not used as footprints.bed)"
  if [ "$SCALE" = "prob" ]; then
    awk -v OFS="\t" -v col="$COL" -v thresh="$THRESH" '!/^#/ && NF>=col && ($col+0)>=thresh {print $1,($2+0)-3,($3+0)+3}' "$PB" \
      | sort-bed - | bedops -m - > "$MERGED"
  else
    awk -v OFS="\t" -v col="$COL" -v thresh="$THRESH" '!/^#/ && NF>=col && ($col+0)>=-log(thresh) {print $1,($2+0)-3,($3+0)+3}' "$PB" \
      | sort-bed - | bedops -m - > "$MERGED"
  fi
else
  echo "[ft-merge] no posterior_run.bedgraph — skipping posterior sidecar" >&2
fi

python3 "$HERE/ft_canonical_bed.py" --outdir "$OUTDIR" --fdr-list "$FDR_LIST"
echo "[ft-merge] canonical footprints.bed is denovo FDR 0.01 + detect -log10(FDR)"
