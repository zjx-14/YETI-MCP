#!/usr/bin/env bash
# deaminase BAM -> pseudo-cutsite BAM, so cut-site callers can consume it.
#
# Ports pipelines/deaminase_pseudocutsite + utils/deaminase_pseudocutsite.py. Two
# phases, matching upstream:
#
#   1. scan edit sites (pysam)                 -> pseudo_cutsite.bed / .cuts
#   2. bedtools bedtobam | samtools sort/index -> pseudo_cutsite.bam
#
# Upstream splits these across two images because its scan runs in
# access_atac_docker.sif; here both run in biotools, which has pysam, bedtools and
# samtools together, so the split buys nothing.
#
# The output is registered as assay = "pseudo-cutsite". That label matters:
# drivers/_lib/assay.sh leaves it unshifted, because the record coordinate IS the
# edited base. Applying the +4/-5 Tn5 correction to it would move every site off
# the signal it represents.
#
# Registry command:
#   bash {drivers}/deaminase/run_pseudocutsite.sh --bam {bam} --peaks {peaks} \
#        --chrom-sizes {chrom_sizes} --outdir {outdir} --min-coverage {min_coverage}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; CHROM_SIZES=""; OUTDIR=""; MIN_COVERAGE=10; MAX_REGIONS=""; THREADS=4
NO_EXPAND=0; PAIRED_END=1
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;;
    --chrom-sizes) CHROM_SIZES="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --min-coverage) MIN_COVERAGE="$2"; shift 2;;
    --max-regions) MAX_REGIONS="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --no-expand) NO_EXPAND=1; shift 1;;
    --paired-end) PAIRED_END="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --bam --peaks --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
resolve_inputs
# Unset optionals arrive as literal {placeholder}; the scanner rejects those, and
# an unexpanded --max-regions would otherwise reach argparse as a bad int.
for v in MIN_COVERAGE MAX_REGIONS CHROM_SIZES; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
[ -n "$MIN_COVERAGE" ] || MIN_COVERAGE=10
case "$PAIRED_END" in 1|true|TRUE|yes|YES|paired|PAIRED) PAIRED_END=1;; *) PAIRED_END=0;; esac

[ -f "${BAM}.bai" ] || samtools index -@ "$THREADS" "$BAM"

# --- 1. edit-site scan ------------------------------------------------------
SCAN=(python3 "$HERE/pseudocutsite_scan.py" --bam "$BAM" --peaks "$PEAKS"
      --outdir "$OUTDIR" --min-coverage "$MIN_COVERAGE")
[ -n "$MAX_REGIONS" ] && SCAN+=(--max-regions "$MAX_REGIONS")
[ "$NO_EXPAND" -eq 1 ] && SCAN+=(--no-expand)
"${SCAN[@]}"

BED="$OUTDIR/pseudo_cutsite.bed"
[ -s "$BED" ] || {
  echo "[pseudocutsite] no edit sites found — refusing to build an empty BAM." >&2
  echo "[pseudocutsite] A cut-site caller given it would report zero footprints," >&2
  echo "[pseudocutsite] which is indistinguishable from a real negative result." >&2
  exit 3; }

# --- 2. synthetic BAM -------------------------------------------------------
# bedtools bedtobam needs a genome file; derive one from the source BAM header if
# none was supplied, so this does not depend on a separate chrom.sizes being
# configured just to convert a file we already have the header for.
G="$CHROM_SIZES"
if [ -z "$G" ] || [ ! -s "$G" ]; then
  G="$OUTDIR/chrom.sizes"
  samtools view -H "$BAM" | awk '/^@SQ/{sn="";ln=""; for(i=2;i<=NF;i++){
      if($i ~ /^SN:/) sn=substr($i,4); if($i ~ /^LN:/) ln=substr($i,4)}
      if(sn!="" && ln!="") print sn"\t"ln}' > "$G"
  echo "[pseudocutsite] chrom sizes from the BAM header -> $G"
fi

if [ "$PAIRED_END" -eq 1 ]; then
  OUT_BAM="$OUTDIR/pseudo_cutsite.paired.bam"
  BEDPE="$OUTDIR/pseudo_cutsite.bedpe"
  echo "[pseudocutsite] BED -> BEDPE -> bedpetobam -> $OUT_BAM"
  python3 "$HERE/../_lib/bed_layout.py" --mode cutsite-bed --in "$BED" --out "$BEDPE"
  bedtools bedpetobam -i "$BEDPE" -g "$G" | samtools sort -@ "$THREADS" -o "$OUT_BAM" -
else
  OUT_BAM="$OUTDIR/pseudo_cutsite.bam"
  echo "[pseudocutsite] bedtools bedtobam -> $OUT_BAM"
  bedtools bedtobam -i "$BED" -g "$G" | samtools sort -@ "$THREADS" -o "$OUT_BAM" -
fi
samtools index -@ "$THREADS" "$OUT_BAM"
printf '%s\n' "$PAIRED_END" > "$OUTDIR/paired_end.path"

# Hand the path on the same way run_prepare_inputs.sh does, so a caller step can
# pick it up through resolve_inputs without the registry naming a file that did
# not exist at render time.
printf '%s\n' "$OUT_BAM" > "$OUTDIR/bam.path"
printf 'pseudo-cutsite\n' > "$OUTDIR/assay.path"

N=$(wc -l < "$BED" | tr -d ' ')
echo "[pseudocutsite] done: $N sites -> $OUT_BAM (assay=pseudo-cutsite)"
