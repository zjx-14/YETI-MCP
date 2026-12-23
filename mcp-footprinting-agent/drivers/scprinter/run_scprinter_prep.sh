#!/usr/bin/env bash
# scPrinter PREP — runs in the biotools image (needs samtools + bedtools).
#
# Ports steps 3 and 4 of the validated pipeline's encode_driver.py:
#   3  peaks -> regions.bed   (optional summit +/- flank, optional blacklist subtract)
#   4  BAM   -> fragments.tsv.gz
#
# Step 4 is where the assay decides the cut-site convention, exactly as upstream:
#
#   paired Tn5 (ATAC/scATAC/  bamtobed -bedpe, then the +4/-5 fragment shift
#   deaminase)                + strand: [start+4, end-5)
#                             - strand: [start-5, end+4)
#   already +4/-5 or +4/-4    emit the fragment span untouched; encode declares
#                             which convention arrived
#   single-end cuts           bamtobed BED6, left UNSHIFTED — one strand-specific
#   (DNase, pseudo-cutsite)   cut per alignment, so the 5' aligned base already is
#                             the cut and moving it would be wrong.
#
# The encode step then DECLARES that convention to scPrinter (see
# run_scprinter_encode.sh); scPrinter's plus_shift/minus_shift describe what is
# already present in the input, not what it should apply.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; OUTDIR=""; SAMPLE="sample"; ASSAY=""; PRE_SHIFTED=""
THREADS=8; SUMMIT_FLANK=""; BLACKLIST=""
MAX_REGIONS=0; REGION_CHROMS=""; TOP_N=0; MIN_WIDTH=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --summit-flank) SUMMIT_FLANK="$2"; shift 2;; --blacklist) BLACKLIST="$2"; shift 2;;
    --max-regions) MAX_REGIONS="$2"; shift 2;; --region-chroms) REGION_CHROMS="$2"; shift 2;;
    --top-n-peaks) TOP_N="$2"; shift 2;; --min-peak-width) MIN_WIDTH="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
for r in BAM PEAKS OUTDIR; do
  [ -n "${!r}" ] || { echo "missing --$(echo "$r" | tr '[:upper:]' '[:lower:]')" >&2; exit 2; }
done
# Unsubstituted {placeholders} mean "not supplied".
case "$SUMMIT_FLANK" in "{"*) SUMMIT_FLANK="";; esac
case "$BLACKLIST" in "{"*) BLACKLIST="";; esac
case "$REGION_CHROMS" in "{"*) REGION_CHROMS="";; esac
for v in MAX_REGIONS TOP_N MIN_WIDTH; do
  case "${!v}" in ""|"{"*) printf -v "$v" '%s' "0";; esac
done

WORK="$OUTDIR/seq2print"; STAGE="$OUTDIR/staging"
mkdir -p "$WORK" "$STAGE"
REGIONS="$WORK/regions.bed"
FRAGS="$STAGE/${SAMPLE}_frags.tsv.gz"

# --- step 3: peaks -> regions.bed -------------------------------------------
# With --summit-flank, use the narrowPeak summit offset (col 10) +/- flank, as
# upstream does; otherwise take the peak interval as-is.
#
# TOY MODE. --max-regions caps the region set, which is what makes a smoke test
# possible at all: the scPrinter tutorial runs on ~10 regions of chr20 and
# finishes in minutes, where a genome-wide peak set trains for hours. Combine
# with --region-chroms chr20 to match the tutorial, and --top-n-peaks to keep the
# strongest peaks rather than an arbitrary slice.
PK="$PEAKS"; [ "${PK##*.}" = "gz" ] && { gunzip -c "$PK" > "$WORK/peaks_in.bed"; PK="$WORK/peaks_in.bed"; }

if [ "$MAX_REGIONS" != 0 ] || [ -n "$REGION_CHROMS" ] || [ "$TOP_N" != 0 ] || [ "$MIN_WIDTH" != 0 ]; then
  echo "[scprinter-prep] pre-filtering peaks (chroms=${REGION_CHROMS:-default} top_n=$TOP_N min_width=$MIN_WIDTH max_regions=$MAX_REGIONS)"
  python3 "$HERE/../peaks/filter_peaks.py" --in-peaks "$PK" --out-peaks "$WORK/peaks_filtered.bed" \
    --chroms "${REGION_CHROMS:-all}" --min-width "$MIN_WIDTH" \
    --top-n "$TOP_N" --max-regions "$MAX_REGIONS"
  PK="$WORK/peaks_filtered.bed"
  [ "$MAX_REGIONS" != 0 ] && echo "[scprinter-prep] TOY MODE: capped at $MAX_REGIONS regions — smoke test only, not a real run" >&2
