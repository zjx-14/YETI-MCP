#!/usr/bin/env bash
# msCentipede driver (PLAIN model) — port of pipelines/mscentipede/mscentipede_learn_infer.py
# (PLAIN only), restructured for the MCP container.
#
# Peak restriction happens in biotools via run_mscentipede_filter_fimo.sh
# (peaks_filter.py, pipeline default restrict_to_peaks=true). This script then:
#   filtered FIMO -> motifs.gz (fimo_to_mscentipede_motifs_py2.py, verbatim) ->
#   python2 call_binding.py learn/infer (PLAIN) -> posterior -> footprints.bed
#
# PLAIN model = --model msCentipede with NO --bam_file_genomicdna.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; FIMO=""; OUTDIR=""; THREADS=8; APP="/app/msCentipede"
PROTOCOL=""; ASSAY=""; PRE_SHIFTED=""; WINDOW=128; BATCH=10000; RESTARTS=1; MINTOL="1e-6"
MAXITER=""; MOTIF_ID=""; POSTPR_MIN="0.5"; PRINT_SHIFTS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --fimo) FIMO="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --app) APP="$2"; shift 2;;
    --protocol) PROTOCOL="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --window) WINDOW="$2"; shift 2;;
    --batch) BATCH="$2"; shift 2;; --restarts) RESTARTS="$2"; shift 2;; --mintol) MINTOL="$2"; shift 2;;
    --maxiter) MAXITER="$2"; shift 2;;
    --motif-id) MOTIF_ID="$2"; shift 2;; --postpr-min) POSTPR_MIN="$2"; shift 2;;
    --print-shifts) PRINT_SHIFTS=1; shift;;
    --peaks) shift 2;;  # peaks handled in filter step; accept/ignore for template safety
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --outdir required" >&2; exit 2; }
resolve_inputs
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
# method_config.env sets MAXITER (pipeline benchmark default 100).
MAXITER_N="${MAXITER:-0}"
case "$MAXITER_N" in
  ''|*[!0-9-]*) MAXITER_N=0 ;;
esac
MAXITER_ARG=""
if [ "$MAXITER_N" -gt 0 ] 2>/dev/null; then
  MAXITER_ARG="--maxiter $MAXITER_N"
  echo "[mscentipede] EM maxiter=$MAXITER_N (use mscentipede-maxiter image when capped)" >&2
fi

