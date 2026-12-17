#!/usr/bin/env bash
# FLR FIT phase — runs in the FLR image (R + mixtools/gtools/GenomicRanges/IRanges).
# For each prepared per-motif work dir, runs the verbatim flr_mixture_fit.R (which
# sources MixtureModel.r via FLR_MIXTUREMODEL_R) -> work/flr_motif_scores.tsv.
#
# Only FLR_MIXTUREMODEL_R is required; components/background/fixed_bg have R defaults
# (2 / Seq / T). FLR_SEQBIAS_TXT is optional (a sequence-bias table).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"

OUTDIR=""; RSCRIPT="Rscript"; COMPONENTS="2"; BACKGROUND="Seq"; FIXED_BG="T"
ASSAY=""; ATAC_SHIFT="0"; PRE_SHIFTED=""
# Seq background (default) needs RebuildSignal.pl + SeqBias.txt; the flr image ships
# them under /app/FootprintMixture. flr_mixture_fit.R copies these into the work dir.
SEQBIAS="/app/FootprintMixture/SeqBias.txt"; REBUILD_PL="/app/FootprintMixture/RebuildSignal.pl"
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --rscript) RSCRIPT="$2"; shift 2;;
    --components) COMPONENTS="$2"; shift 2;; --background) BACKGROUND="$2"; shift 2;;
    --fixed-bg) FIXED_BG="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --atac-shift) ATAC_SHIFT="$2"; shift 2;; --seqbias) SEQBIAS="$2"; shift 2;;
    --rebuild-pl) REBUILD_PL="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
# The registry passes --pre-shifted to BOTH flr steps. This one does not shift
# reads — run_flr_prep.sh already did — but it exports FLR_ASSAY for the R
# side, so it must export the RESOLVED assay. Passing the raw label here
# while prep passed the resolved one would let the R code correct a second
# time. Without this the step did not merely mis-handle the flag, it died on
# it: "unknown arg: --pre-shifted", so FLR could never complete.
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
# resolve an Rscript (FLR image ships R under /opt/R/4.2.0)
command -v "$RSCRIPT" >/dev/null 2>&1 || { [ -x /opt/R/4.2.0/bin/Rscript ] && RSCRIPT=/opt/R/4.2.0/bin/Rscript; }
command -v "$RSCRIPT" >/dev/null 2>&1 || { echo "Rscript not found — set --rscript" >&2; exit 3; }

export FLR_MIXTUREMODEL_R="$HERE/MixtureModel.r"
export FLR_COMPONENTS="$COMPONENTS" FLR_BACKGROUND="$BACKGROUND" FLR_FIXED_BG="$FIXED_BG"
export FLR_ASSAY="$ASSAY" FLR_ATAC_SHIFT="$ATAC_SHIFT"
[ -n "$SEQBIAS" ] && export FLR_SEQBIAS_TXT="$SEQBIAS"
[ -n "$REBUILD_PL" ] && export FLR_REBUILD_PL="$REBUILD_PL"

n=0; ok=0
for WORK in "$OUTDIR"/by_motif/*/work; do
  [ -d "$WORK" ] || continue
  [ -f "$WORK/cuts.tsv" ] || { echo "[flr-fit] $(basename "$(dirname "$WORK")"): no prep tables — skipping" >&2; continue; }
  n=$((n+1))
  echo "[flr-fit] $(basename "$(dirname "$WORK")")"
  if "$RSCRIPT" "$HERE/flr_mixture_fit.R" "$WORK"; then ok=$((ok+1)); else
    echo "[flr-fit] $(basename "$(dirname "$WORK")") failed — skipping" >&2; fi
done
[ "$ok" -gt 0 ] || { echo "no motif fit completed" >&2; exit 4; }
echo "[flr-fit] done: $ok/$n motif fits -> $OUTDIR/by_motif"
