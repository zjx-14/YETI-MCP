#!/usr/bin/env bash
# Bootstrap RGT-HINT rgtdata tree (data.config + optional hg38 genome).
#
# Port of pipelines/hint/pipeline.py step2_prepare:
#   1. If data.config missing: extract /root/rgtdata from hint.sif into --rgtdata
#   2. If hg38/genome_hg38.fa missing and --fetch-genome=1: run setupGenomicData.py
#
# IMPORTANT (must-prestage vs tool):
#   - Extracting the first-party rgtdata skeleton from the SIF needs NO network.
#   - setupGenomicData.py downloads genome indexes and NEEDS network. Compute
#     nodes typically have none — either pre-stage a complete rgtdata (with
#     hg38/genome_hg38.fa) or run this tool with --fetch-genome 1 on a login /
#     build host that can reach the RGT servers, then point references.rgtdata
#     at that directory for all HINT jobs.
#
# Usage (inside hint.sif, or via MCP container_exec):
#   bash {drivers}/hint/run_rgtdata_bootstrap.sh --rgtdata {rgtdata} \
#        --organism hg38 --fetch-genome {fetch_genome}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"

RGTDATA=""; ORGANISM="hg38"; FETCH_GENOME=0
while [ $# -gt 0 ]; do
  case "$1" in
    --rgtdata) RGTDATA="$2"; shift 2;;
    --organism) ORGANISM="$2"; shift 2;;
    --fetch-genome) FETCH_GENOME="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

case "$RGTDATA" in ""|"{"*) echo "[rgtdata] --rgtdata is required" >&2; exit 2;; esac
case "$ORGANISM" in ""|"{"*) ORGANISM="hg38";; esac
case "$FETCH_GENOME" in 1|true|TRUE|yes|YES|on|ON) FETCH_GENOME=1;; *) FETCH_GENOME=0;; esac

mkdir -p "$RGTDATA"
export RGTDATA

DATA_CONFIG="$RGTDATA/data.config"
GENOME_FA="$RGTDATA/$ORGANISM/genome_${ORGANISM}.fa"

if [ ! -f "$DATA_CONFIG" ]; then
  echo "[rgtdata] extracting first-party rgtdata from image into $RGTDATA"
  # Prefer in-image /root/rgtdata; fall back to /opt/rgtdata if layouts differ.
  SRC=""
  for cand in /root/rgtdata /opt/rgtdata /rgtdata; do
    if [ -d "$cand" ] && [ -f "$cand/data.config" -o -f "$cand/setupGenomicData.py" ]; then
      SRC="$cand"; break
    fi
  done
  if [ -z "$SRC" ]; then
    echo "[rgtdata] ERROR: no rgtdata tree inside the HINT image." >&2
    echo "[rgtdata] Pre-stage a complete tree (data.config + $ORGANISM/genome) at" >&2
    echo "[rgtdata]   $RGTDATA" >&2
    echo "[rgtdata] and set references.rgtdata to that path." >&2
    exit 3
  fi
  # Copy rather than tar-from-host so this works under both apptainer and docker.
  # --skip-old-files equivalent: do not overwrite existing files.
  ( cd "$SRC" && tar -cf - . ) | ( cd "$RGTDATA" && tar -xpf - --skip-old-files )
  if [ ! -f "$DATA_CONFIG" ]; then
    echo "[rgtdata] ERROR: extraction left no data.config under $RGTDATA" >&2
    exit 4
  fi
  echo "[rgtdata] extracted from $SRC"
else
  echo "[rgtdata] data.config present — skip extract"
fi

if [ -f "$GENOME_FA" ]; then
  echo "[rgtdata] genome present: $GENOME_FA"
  echo "[rgtdata] ready: $RGTDATA"
  exit 0
fi

if [ "$FETCH_GENOME" -eq 0 ]; then
  echo "[rgtdata] ERROR: $GENOME_FA is missing." >&2
  echo "[rgtdata] setupGenomicData.py needs network and is NOT run by default" >&2
  echo "[rgtdata] (compute nodes are usually offline)." >&2
  echo "[rgtdata] Either:" >&2
  echo "[rgtdata]   1) Pre-stage a complete rgtdata (must-prestage) and set references.rgtdata, or" >&2
  echo "[rgtdata]   2) Re-run ensure_hint_rgtdata / this script with --fetch-genome 1" >&2
  echo "[rgtdata]      on a host that can reach RGT download servers." >&2
  exit 5
fi

SETUP=""
for cand in "$RGTDATA/setupGenomicData.py" /root/rgtdata/setupGenomicData.py; do
  if [ -f "$cand" ]; then SETUP="$cand"; break; fi
done
[ -n "$SETUP" ] || { echo "[rgtdata] setupGenomicData.py not found" >&2; exit 6; }

echo "[rgtdata] fetching $ORGANISM genome via setupGenomicData.py (needs network)"
# setupGenomicData flags: --hg38 / --hg19 / ...
FLAG="--${ORGANISM}"
MCP_PY="$(_mcp_py)" || exit 3
"$MCP_PY" "$SETUP" "$FLAG"

if [ ! -f "$GENOME_FA" ]; then
  echo "[rgtdata] ERROR: setupGenomicData finished but $GENOME_FA still missing" >&2
  exit 7
fi
echo "[rgtdata] ready: $RGTDATA"
