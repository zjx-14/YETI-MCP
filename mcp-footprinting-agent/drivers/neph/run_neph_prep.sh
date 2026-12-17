#!/usr/bin/env bash
# Neph PREP — runs in the biotools image.
#
# The fp2012 image ships bedops and fp2012 but NOT bedtools, samtools or python3,
# so it cannot turn a BAM into anything. biotools has all of those AND the bedops
# suite, so everything except the fp2012 call itself happens here:
#   BAM -> 1 bp cuts -> depth pileup -> sort-bed -> per-base vectors from genomic 0.
#
# fp2012 scores a per-base cleavage vector. DNase uses the 5' base (plus = start,
# minus = end - 1). Raw ATAC / deaminase uses +4/-5 on the half-open interval.
# Cell Ranger +4/-5 uses shift 0/0. The vector prints explicit zeros from
# coordinate 0; line i is genomic position i.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; OUTDIR=""; THREADS=8; ASSAY=""; PRE_SHIFTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --outdir required" >&2; exit 2; }
CHRDIR="$OUTDIR/chrom_txt"; mkdir -p "$CHRDIR"
PREFIX="$(basename "${BAM%.bam}")"; printf '%s\n' "$PREFIX" > "$OUTDIR/prefix.txt"
BED="$OUTDIR/${PREFIX}.bed"

echo "[neph-prep] bedtools bamtobed"
bedtools bamtobed -i "$BAM" > "$BED.reads"
[ -s "$BED.reads" ] || { echo "[neph-prep] empty BED from bamtobed" >&2; exit 1; }
assay_report neph-prep "$ASSAY" "DNase-seq"
# 1 bp cuts, then a depth pileup. fp2012 reads a per-base vector, not read spans.
MCP_PY="$(_mcp_py)"
"$MCP_PY" "$HERE/cleavage_vector.py" cuts --assay "$ASSAY" --in "$BED.reads" --out "$BED.cuts"
"$MCP_PY" "$HERE/cleavage_vector.py" pileup --in "$BED.cuts" --out "$BED"
rm -f "$BED.reads" "$BED.cuts"
[ -s "$BED" ] || { echo "[neph-prep] no cut sites after assay conversion" >&2; exit 1; }
# sort-bed --max-mem spills the BED into $SORT_SPILL. account_spill.py adds
# that directory's peak size to the sort RSS and writes spill_account_kb.
SORT_SPILL="$OUTDIR/sort_spill"
rm -rf "$SORT_SPILL"
mkdir -p "$SORT_SPILL"
"$MCP_PY" "$HERE/../_lib/account_spill.py" \
  --tmpdir "$SORT_SPILL" \
  --record "$OUTDIR/spill_account_kb" \
  -- sort-bed --max-mem 8G --tmpdir "$SORT_SPILL" - < "$BED" > "$BED.sorted"
mv -f "$BED.sorted" "$BED"
rm -rf "$SORT_SPILL"

cut -f1 "$BED" | sort -u > "$OUTDIR/chrom.list"
echo "[neph-prep] $(wc -l < "$OUTDIR/chrom.list" | tr -d ' ') chromosomes"

export BED CHRDIR PREFIX HERE MCP_PY
cleavage() {
  local chrom="$1"
  local cbed="$CHRDIR/${PREFIX}.${chrom}.bed"
  local out="$CHRDIR/${PREFIX}.${chrom}.txt"
  bedextract "$chrom" "$BED" > "$cbed"
  # Line i is genomic position i, with explicit zeros from coordinate 0.
  "$MCP_PY" "$HERE/cleavage_vector.py" vector --in "$cbed" --out "$out"
}
export -f cleavage
echo "[neph-prep] cleavage counts"
xargs -a "$OUTDIR/chrom.list" -P "$THREADS" -I{} bash -c 'cleavage "$@"' _ {}
echo "[neph-prep] done -> $CHRDIR"
