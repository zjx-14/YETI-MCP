#!/usr/bin/env bash
# BinDNase driver — faithful port of the validated HPC pipeline, restructured to run
# INSIDE the BinDNase image as one entrypoint.
#
# Ports (all in this directory):
#   prepare_bindnase_data.py  BAM + FIMO + ChIP -> 8 matrices + test-site BEDs per TF (needs pysam)
#   bindnase_driver.R         upstream BinDNase model -> per-site predictions.tsv (needs R + pROC
#                             + the BinDNase R sources at --bindnase-src, e.g. /opt/BinDNase in-image)
#   bindnase_join.py          predictions + site BEDs -> footprints.bed
#
# NOTE — BinDNase is supervised and was originally TWO containers (biotools for prep,
# bindnase for the R model). To run as one MCP job the image must have BOTH python3+pysam
# AND R+pROC+BinDNase. If your published image is R-only, run prepare separately in a
# python/pysam container and point --data-dir at its output.
#
# FIMO tree layout expected: <fimo-root>/<TF>/<ACCESSION>/fimo.tsv
#
# Registry command:
#   bash {drivers}/bindnase/run_bindnase.sh --bam {bam} --peaks {peaks} --chip-bed {chip_bed} \
#        --tfs {tf} --fimo-root {fimo_root} --celltype {sample} --outdir {outdir} \
#        --bindnase-src /opt/BinDNase --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

BAM=""; PEAKS=""; CHIP=""; TFS=""; FIMO_ROOT=""; CELLTYPE="sample"; OUTDIR=""
BINDNASE_SRC="/opt/BinDNase"; THREADS=8; FLANK=98; MAPQ=1
TRAIN_CHROMS="chr1,chr2,chr3,chr4,chr5,chr6,chr7,chr8,chr9,chr10,chr11,chr12,chr13,chr14,chr15,chr16"
TEST_CHROMS="chr17,chr18,chr19,chr20,chr21,chr22,chrX"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --chip-bed) CHIP="$2"; shift 2;;
    --tfs) TFS="$2"; shift 2;;
    --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --celltype) CELLTYPE="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --bindnase-src) BINDNASE_SRC="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --flank) FLANK="$2"; shift 2;;
    --mapq) MAPQ="$2"; shift 2;;
    --train-chroms) TRAIN_CHROMS="$2"; shift 2;;
    --test-chroms) TEST_CHROMS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
for req in BAM PEAKS CHIP TFS FIMO_ROOT OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]')" >&2; exit 2; }
done
[ -d "$BINDNASE_SRC" ] || { echo "BinDNase R sources not found at $BINDNASE_SRC — set --bindnase-src" >&2; exit 3; }

DATA="$OUTDIR/data"; MODEL="$OUTDIR/model"
mkdir -p "$DATA" "$MODEL"
DONE_TFS=""

IFS=',' read -ra TF_ARR <<< "$TFS"
for TF in "${TF_ARR[@]}"; do
  TF="$(echo "$TF" | xargs)"; [ -n "$TF" ] || continue
  # resolve FIMO table: <fimo-root>/<TF>/<ACCESSION>/fimo.tsv (first accession)
  FIMO_TSV=$(find "$FIMO_ROOT/$TF" -name fimo.tsv 2>/dev/null | sort | head -1 || true)
  if [ -z "$FIMO_TSV" ]; then echo "[$TF] no FIMO table under $FIMO_ROOT/$TF — skipping" >&2; continue; fi

  echo "[$TF] prepare"
  if ! python3 "$HERE/prepare_bindnase_data.py" --tf "$TF" --celltype "$CELLTYPE" \
        --fimo-tsv "$FIMO_TSV" --bam "$BAM" --peaks "$PEAKS" --chip-bed "$CHIP" \
        --out-dir "$DATA" --flank "$FLANK" --mapq "$MAPQ" \
        --train-chroms "$TRAIN_CHROMS" --test-chroms "$TEST_CHROMS"; then
    echo "[$TF] prepare failed — skipping" >&2; continue
  fi

  echo "[$TF] model+predict"
  if ! Rscript "$HERE/bindnase_driver.R" "$BINDNASE_SRC" "$DATA" "$CELLTYPE" "$TF" "$MODEL"; then
    echo "[$TF] BinDNase R driver failed — skipping" >&2; continue
  fi
  DONE_TFS="${DONE_TFS:+$DONE_TFS,}$TF"
done

[ -n "$DONE_TFS" ] || { echo "no TF completed" >&2; exit 4; }

echo "[bindnase] assembling footprints.bed for: $DONE_TFS"
python3 "$HERE/bindnase_join.py" --data-dir "$DATA" --model-dir "$MODEL" \
  --celltype "$CELLTYPE" --tfs "$DONE_TFS" --out "$OUTDIR/footprints.bed"
echo "[bindnase] done: $(wc -l < "$OUTDIR/footprints.bed" | tr -d ' ') footprints -> $OUTDIR/footprints.bed"
