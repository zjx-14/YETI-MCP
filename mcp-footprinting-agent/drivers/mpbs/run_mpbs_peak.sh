#!/usr/bin/env bash
# Build evaluate-style peak MPBS metrics when metrics.json is missing.
# Sites are FIMO hits inside peaks. Labels are ChIP.
# Scores come from a wig, bigWig, or bedGraph in the caller directory when one exists.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

PEAKS=""; FIMO=""; CHIP=""; TFLIST=""; FOOT=""; OUTDIR=""; CALLER=""; SAMPLE=""; FORCE=0
MOTIF_ACC=""; CALLING_WIG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --peaks) PEAKS="$2"; shift 2;;
    --fimo-root) FIMO="$2"; shift 2;;
    --chip-bed) CHIP="$2"; shift 2;;
    --tf-list) TFLIST="$2"; shift 2;;
    --footprint-bed) FOOT="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --caller) CALLER="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;;
    --force)
      case "${2:-}" in
        ""|0|"{"*) FORCE=0;;
        *) FORCE=1;;
      esac
      shift 2;;
    --motif-accessions) MOTIF_ACC="$2"; shift 2;;
    --calling-signal-wig) CALLING_WIG="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
ARGS=(--peaks "$PEAKS" --fimo-root "$FIMO" --chip-bed "$CHIP" --tf-list "$TFLIST" --footprint-bed "$FOOT" --outdir "$OUTDIR")
[ -n "$CALLER" ] && case "$CALLER" in "{"*) ;; *) ARGS+=(--caller "$CALLER");; esac
[ -n "$SAMPLE" ] && case "$SAMPLE" in "{"*) ;; *) ARGS+=(--sample "$SAMPLE");; esac
[ "$FORCE" = 1 ] && ARGS+=(--force)
[ -n "$MOTIF_ACC" ] && case "$MOTIF_ACC" in "{"*) ;; *) ARGS+=(--motif-accessions "$MOTIF_ACC");; esac
[ -n "$CALLING_WIG" ] && case "$CALLING_WIG" in "{"*) ;; *) ARGS+=(--calling-signal-wig "$CALLING_WIG");; esac
"$MCP_PY" "$HERE/run_mpbs_peak.py" "${ARGS[@]}"
