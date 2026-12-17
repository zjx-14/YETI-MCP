#!/usr/bin/env bash
# finemapping stage — SuSiE PIPs from GWAS summary statistics.
#
# Runs inside biotools (plink + R/susieR). Produces pip.bed, the input g-chromVAR
# requires. Needs a per-chromosome plink LD reference ({ld_reference_template},
# e.g. 1000G EUR hg38) and the GWAS sample size (susie_rss `n`).
#
# Registry command:
#   bash {drivers}/finemapping/run_finemapping.sh --sumstats {sumstats} \
#        --ld-reference-template {ld_reference_template} --n {gwas_n} \
#        --outdir {outdir} --threads {threads}
set -euo pipefail

DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

SUMSTATS=""; OUTDIR=""; LD_TEMPLATE=""; N=""; THREADS=4
PASSTHRU=()
while [ $# -gt 0 ]; do
  case "$1" in
    --sumstats) SUMSTATS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --ld-reference-template) LD_TEMPLATE="$2"; shift 2;;
    --n) N="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    # --loci / --loci-bed / --gwas-p-threshold / --locus-flank-bp / --L / --min-pip / column names
    *) PASSTHRU+=("$1"); shift 1;;
  esac
done

[ -n "$SUMSTATS" ] && [ -n "$OUTDIR" ] || { echo "[finemap] --sumstats and --outdir are required" >&2; exit 2; }
case "$LD_TEMPLATE" in
  ""|"{"*) echo "[finemap] --ld-reference-template is required — set" >&2
           echo "[finemap] references.ld_reference_template in config.yaml, e.g." >&2
           echo "[finemap]   /path/plink_files_GRCh38/1000G.EUR.hg38.{chr}" >&2
           exit 2;;
esac
case "$N" in
  ""|"{"*) echo "[finemap] --n (GWAS sample size) is required by susie_rss" >&2; exit 2;;
esac

command -v plink >/dev/null || { echo "[finemap] plink not found in this image" >&2; exit 1; }

# susie_rss is single-threaded. --threads is how many loci run at once;
# pin BLAS/OpenMP so those loci stay inside the Slurm allocation.
export OMP_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export PYTHONUNBUFFERED=1

mkdir -p "$OUTDIR"
exec python3 "$DRIVERS_DIR/finemapping/finemapping_cli.py" \
  --sumstats "$SUMSTATS" --outdir "$OUTDIR" \
  --ld-reference-template "$LD_TEMPLATE" --n "$N" --threads "$THREADS" \
  ${PASSTHRU[@]+"${PASSTHRU[@]}"}
