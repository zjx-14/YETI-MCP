#!/usr/bin/env bash
# motif_import stage — native TF labels from motif-informed caller BED (no FIMO∩).
#
# Registry command:
#   bash {drivers}/motif/run_motif_import.sh --footprint-bed {footprint_bed} \
#        --fimo-root {fimo_root} --tf-list {tf_list} --outdir {outdir} \
#        --label-mode {label_mode} --caller {caller}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$DRIVERS_DIR/motif:$DRIVERS_DIR/_lib:$DRIVERS_DIR/_vendor_pipeline${PYTHONPATH:+:$PYTHONPATH}"

FOOTPRINT_BED=""; FIMO_ROOT=""; TF_LIST=""; OUTDIR=""; LABEL_MODE="motif"; CALLER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --footprint-bed) FOOTPRINT_BED="$2"; shift 2;;
    --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --label-mode) LABEL_MODE="$2"; shift 2;;
    --caller) CALLER="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

for pair in "--footprint-bed:$FOOTPRINT_BED" "--tf-list:$TF_LIST" "--outdir:$OUTDIR"; do
  [ -n "${pair#*:}" ] || { echo "[motif-import] ${pair%%:*} is required" >&2; exit 2; }
done

mkdir -p "$OUTDIR"
ARGS=(--footprint-bed "$FOOTPRINT_BED" --tf-list "$TF_LIST" --outdir "$OUTDIR"
      --label-mode "$LABEL_MODE")
case "$FIMO_ROOT" in ""|"{"*) ;; *) ARGS+=(--fimo-root "$FIMO_ROOT");; esac
case "$CALLER" in ""|"{"*) ;; *) ARGS+=(--caller "$CALLER");; esac

exec python3 "$DRIVERS_DIR/motif/motif_native_import_cli.py" "${ARGS[@]}"
