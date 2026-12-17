#!/usr/bin/env bash
# Copy chip TF + MA allowlists from benchmark/pipeline into MCP data/ (standalone deploy).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PIPE="${ROOT}/../../pipeline/pipelines/motif_lists"
DEST_TF="${ROOT}/data/tf_lists"
DEST_MA="${ROOT}/data/motif_lists"
mkdir -p "$DEST_TF" "$DEST_MA"
cp "$PIPE/tf_list.chip_k562.txt" "$DEST_TF/chip_k562.txt"
cp "$PIPE/tf_list.chip_gm12878.txt" "$DEST_TF/chip_gm12878.txt"
cp "$PIPE/motif_accessions.chip_k562.txt" "$DEST_MA/motif_accessions.chip_k562.txt"
cp "$PIPE/motif_accessions.chip_gm12878.txt" "$DEST_MA/motif_accessions.chip_gm12878.txt"
echo "Synced chip motif lists into $DEST_TF and $DEST_MA"
