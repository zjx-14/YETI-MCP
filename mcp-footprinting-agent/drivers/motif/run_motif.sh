#!/usr/bin/env bash
# motif stage — annotate footprints with TF motifs from a FIMO tree.
#
# Runs inside biotools (needs python3 + numpy; the vendored intersect is pure Python,
# so no pybedtools is required). The scoring code is the pipeline's own, vendored
# verbatim under drivers/_vendor_pipeline and put on PYTHONPATH here.
#
# Registry command:
#   bash {drivers}/motif/run_motif.sh --footprint-bed {footprint_bed} --fimo-root {fimo_root} \
#        --motif-db {motif_db} --tf-list {tf_list} --outdir {outdir} --threads {threads} \
#        --caller {caller}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# _lib carries score_hooks.py, which selects the column-5 direction by caller.
export PYTHONPATH="$DRIVERS_DIR/_vendor_pipeline:$DRIVERS_DIR/_lib${PYTHONPATH:+:$PYTHONPATH}"

FOOTPRINT_BED=""; FIMO_ROOT=""; MOTIF_DB=""; TF_LIST=""; OUTDIR=""; THREADS=1; FIMO_TOP=0
CALLER=""; MOTIF_ACCESSIONS=""
EXTRA=()
while [ $# -gt 0 ]; do
  case "$1" in
    --footprint-bed) FOOTPRINT_BED="$2"; shift 2;;
    --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --motif-db) MOTIF_DB="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --fimo-top) FIMO_TOP="$2"; shift 2;;
    --caller) CALLER="$2"; shift 2;;
    --motif-accessions) MOTIF_ACCESSIONS="$2"; shift 2;;
    --write-matched) EXTRA+=(--write-matched); shift 1;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# An unsubstituted {caller} must not reach argparse as a caller named "{caller}".
case "$CALLER" in "{"*) CALLER="";; esac
case "$MOTIF_ACCESSIONS" in "{"*) MOTIF_ACCESSIONS="";; esac

for pair in "--footprint-bed:$FOOTPRINT_BED" "--fimo-root:$FIMO_ROOT" \
            "--motif-db:$MOTIF_DB" "--tf-list:$TF_LIST" "--outdir:$OUTDIR"; do
  [ -n "${pair#*:}" ] || { echo "[motif] ${pair%%:*} is required" >&2; exit 2; }
done

mkdir -p "$OUTDIR"
MA_ARGS=()
[ -n "$MOTIF_ACCESSIONS" ] && [ -f "$MOTIF_ACCESSIONS" ] && MA_ARGS=(--motif-accessions "$MOTIF_ACCESSIONS")
exec python3 "$DRIVERS_DIR/motif/motif_annotate_cli.py" \
  --footprint-bed "$FOOTPRINT_BED" --fimo-root "$FIMO_ROOT" --motif-db "$MOTIF_DB" \
  --tf-list "$TF_LIST" --outdir "$OUTDIR" --threads "$THREADS" --fimo-top "$FIMO_TOP" \
  --caller "$CALLER" \
  "${MA_ARGS[@]}" \
  ${EXTRA[@]+"${EXTRA[@]}"}
