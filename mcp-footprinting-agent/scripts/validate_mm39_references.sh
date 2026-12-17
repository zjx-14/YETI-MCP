#!/usr/bin/env bash
# Smoke-check mm39 reference files inside the biotools image (optional site paths via env).
set -euo pipefail

RUNS="${FOOTPRINT_MCP_RUNS_ROOT:-./runs}"
REF="${FOOTPRINT_MCP_REFERENCE_CACHE:-${RUNS}/_references}"
WS="${FOOTPRINT_MCP_WORKSPACE:-${RUNS}/_workspace}"

SIF="${SIF:-${WS}/containers/biotools.sif}"
FA="${MM39_FA:-${REF}/genome/mm39.fa}"
SIZES="${MM39_SIZES:-${REF}/genome/mm39.chrom.sizes}"
BL="${MM39_BL:-${REF}/blacklist/mm39.excluderanges.bed}"
META="${JASPAR_META:-${REF}/motif/jaspar_core_metadata.tsv}"

for f in "$SIF" "$FA" "$SIZES"; do
  test -f "$f" || { echo "missing: $f" >&2; exit 1; }
done
echo "mm39 reference smoke OK"
