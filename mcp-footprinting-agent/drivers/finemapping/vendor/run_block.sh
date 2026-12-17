#!/usr/bin/env bash
# One container invocation: plink LD (skip if .ld exists) + susie_rss.
set -euo pipefail

REF_PREFIX="$1"
EXTRACT="$2"
LD_PREFIX="$3"
ZSCORE="$4"
N="$5"
SUSIE_PREFIX="$6"
L="$7"
THREADS="$8"
RSCRIPT="$9"

LD_FILE="${LD_PREFIX}.ld"

if [[ ! -s "${LD_FILE}" ]]; then
  plink --bfile "${REF_PREFIX}" \
    --extract "${EXTRACT}" \
    --r2 square \
    --out "${LD_PREFIX}" \
    --threads "${THREADS}"
fi

Rscript "${RSCRIPT}" "${ZSCORE}" "${LD_FILE}" "${N}" "${SUSIE_PREFIX}" "${L}"
