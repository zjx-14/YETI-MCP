#!/usr/bin/env bash
# deaminase FASTQ pair → filtered, deduplicated BAM (fastp + bwa mem + samtools).
#
# Dedicated MCP port of pipelines/deaminase_prep/pipeline.py. Publishes
# filtered.bam (+ .bai) under --outdir; optional --publish-bam copies/links the
# result to a final path (the pipeline's foodie_data publish step).
#
# Registry:
#   bash {drivers}/deaminase/run_deaminase_prep.sh \
#        --fastq-r1 {fastq_r1} --fastq-r2 {fastq_r2} \
#        --bwa-index {bwa_index} --outdir {outdir} --sample {sample} \
#        --mapq-min {mapq_min} --threads {threads} --publish-bam {publish_bam}
set -euo pipefail

FQ1=""; FQ2=""; BWA_INDEX=""; OUTDIR=""; SAMPLE="deaminase"
MAPQ=30; THREADS=16; PUBLISH=""
while [ $# -gt 0 ]; do
  case "$1" in
    --fastq-r1) FQ1="$2"; shift 2;; --fastq-r2) FQ2="$2"; shift 2;;
    --bwa-index) BWA_INDEX="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;; --mapq-min) MAPQ="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --publish-bam) PUBLISH="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$FQ1" ] && [ -n "$FQ2" ] && [ -n "$BWA_INDEX" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --fastq-r1 --fastq-r2 --bwa-index --outdir required" >&2; exit 2; }
for v in MAPQ PUBLISH; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
[ -n "$MAPQ" ] || MAPQ=30

mkdir -p "$OUTDIR/qc" "$OUTDIR/align"
TRIM1="$OUTDIR/trim_R1.fq.gz"
TRIM2="$OUTDIR/trim_R2.fq.gz"
SORTED="$OUTDIR/aligned.sorted.bam"
FILTERED="$OUTDIR/filtered.bam"

for t in fastp bwa samtools; do
  command -v "$t" >/dev/null 2>&1 || {
    echo "[deaminase_prep] $t not found in this image" >&2; exit 3; }
done
[ -s "$FQ1" ] && [ -s "$FQ2" ] || {
  echo "[deaminase_prep] FASTQ missing" >&2; exit 2; }
[ -s "${BWA_INDEX}.bwt" ] || [ -s "${BWA_INDEX}.bwt.2bit.64" ] || {
  echo "[deaminase_prep] bwa index not found under $BWA_INDEX" >&2; exit 2; }

if [ ! -s "$TRIM1" ] || [ ! -s "$TRIM2" ]; then
  echo "[deaminase_prep] fastp"
  fastp -i "$FQ1" -I "$FQ2" -o "$TRIM1" -O "$TRIM2" -w "$THREADS" \
    -h "$OUTDIR/qc/fastp.html" -j "$OUTDIR/qc/fastp.json"
fi

if [ ! -s "$SORTED" ] || [ ! -f "${SORTED}.bai" ]; then
  echo "[deaminase_prep] bwa mem + sort"
  bwa mem -t "$THREADS" "$BWA_INDEX" "$TRIM1" "$TRIM2" \
    2> "$OUTDIR/align/bwa.log" \
  | samtools view -bS - \
  | samtools sort -@ "$THREADS" -o "$SORTED" -
  samtools index -@ "$THREADS" "$SORTED"
fi

if [ ! -s "$FILTERED" ] || [ ! -f "${FILTERED}.bai" ]; then
  echo "[deaminase_prep] filter MAPQ>=$MAPQ + markdup"
  samtools view -@ "$THREADS" -b -f 2 -F 1804 -q "$MAPQ" "$SORTED" \
    > "$OUTDIR/align/mapped.bam"
  samtools sort -@ "$THREADS" -n -o "$OUTDIR/align/name_sorted.bam" \
    "$OUTDIR/align/mapped.bam"
  samtools fixmate -m "$OUTDIR/align/name_sorted.bam" "$OUTDIR/align/fixmate.bam"
  samtools sort -@ "$THREADS" -o "$OUTDIR/align/coord_sorted.bam" \
    "$OUTDIR/align/fixmate.bam"
  samtools markdup -@ "$THREADS" -r "$OUTDIR/align/coord_sorted.bam" "$FILTERED"
  samtools index -@ "$THREADS" "$FILTERED"
  rm -f "$OUTDIR/align/mapped.bam" "$OUTDIR/align/name_sorted.bam" \
        "$OUTDIR/align/fixmate.bam" "$OUTDIR/align/coord_sorted.bam"
fi

FINAL="$FILTERED"
if [ -n "$PUBLISH" ]; then
  mkdir -p "$(dirname "$PUBLISH")"
  if ln -f "$FILTERED" "$PUBLISH" 2>/dev/null; then
    ln -f "${FILTERED}.bai" "${PUBLISH}.bai" 2>/dev/null \
      || samtools index -@ "$THREADS" "$PUBLISH"
  else
    cp -f "$FILTERED" "$PUBLISH"
    cp -f "${FILTERED}.bai" "${PUBLISH}.bai" 2>/dev/null \
      || samtools index -@ "$THREADS" "$PUBLISH"
  fi
  FINAL="$PUBLISH"
fi

N=$(samtools view -c "$FINAL" 2>/dev/null || echo 0)
python3 - <<PY
import json
from pathlib import Path
Path("$OUTDIR/summary.json").write_text(json.dumps({
    "sample": "$SAMPLE",
    "bam": "$FINAL",
    "filtered_bam": "$FILTERED",
    "mapq_min": int("$MAPQ"),
    "n_alignments": int("$N"),
    "n_reads": None,
    "unit_note": "samtools view -c is an alignment count and is not a read count",
    "assay": "deaminase",
}, indent=2) + "\n")
PY
echo "[deaminase_prep] wrote $FINAL ($N alignments)"
