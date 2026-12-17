#!/usr/bin/env bash
# BinDNase MODEL phase — runs in the bindnase image (needs R + pROC + BinDNase sources).
# For each TF that has prep data, trains + predicts via bindnase_driver.R -> model/.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

TFS=""; CELLTYPE="sample"; OUTDIR=""; BINDNASE_SRC="/opt/BinDNase"; CHROM_MODE="holdout"
while [ $# -gt 0 ]; do
  case "$1" in
    --tfs) TFS="$2"; shift 2;; --celltype) CELLTYPE="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --bindnase-src) BINDNASE_SRC="$2"; shift 2;;
    --chrom-mode) CHROM_MODE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
case "$CHROM_MODE" in ""|"{"*) CHROM_MODE="holdout";; esac
[ -n "$TFS" ] && [ -n "$OUTDIR" ] || { echo "usage: --tfs --outdir required" >&2; exit 2; }
[ -d "$BINDNASE_SRC" ] || { echo "BinDNase R sources not found at $BINDNASE_SRC — set --bindnase-src" >&2; exit 3; }
DATA="$OUTDIR/data"; MODEL="$OUTDIR/model"; mkdir -p "$MODEL"

IFS=',' read -ra TF_ARR <<< "$TFS"
DONE=""
for TF in "${TF_ARR[@]}"; do
  TF="$(echo "$TF" | xargs)"; [ -n "$TF" ] || continue
  if [ "$CHROM_MODE" = "cross_cell" ]; then
    TRAIN_DATA="$OUTDIR/cross_cell_train/data"
    TRAIN_MODEL="$OUTDIR/cross_cell_train/model"
    mkdir -p "$TRAIN_MODEL"
    tok=1
    for f in train.positive train.negative; do
      [ -s "$TRAIN_DATA/${CELLTYPE}.${TF}.${f}" ] || tok=0
    done
    [ "$tok" = 1 ] || { echo "[$TF] train matrices incomplete — skipping" >&2; continue; }
    if [ ! -s "$TRAIN_MODEL/${TF}.model" ]; then
      echo "[$TF] train (bindnase cross_cell)"
      Rscript "$HERE/bindnase_driver.R" "$BINDNASE_SRC" "$TRAIN_DATA" "$CELLTYPE" "$TF" "$TRAIN_MODEL" \
        || { echo "[$TF] train failed — skipping" >&2; continue; }
    fi
    pok=0
    for f in test.positive test.negative; do
      [ -s "$DATA/${CELLTYPE}.${TF}.${f}" ] && pok=1
    done
    [ "$pok" = 1 ] || { echo "[$TF] no target test matrix — skipping" >&2; continue; }
    echo "[$TF] score with $TRAIN_MODEL/${TF}.model"
    if Rscript "$HERE/bindnase_driver.R" "$BINDNASE_SRC" "$DATA" "$CELLTYPE" "$TF" "$MODEL" \
        "$TRAIN_MODEL/${TF}.model"; then
      DONE="${DONE:+$DONE,}$TF"
    else
      echo "[$TF] BinDNase R driver failed — skipping" >&2
    fi
    continue
  fi
  # require the four prep matrices for this TF
  ok=1
  for f in train.positive train.negative test.positive test.negative; do
    [ -s "$DATA/${CELLTYPE}.${TF}.${f}" ] || ok=0
  done
  [ "$ok" = 1 ] || { echo "[$TF] prep data incomplete — skipping model" >&2; continue; }
  echo "[$TF] model+predict (bindnase)"
  if Rscript "$HERE/bindnase_driver.R" "$BINDNASE_SRC" "$DATA" "$CELLTYPE" "$TF" "$MODEL"; then
    DONE="${DONE:+$DONE,}$TF"
  else
    echo "[$TF] BinDNase R driver failed — skipping" >&2
  fi
done
[ -n "$DONE" ] || { echo "no TF completed" >&2; exit 4; }
echo "[bindnase-model] done TFs: $DONE -> $MODEL"
