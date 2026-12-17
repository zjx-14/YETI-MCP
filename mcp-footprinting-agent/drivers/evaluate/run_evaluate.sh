#!/usr/bin/env bash
# evaluate stage — AUPRC of footprints against a ChIP ground truth.
#
# Runs inside mltools (needs sklearn). Resolves footprints_scored.bed and applies
# optional DHS / score filters before calling the vendored run_evaluation.
#
# Registry command:
#   bash {drivers}/evaluate/run_evaluate.sh --footprint-bed {footprint_bed} \
#        --chip-bed {chip_bed} --fimo-root {fimo_root} --tf-list {tf_list} \
#        --motif-annotations {annotations} --outdir {outdir} --threads {threads} \
#        --peaks {peaks} --filter-peaks {filter_peaks} --min-score {min_score} \
#        --caller {caller}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$DRIVERS_DIR/_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3
export PYTHONPATH="$DRIVERS_DIR/evaluate:$DRIVERS_DIR/_lib:$DRIVERS_DIR/_vendor_pipeline${PYTHONPATH:+:$PYTHONPATH}"

FOOTPRINT_BED=""; CHIP_BED=""; FIMO_ROOT=""; TF_LIST=""; OUTDIR=""; THREADS=1
ANNOTATIONS=""; CACHE_ROOT=""; SCORE_KIND=""; PEAKS=""; FILTER_PEAKS=""; MIN_SCORE=""; CALLER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --footprint-bed) FOOTPRINT_BED="$2"; shift 2;;
    --chip-bed) CHIP_BED="$2"; shift 2;;
    --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    --motif-annotations) ANNOTATIONS="$2"; shift 2;;
    --cache-root) CACHE_ROOT="$2"; shift 2;;
    --score-kind) SCORE_KIND="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --filter-peaks) FILTER_PEAKS="$2"; shift 2;;
    --min-score) MIN_SCORE="$2"; shift 2;;
    --caller) CALLER="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

# --- preflight: the AUPRC definition must not change behind our backs ---
if ! "$MCP_PY" -c 'import sklearn.metrics' 2>/dev/null; then
  echo "[evaluate] ERROR: scikit-learn is missing from this image." >&2
  echo "[evaluate] utils/auprc.py would silently fall back to a manual average" >&2
  echo "[evaluate] precision whose tie-breaking differs from sklearn's, changing" >&2
  echo "[evaluate] the reported AUPRC. Refusing rather than reporting a number" >&2
  echo "[evaluate] that is not comparable to the rest of the benchmark." >&2
  echo "[evaluate] biotools is the right image for this stage — add scikit-learn to" >&2
  echo "[evaluate] its dockerfile and rebuild (software/BioTools). trace_docker and" >&2
  echo "[evaluate] mltools_docker also carry sklearn and return an identical value on" >&2
  echo "[evaluate] this metric, but mltools is a pinned python3.7 / numpy1.17 legacy" >&2
  echo "[evaluate] stack for footprint-tools — do not adopt it as the evaluate image." >&2
  exit 3
fi
"$MCP_PY" -c 'import sklearn; print("[evaluate] sklearn " + sklearn.__version__)' || true

for pair in "--footprint-bed:$FOOTPRINT_BED" "--chip-bed:$CHIP_BED" \
            "--fimo-root:$FIMO_ROOT" "--tf-list:$TF_LIST" "--outdir:$OUTDIR"; do
  [ -n "${pair#*:}" ] || { echo "[evaluate] ${pair%%:*} is required" >&2; exit 2; }
done

# Prefer footprints_scored.bed next to a legacy footprints_3.bed if present.
case "$FOOTPRINT_BED" in
  *footprints_3.bed)
    scored_sib="${FOOTPRINT_BED%footprints_3.bed}footprints_scored.bed"
    if [ -s "$scored_sib" ]; then
      echo "[evaluate] using sibling footprints_scored.bed instead of footprints_3.bed" >&2
      FOOTPRINT_BED="$scored_sib"
    fi
    ;;
esac

case "$ANNOTATIONS" in
  ""|"{"*) ;;
  *) case "$FOOTPRINT_BED" in
       *footprints_scored.bed|*footprints_3.bed|*eval_inputs*) ;;
       *) echo "[evaluate] NOTE: --motif-annotations is set but --footprint-bed is not a" >&2
          echo "[evaluate] footprints_scored.bed (or footprints_3.bed). The motif stage" >&2
          echo "[evaluate] rewrites footprint coordinates, so evaluate needs ITS output" >&2
          echo "[evaluate] BED, not the caller's original. If this aborts with" >&2
          echo "[evaluate] 'annotation/BED coordinate mismatch', pass" >&2
          echo "[evaluate] <motif outdir>/footprints_scored.bed here." >&2 ;;
     esac ;;
esac

ARGS=(--footprint-bed "$FOOTPRINT_BED" --chip-bed "$CHIP_BED" --fimo-root "$FIMO_ROOT"
      --tf-list "$TF_LIST" --outdir "$OUTDIR" --threads "$THREADS")
case "$ANNOTATIONS" in ""|"{"*) ;; *) ARGS+=(--motif-annotations-tsv "$ANNOTATIONS");; esac
case "$CACHE_ROOT"  in ""|"{"*) ;; *) ARGS+=(--cache-root "$CACHE_ROOT");; esac
case "$SCORE_KIND"  in ""|"{"*) ;; *) ARGS+=(--footprint-score-kind "$SCORE_KIND");; esac
case "$PEAKS"       in ""|"{"*) ;; *) ARGS+=(--peaks "$PEAKS");; esac
case "$MIN_SCORE"   in ""|"{"*) ;; *) ARGS+=(--min-score "$MIN_SCORE");; esac
case "$CALLER"      in ""|"{"*) ;; *) ARGS+=(--caller "$CALLER");; esac
# filter_peaks: accept 1/true/yes/on or bare --filter-peaks style via value "1"
case "$FILTER_PEAKS" in
  1|true|TRUE|yes|YES|on|ON) ARGS+=(--filter-peaks);;
  ""|"{"*) ;;
  *) ;;
esac

mkdir -p "$OUTDIR"
exec "$MCP_PY" "$DRIVERS_DIR/evaluate/evaluate_cli.py" "${ARGS[@]}"
