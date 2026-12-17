#!/usr/bin/env bash
# Clear demo run state so the next feasibility test starts from an empty output tree.
#
#   ./scripts/reset_demo_env.sh
#       Removes output/ (every peer runs root, summaries) and run logs/traces.
#       Keeps .venv, images, reference, unpacked data, and logs/setup_summary.json.
#
#   ./scripts/reset_demo_env.sh --full
#       Also removes unpacked data, reference, images, the FIMO package, and
#       the download cache. Run ./setup_demo.sh before the demos.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
FULL=0
if [ "${1:-}" = "--full" ]; then
  FULL=1
elif [ -n "${1:-}" ]; then
  echo "Usage: $0 [--full]" >&2
  exit 2
fi

echo "reset_demo_env: clearing run outputs under $ROOT"
rm -rf output
rm -f \
  logs/run.log logs/run.time \
  logs/run_tool_trace.json \
  logs/run_singlecell_*.log logs/run_singlecell_*.time \
  logs/run_singlecell_*_tool_trace.json \
  logs/e2e_*.log logs/demos_only_e2e.log
mkdir -p output logs

if [ "$FULL" -eq 1 ]; then
  echo "reset_demo_env: full wipe of unpacked demo inputs"
  rm -rf data reference images resources/fimo_chr19 logs/download-cache
  rm -rf "${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo/download-cache"
  rm -f logs/setup_summary.json logs/setup.log logs/setup.time
  rm -f "${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo/logs/setup_summary.json"
  mkdir -p data reference images resources logs
  echo "reset_demo_env: full wipe done. Next: ./setup_demo.sh"
else
  echo "reset_demo_env: run outputs cleared. Setup assets were kept."
fi
