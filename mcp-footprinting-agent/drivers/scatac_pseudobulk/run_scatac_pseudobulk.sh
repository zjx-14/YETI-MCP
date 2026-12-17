#!/usr/bin/env bash
# scATAC fragments.tsv.gz → pseudo-bulk BAM (+ optional MACS2 peaks).
#
# Dedicated MCP port of runners/run_scatac_pseudobulk aggregation + bedtobam.
# Modes: merge-all | library | by-celltype (see aggregate_fragments.py).
#
# Registry:
#   bash {drivers}/scatac_pseudobulk/run_scatac_pseudobulk.sh \
#        --fragments {fragments} --outdir {outdir} --mode {mode} \
#        --barcodes {barcodes} --barcode-map {barcode_map} \
#        --chrom-sizes {chrom_sizes} --min-cells {min_cells} \
#        --max-fragment-lines {max_fragment_lines} --call-peaks {call_peaks} \
#        --cell-types {cell_types} --genome-size {genome_size} \
#        --sample {sample} --assay {assay} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

FRAGMENTS=""; OUTDIR=""; MODE=""; BARCODES=""; BARCODE_MAP=""
CHROM_SIZES=""; MIN_CELLS=50; MAX_LINES=""; CALL_PEAKS=0
SAMPLE="scatac"; ASSAY=""; GENOME_SIZE=""; THREADS=8; PAIRED_END=1; CELL_TYPES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --fragments) FRAGMENTS="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;; --barcodes) BARCODES="$2"; shift 2;;
    --barcode-map) BARCODE_MAP="$2"; shift 2;; --chrom-sizes) CHROM_SIZES="$2"; shift 2;;
    --min-cells) MIN_CELLS="$2"; shift 2;; --max-fragment-lines) MAX_LINES="$2"; shift 2;;
    --call-peaks) CALL_PEAKS="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --genome-size) GENOME_SIZE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --paired-end) PAIRED_END="$2"; shift 2;;
    --cell-types) CELL_TYPES="${2:-}"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$FRAGMENTS" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --fragments --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
for v in BARCODES BARCODE_MAP CHROM_SIZES MAX_LINES CALL_PEAKS MODE MIN_CELLS CELL_TYPES GENOME_SIZE ASSAY; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
if [ -z "$MODE" ]; then
  echo "[scatac_pseudobulk] --mode is required (library, by-celltype, or merge-all). merge-all is not assumed." >&2
  exit 2
fi
[ -n "$MIN_CELLS" ] || MIN_CELLS=50
# This script is the scATAC fragments entry. An omitted assay is the stage
# contract, not a guess about a bulk ATAC library. An explicit other assay,
# or an unknown token, is not rewritten to scATAC.
ASSAY_SOURCE="explicit"
if [ -z "$ASSAY" ] || [ "$ASSAY" = "{assay}" ]; then
  ASSAY="scATAC"
  ASSAY_SOURCE="scatac_pseudobulk_stage"
fi
source "$HERE/../_lib/assay.sh"
NORM=$(assay_norm "$ASSAY") || {
  echo "[scatac_pseudobulk] ERROR: assay ${ASSAY:-<empty>} is unresolved. scATAC was not assumed." >&2
  exit 2
}
if [ "$NORM" != SCATAC ]; then
  echo "[scatac_pseudobulk] ERROR: this entry aggregates scATAC fragments. assay $ASSAY is $NORM, not SCATAC." >&2
  exit 2
fi
ASSAY="scATAC"
echo "[scatac_pseudobulk] assay=scATAC source=$ASSAY_SOURCE"
printf '%s\n' "assay=scATAC" "assay_source=$ASSAY_SOURCE" > "$OUTDIR/assay_contract.txt"
case "$CALL_PEAKS" in 1|true|TRUE|yes|YES) CALL_PEAKS=1;; *) CALL_PEAKS=0;; esac
case "$PAIRED_END" in 1|true|TRUE|yes|YES|paired|PAIRED) PAIRED_END=1;; *) PAIRED_END=0;; esac
if [ "$CALL_PEAKS" -eq 1 ] && [ -z "$GENOME_SIZE" ]; then
  echo "[scatac_pseudobulk] ERROR: --genome-size is required when --call-peaks is 1. hs was not assumed." >&2
  exit 2
fi

command -v bedtools >/dev/null 2>&1 || {
  echo "[scatac_pseudobulk] bedtools required" >&2; exit 3; }
command -v samtools >/dev/null 2>&1 || {
  echo "[scatac_pseudobulk] samtools required" >&2; exit 3; }

AGG=(python3 "$HERE/aggregate_fragments.py" --mode "$MODE"
     --fragments "$FRAGMENTS" --outdir "$OUTDIR" --min-cells "$MIN_CELLS")