fi
if [ -n "$SUMMIT_FLANK" ]; then
  echo "[scprinter-prep] regions from narrowPeak summits +/- ${SUMMIT_FLANK}bp"
  awk -v OFS='\t' -v F="$SUMMIT_FLANK" '
    !/^#/ && NF>=10 { s=$2+$10; st=s-F; if (st<0) st=0; print $1, st, s+F+1 }' "$PK" > "$WORK/regions.tmp"
else
  awk -v OFS='\t' '!/^#/ && NF>=3 { print $1, $2, $3 }' "$PK" > "$WORK/regions.tmp"
fi
sort -k1,1 -k2,2n "$WORK/regions.tmp" > "$WORK/regions.sorted"
if [ -n "$BLACKLIST" ] && [ -f "$BLACKLIST" ]; then
  echo "[scprinter-prep] subtracting blacklist $BLACKLIST"
  bedtools subtract -A -a "$WORK/regions.sorted" -b "$BLACKLIST" > "$REGIONS"
else
  mv -f "$WORK/regions.sorted" "$REGIONS"
fi
rm -f "$WORK/regions.tmp" "$WORK/regions.sorted"
[ -s "$REGIONS" ] || { echo "[scprinter-prep] ERROR: 0 regions from $PEAKS" >&2; exit 1; }
echo "[scprinter-prep] $(wc -l < "$REGIONS" | tr -d ' ') regions -> $REGIONS"

# --- step 4: BAM -> fragments ------------------------------------------------
A="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
assay_report scprinter-prep "$A" "Tn5 fragments"
SORTED="$STAGE/${SAMPLE}.namesorted.bam"
[ -f "$SORTED" ] || samtools sort -n -@ "$THREADS" -o "$SORTED" "$BAM"

case "$A" in
  DNASE|PSEUDOCUTSITE)
    # One strand-specific cut per alignment: emit BED6 and do NOT shift.
    echo "[scprinter-prep] assay=$A: unshifted BED6 single-end cuts"
    bedtools bamtobed -i "$SORTED" | awk -v OFS='\t' -v S="$SAMPLE" '
      NF>=6 && $1 !~ /^#/ {
        if (($6=="+" || $6=="-") && $2>=0 && $3>$2) print $1, $2, $3, S, $6
      }' | sort -k4,4 -k1,1 -k2,2n -k3,3n -k5,5 | uniq -c \
      | awk -v OFS='\t' '{ print $2, $3, $4, $5, $1, $6 }' | gzip -c > "$FRAGS"
    ;;
  PRESHIFT45|PRESHIFT44)
    # Reads already carry a Tn5 shift; emit the fragment span untouched and let
    # the encode step declare which convention arrived.
    echo "[scprinter-prep] assay=$A: fragments emitted unshifted (already corrected upstream)"
    bedtools bamtobed -i "$SORTED" -bedpe | sed 's/_/\t/g' | awk -v OFS='\t' -v S="$SAMPLE" '
      $10=="+" { if ($2>=0 && $6>$2) print $1, $2, $6, S }
      $10=="-" { if ($2>=0 && $6>$2) print $1, $2, $6, S }
    ' | sort -k4,4 -k1,1 -k2,2n -k3,3n | uniq -c \
      | awk -v OFS='\t' '{ print $2, $3, $4, $5, $1 }' | gzip -c > "$FRAGS"
    ;;
  *)
    # Paired Tn5: the +4/-5 fragment shift, verbatim from encode_driver.py step 4.
    echo "[scprinter-prep] assay=$A: paired Tn5 fragments with the +4/-5 shift"
    bedtools bamtobed -i "$SORTED" -bedpe | sed 's/_/\t/g' | awk -v OFS='\t' -v S="$SAMPLE" '
      $10=="+" { s=$2+4; e=$6-5; if (s>=0 && e>s) print $1, s, e, S }
      $10=="-" { s=$2-5; e=$6+4; if (s>=0 && e>s) print $1, s, e, S }
    ' | sort -k4,4 -k1,1 -k2,2n -k3,3n | uniq -c \
      | awk -v OFS='\t' '{ print $2, $3, $4, $5, $1 }' | gzip -c > "$FRAGS"
    ;;
esac

N=$(zcat "$FRAGS" | wc -l | tr -d ' ')
[ "$N" -ge 1 ] || { echo "[scprinter-prep] ERROR: 0 fragment lines -> $FRAGS" >&2; exit 1; }
echo "[scprinter-prep] $N fragments -> $FRAGS"

# Record the convention for the encode step so it never has to re-derive it.
printf '%s\n' "$A" > "$OUTDIR/assay_resolved.txt"
echo "[scprinter-prep] done"
