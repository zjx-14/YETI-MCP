#!/usr/bin/env bash
# ldsc stage — partitioned heritability of a footprint annotation.
#
# Runs inside biotools, which ships LDSC at /opt/ldsc (py3 port) plus R/GenomicRanges
# for make_anno.R. Needs the LDSC reference bundle ({ldsc_ref_root}): per-chromosome
# 1000G plink files, baselineLD annotations, weights, frq, and w_hm3.snplist.
#
# Registry command:
#   bash {drivers}/ldsc/run_ldsc.sh --footprint-bed {footprint_bed} --sumstats {sumstats} \
#        --ldsc-ref-root {ldsc_ref_root} --outdir {outdir} --threads {threads}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

FOOTPRINT_BED=""; SUMSTATS=""; OUTDIR=""; REF_ROOT=""; THREADS=4; CHROMS=""; TRAIT_ID=""
STAGE="all"; ANNOT_DIR=""
MUNGE_ONLY=0
MUNGED_ROOT="${FOOTPRINT_MCP_LDSC_MUNGED_ROOT:-}"
PASSTHRU=()
while [ $# -gt 0 ]; do
  case "$1" in
    --footprint-bed) FOOTPRINT_BED="$2"; shift 2;;
    --sumstats) SUMSTATS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --ldsc-ref-root) REF_ROOT="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --chroms) CHROMS="$2"; shift 2;;
    --trait-id) TRAIT_ID="$2"; shift 2;;
    --stage) STAGE="$2"; shift 2;;
    --annot-dir) ANNOT_DIR="$2"; shift 2;;
    --munged-root) MUNGED_ROOT="$2"; shift 2;;
    --munge-only) MUNGE_ONLY=1; PASSTHRU+=("$1"); shift;;
    # everything else (column names, --n, --extend-bp, --plink-prefix, ...) is
    # forwarded to the CLI unchanged — EXCEPT a flag whose value is still an
    # unexpanded {placeholder}. The registry renders optional values literally
    # when unset, and forwarding `--n {gwas_n}` verbatim makes argparse die with
    # "invalid int value: '{gwas_n}'" before any LDSC work starts.
    *)
      case "${2-}" in
        "{"*) shift 2; continue;;
      esac
      PASSTHRU+=("$1"); shift 1;;
  esac
done

if [ "$STAGE" = "annot-l2" ]; then
  for pair in "--footprint-bed:$FOOTPRINT_BED" "--outdir:$OUTDIR"; do
    [ -n "${pair#*:}" ] || { echo "[ldsc] ${pair%%:*} is required" >&2; exit 2; }
  done
elif [ "$MUNGE_ONLY" != 1 ]; then
  for pair in "--footprint-bed:$FOOTPRINT_BED" "--sumstats:$SUMSTATS" "--outdir:$OUTDIR"; do
    [ -n "${pair#*:}" ] || { echo "[ldsc] ${pair%%:*} is required" >&2; exit 2; }
  done
else
  for pair in "--sumstats:$SUMSTATS" "--outdir:$OUTDIR"; do
    [ -n "${pair#*:}" ] || { echo "[ldsc] ${pair%%:*} is required" >&2; exit 2; }
  done
fi
case "$REF_ROOT" in
  ""|"{"*) echo "[ldsc] --ldsc-ref-root is required — set references.ldsc_ref_root in" >&2
           echo "[ldsc] config.yaml (the LDSCore bundle: plink_files_GRCh38," >&2
           echo "[ldsc] baselineLD_v2.2_GRCh38, weights_GRCh38, frq_GRCh38, w_hm3.snplist)." >&2
           exit 2;;
esac

if [ -z "$TRAIT_ID" ] && [ -n "$SUMSTATS" ]; then
  TRAIT_ID="$(basename "${SUMSTATS%%.*}")"
fi

# --threads is how many chromosomes run at once. Each ldsc.py imports NumPy
# and SciPy, and each library ships its own OpenBLAS. Leave the thread
# counts unset and every chromosome opens another pool on the same cores.
export OMP_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export GOTO_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1

mkdir -p "$OUTDIR"
PY_ARGS=(--outdir "$OUTDIR" --ldsc-ref-root "$REF_ROOT"
         --threads "$THREADS" --chroms "$CHROMS" --stage "$STAGE")
if [ -n "$TRAIT_ID" ]; then
  PY_ARGS+=(--trait-id "$TRAIT_ID")
fi
if [ -n "$SUMSTATS" ]; then
  PY_ARGS+=(--sumstats "$SUMSTATS")
fi
if [ "$MUNGE_ONLY" = 1 ]; then
  PY_ARGS+=(--munge-only)
elif [ -n "$FOOTPRINT_BED" ]; then
  PY_ARGS+=(--footprint-bed "$FOOTPRINT_BED")
fi
if [ -n "$ANNOT_DIR" ]; then
  PY_ARGS+=(--annot-dir "$ANNOT_DIR")
fi
if [ -n "$MUNGED_ROOT" ]; then
  PY_ARGS+=(--munged-root "$MUNGED_ROOT")
fi
exec python3 "$DRIVERS_DIR/ldsc/ldsc_cli.py" \
  "${PY_ARGS[@]}" \
  ${PASSTHRU[@]+"${PASSTHRU[@]}"}
