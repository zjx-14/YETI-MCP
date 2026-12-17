#!/usr/bin/env bash
# gchromvar stage — trait enrichment across cell types via g-chromVAR.
#
# Runs inside biotools (chromVAR + gchromVAR + Rsamtools + SummarizedExperiment).
# Two vendored R scripts, verbatim from the validated pipeline:
#   build_ct_counts_se.R  peaks x cell-type counts SummarizedExperiment
#   run_gchromvar_trait.R computeWeightedDeviations for one trait's PIP BED
#
# g-chromVAR compares CELL TYPES, so it needs >= 2 footprint BEDs: pass a directory
# with one .bed per cell type (the file's basename becomes the cell-type name).
# It also REQUIRES a fine-mapping PIP BED — run the `finemapping` stage first.
#
# Registry command:
#   bash {drivers}/gchromvar/run_gchromvar.sh --footprint-dir {footprint_dir} \
#        --peaks {peaks} --genome-fasta {genome_fasta} --pip-bed {pip_bed} \
#        --outdir {outdir} --trait-id {trait_id}
set -euo pipefail

VENDOR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/vendor"

FOOTPRINT_DIR=""; PEAKS=""; GENOME_FASTA=""; PIP_BED=""; OUTDIR=""
TRAIT_ID="trait"; PIP_COLIDX=5; MIN_DEPTH=""; COUNTS_RDS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --footprint-dir) FOOTPRINT_DIR="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --genome-fasta) GENOME_FASTA="$2"; shift 2;;
    --pip-bed) PIP_BED="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --trait-id) TRAIT_ID="$2"; shift 2;;
    --pip-colidx) PIP_COLIDX="$2"; shift 2;;
    --min-depth) MIN_DEPTH="$2"; shift 2;;
    --counts-rds) COUNTS_RDS="$2"; shift 2;;   # reuse a prebuilt SE
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# Unset optional renders as the literal "{counts_rds}" placeholder.
case "$COUNTS_RDS" in ""|"{"*) COUNTS_RDS="";; esac

req() { case "$2" in ""|"{"*) echo "[gchromvar] $1 is required" >&2; exit 2;; esac; }
req --outdir "$OUTDIR"
req --pip-bed "$PIP_BED"
[ -f "$PIP_BED" ] || {
  echo "[gchromvar] PIP BED not found: $PIP_BED" >&2
  echo "[gchromvar] g-chromVAR REQUIRES fine-mapping PIPs — run the 'finemapping'" >&2
  echo "[gchromvar] stage first and pass its pip.bed here." >&2
  exit 2; }

mkdir -p "$OUTDIR"

# --- 1. peaks x cell-type counts SummarizedExperiment ---------------------------
if [ -z "$COUNTS_RDS" ]; then
  req --footprint-dir "$FOOTPRINT_DIR"
  req --peaks "$PEAKS"
  req --genome-fasta "$GENOME_FASTA"
  [ -f "${GENOME_FASTA}.fai" ] || {
    echo "[gchromvar] FASTA index missing: ${GENOME_FASTA}.fai (run samtools faidx)" >&2
    exit 2; }
  N_BED=$(find "$FOOTPRINT_DIR" -maxdepth 1 -name '*.bed' | wc -l | tr -d ' ')
  [ "$N_BED" -ge 2 ] || {
    echo "[gchromvar] found $N_BED .bed files in $FOOTPRINT_DIR — g-chromVAR compares" >&2
    echo "[gchromvar] cell types and needs at least 2 (one BED per cell type)." >&2
    exit 2; }
  COUNTS_RDS="$OUTDIR/ct_counts_se.rds"
  ARGS=(footprint "$COUNTS_RDS" --peaks "$PEAKS" --genome-fasta "$GENOME_FASTA"
        --footprint-dir "$FOOTPRINT_DIR")
  [ -n "$MIN_DEPTH" ] && ARGS+=(--min-depth "$MIN_DEPTH")
  echo "[gchromvar] building counts SE from $N_BED cell-type BEDs"
  Rscript "$VENDOR/build_ct_counts_se.R" "${ARGS[@]}"
fi
[ -f "$COUNTS_RDS" ] || { echo "[gchromvar] counts RDS missing: $COUNTS_RDS" >&2; exit 1; }

# --- 2. weighted deviations for the trait ---------------------------------------
OUT_PREFIX="$OUTDIR/${TRAIT_ID}"
echo "[gchromvar] computeWeightedDeviations: $TRAIT_ID"
Rscript "$VENDOR/run_gchromvar_trait.R" "$COUNTS_RDS" "$PIP_BED" "$OUT_PREFIX" "$PIP_COLIDX"

# canonical name, matching the registry's declared output
cp -f "${OUT_PREFIX}_z.tsv" "$OUTDIR/gchromvar.tsv"
N_CT=$(($(wc -l < "$OUTDIR/gchromvar.tsv") - 1))

# An all-NA table is not a result, and it is indistinguishable from one at a
# glance: same shape, same cell types, every z blank. g-chromVAR weights peaks by
# posterior inclusion probability, so if almost no variant carries a non-zero PIP
# there is nothing to weight and every deviation comes back NA.
#
# Seen while testing: a PIP BED with 2 non-zero rows out of 4,690 produced NA for
# all three cell types, and the run reported "done: 3 cell types". The arithmetic
# was right; the input could not support an answer. Say so rather than let the
# file be read as one.
N_NA=$(awk -F'\t' 'NR>1 && ($2=="NA" || $2=="" || $2=="NaN")' "$OUTDIR/gchromvar.tsv" | wc -l | tr -d ' ')
if [ "$N_CT" -gt 0 ] && [ "$N_NA" -eq "$N_CT" ]; then
  NZ=$(awk -F'\t' -v c="$PIP_COLIDX" 'NR>0 && ($c+0)>0' "$PIP_BED" 2>/dev/null | wc -l | tr -d ' ')
  TOT=$(wc -l < "$PIP_BED" | tr -d ' ')
  echo "[gchromvar] WARNING: every cell type scored NA — this is not a result." >&2
  echo "[gchromvar] The PIP BED has $NZ non-zero PIP(s) of $TOT rows. g-chromVAR" >&2
  echo "[gchromvar] weights by PIP, so with no weight there is no deviation to" >&2
  echo "[gchromvar] compute. Check that finemapping produced real posteriors and" >&2
  echo "[gchromvar] that its chromosomes overlap the footprints." >&2
fi
echo "[gchromvar] done: $N_CT cell types -> $OUTDIR/gchromvar.tsv"