[ -n "$BARCODES" ] && AGG+=(--barcodes "$BARCODES")
[ -n "$BARCODE_MAP" ] && AGG+=(--barcode-map "$BARCODE_MAP")
[ -n "$CELL_TYPES" ] && AGG+=(--cell-types "$CELL_TYPES")
[ -n "$MAX_LINES" ] && AGG+=(--max-fragment-lines "$MAX_LINES")
"${AGG[@]}"

SUMMARY="$OUTDIR/aggregate_summary.json"
[ -s "$SUMMARY" ] || { echo "[scatac_pseudobulk] aggregate failed" >&2; exit 3; }

# Chrom sizes: prefer configured file; else refuse (bedtobam needs it).
G="$CHROM_SIZES"
if [ -z "$G" ] || [ ! -s "$G" ]; then
  echo "[scatac_pseudobulk] --chrom-sizes required (and must exist)" >&2
  exit 2
fi

bed_to_bam() {
  local bed="$1" bam="$2"
  [ -s "$bed" ] || { echo "[scatac_pseudobulk] empty BED: $bed" >&2; return 1; }
  echo "[scatac_pseudobulk] bedtobam $bed -> $bam"
  bedtools bedtobam -i "$bed" -g "$G" | samtools sort -@ "$THREADS" -o "$bam" -
  samtools index -@ "$THREADS" "$bam"
}

frag_to_paired_bam() {
  local raw="$1" bam="$2"
  [ -s "$raw" ] || { echo "[scatac_pseudobulk] empty fragment TSV: $raw" >&2; return 1; }
  local bedpe
  bedpe="$(dirname "$bam")/pseudo_bulk.bedpe"
  echo "[scatac_pseudobulk] fragments -> BEDPE -> $bam"
  python3 "$HERE/../_lib/bed_layout.py" --mode fragments --in "$raw" --out "$bedpe"
  bedtools bedpetobam -i "$bedpe" -g "$G" | samtools sort -@ "$THREADS" -o "$bam" -
  samtools index -@ "$THREADS" "$bam"
}

# Collect BED + raw fragment paths from the JSON summary (bash 3.2-safe; no mapfile).
BED_LIST="$OUTDIR/_bed_list.tsv"
python3 - <<PY
import json
from pathlib import Path
payload = json.loads(Path("$SUMMARY").read_text())
beds = payload.get("beds", {})
raws = payload.get("raw_fragments", {})
lines = []
for slug, bed in sorted(beds.items()):
    raw = raws.get(slug, "")
    lines.append(f"{slug}\t{bed}\t{raw}")
Path("$BED_LIST").write_text("\n".join(lines) + ("\n" if lines else ""))
PY

PRIMARY_BAM=""
while IFS="$(printf '\t')" read -r SLUG BED RAW; do
  [ -n "$SLUG" ] || continue
  if [ "$SLUG" = "library" ]; then
    if [ "$PAIRED_END" -eq 1 ]; then
      BAM="$OUTDIR/pseudo_bulk.paired.bam"
    else
      BAM="$OUTDIR/pseudo_bulk.bam"
    fi
  else
    if [ "$PAIRED_END" -eq 1 ]; then
      BAM="$OUTDIR/$SLUG/pseudo_bulk.paired.bam"
    else
      BAM="$OUTDIR/$SLUG/pseudo_bulk.bam"
    fi
    mkdir -p "$(dirname "$BAM")"
  fi
  if [ "$PAIRED_END" -eq 1 ]; then
    frag_to_paired_bam "$RAW" "$BAM"
  else
    bed_to_bam "$BED" "$BAM"
  fi
  [ -z "$PRIMARY_BAM" ] && PRIMARY_BAM="$BAM"

  if [ "$CALL_PEAKS" -eq 1 ]; then
    PK_OUT="$(dirname "$BAM")"
    bash "$HERE/../peaks/run_peak_calling.sh" \
      --bam "$BAM" --outdir "$PK_OUT" --sample "${SAMPLE}_${SLUG}" \
      --assay "$ASSAY" --genome-size "$GENOME_SIZE" --threads "$THREADS"
  fi
done < "$BED_LIST"

python3 - <<PY
import json
from pathlib import Path
p = Path("$OUTDIR/summary.json")
payload = json.loads(Path("$SUMMARY").read_text())
payload["primary_bam"] = "$PRIMARY_BAM"
payload["chrom_sizes"] = "$G"
payload["call_peaks"] = bool($CALL_PEAKS)
payload["paired_end"] = bool($PAIRED_END)
p.write_text(json.dumps(payload, indent=2) + "\n")
PY
echo "[scatac_pseudobulk] primary BAM: $PRIMARY_BAM"