# --protocol ATAC_seq applies MSCENTIPEDE_ATAC_PLUS_SHIFT / MINUS_SHIFT
# (default +4/−5). Residuals against that target:
#   4/-5                                already there → 0/0
#   4/-4 (PRINT/scPrinter)              minus strand is 1 bp short → 0/-1
#   raw                                 apply the full +4/−5
# An empty Tn5 record stops; 4/-5 is not assumed.
MODE=$(assay_pre_shifted_mode "$PRE_SHIFTED") || exit $?
NORM=$(assay_norm "$ASSAY") || {
  echo "[mscentipede] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
assay_require_tn5_shift_record "$ASSAY" "$PRE_SHIFTED" || exit $?
if [ -z "$PROTOCOL" ]; then
  if assay_is_tn5 "$ASSAY"; then PROTOCOL="ATAC_seq"; else PROTOCOL="DNase_seq"; fi
fi
if [ "$PROTOCOL" = ATAC_seq ]; then
  if [ "$MODE" = PRESHIFT45 ]; then
    export MSCENTIPEDE_ATAC_PLUS_SHIFT=0
    export MSCENTIPEDE_ATAC_MINUS_SHIFT=0
    echo "[mscentipede] Cell Ranger +4/-5 already applied: --protocol ATAC_seq shift 0/0" >&2
  elif [ "$MODE" = PRESHIFT44 ]; then
    export MSCENTIPEDE_ATAC_PLUS_SHIFT=0
    export MSCENTIPEDE_ATAC_MINUS_SHIFT=-1
    echo "[mscentipede] pre-shifted +4/-4: --protocol ATAC_seq shift 0/-1 (minus strand still owes 1 bp)" >&2
  else
    export MSCENTIPEDE_ATAC_PLUS_SHIFT=4
    export MSCENTIPEDE_ATAC_MINUS_SHIFT=-5
    echo "[mscentipede] raw Tn5: --protocol ATAC_seq shift +4/-5" >&2
  fi
fi
if [ "$PRINT_SHIFTS" = 1 ]; then
  printf 'protocol=%s\nplus=%s\nminus=%s\n' "$PROTOCOL" \
    "${MSCENTIPEDE_ATAC_PLUS_SHIFT-}" "${MSCENTIPEDE_ATAC_MINUS_SHIFT-}"
  exit 0
fi

[ -f "$APP/call_binding.py" ] || { echo "msCentipede not found at $APP (call_binding.py) — set --app" >&2; exit 3; }

# Prefer FIMO path written by run_mscentipede_filter_fimo.sh (peaks-restricted).
POINT="$OUTDIR/motif/mscentipede_fimo/fimo.for_call.path"
if [ -f "$POINT" ]; then
  FIMO="$(tr -d '\n' < "$POINT")"
  echo "[mscentipede] using filtered FIMO from $POINT"
elif [ -z "$FIMO" ]; then
  echo "missing FIMO: run filter step or pass --fimo" >&2
  exit 2
fi
if [ -d "$FIMO" ]; then
  F=$(find -L "$FIMO" \( -name 'fimo.tsv' -o -name 'fimo.tsv.gz' \) 2>/dev/null | sort | head -1 || true)
  [ -n "$F" ] || { echo "no fimo.tsv under $FIMO" >&2; exit 3; }
  FIMO="$F"
fi
[ -f "$FIMO" ] || { echo "FIMO file not found: $FIMO" >&2; exit 3; }

assay_report mscentipede "$ASSAY" "either protocol"
echo "[mscentipede] --protocol $PROTOCOL"

NAME="$(basename "${BAM%.bam}")"
MDIR="$OUTDIR/motif"; WORK="$MDIR/mscentipede_work_${NAME}"; mkdir -p "$WORK"
command -v samtools >/dev/null 2>&1 && [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true

# --- FIMO -> msCentipede motifs.gz (verbatim pipeline converter; no peaks logic) ---
MOTIF_GZ="$WORK/${NAME}_mscentipede_motifs.txt.gz"
CONV=(python2 "$HERE/fimo_to_mscentipede_motifs_py2.py" -i "$FIMO" -o "$MOTIF_GZ")
[ -n "$MOTIF_ID" ] && CONV+=(--motif-id "$MOTIF_ID")
echo "[mscentipede] convert FIMO -> motifs.gz"
"${CONV[@]}"

MODEL_PKL="$MDIR/${NAME}_msCentipede_model_parameters.pkl"
LOG="$MDIR/${NAME}_msCentipede_learn_log.txt"
POST="$MDIR/${NAME}_msCentipede_binding_posterior.txt.gz"
export OMP_NUM_THREADS="$THREADS" MKL_NUM_THREADS="$THREADS" OPENBLAS_NUM_THREADS="$THREADS" NUMEXPR_NUM_THREADS="$THREADS"
cd "$APP"
echo "[mscentipede] learn (model=msCentipede, plain)"
python2 call_binding.py --task learn --protocol "$PROTOCOL" --model msCentipede \
  --window "$WINDOW" --batch "$BATCH" --restarts "$RESTARTS" --mintol "$MINTOL" $MAXITER_ARG \
  --model_file "$MODEL_PKL" --log_file "$LOG" "$MOTIF_GZ" "$BAM"
echo "[mscentipede] infer"
python2 call_binding.py --task infer --protocol "$PROTOCOL" --model msCentipede \
  --window "$WINDOW" --batch "$BATCH" \
  --model_file "$MODEL_PKL" --posterior_file "$POST" --log_file "$LOG" "$MOTIF_GZ" "$BAM"

python2 "$HERE/mscentipede_posterior_to_bed.py" "$OUTDIR" "$OUTDIR/footprints.bed" "$POSTPR_MIN"
echo "[mscentipede] done -> $OUTDIR/footprints.bed (postpr_min=$POSTPR_MIN)"
