#!/usr/bin/env bash
# Clean-room e2e: setup data wipe, then five peer demos (see scripts/run_demos_matrix.sh).
# Set YETI_DEMO_E2E_PARALLEL=1 to run peers concurrently (heavy).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
if [ "$(uname -s)" = "Darwin" ]; then
  exec "$REPO/scripts/sync_mcp_tree.sh" --run demo/minimal/scripts/run_demos_only_e2e.sh "$@"
fi
cd "$ROOT"
export YETI_DEMO_ALLOW_LOCAL_ARCHIVE="${YETI_DEMO_ALLOW_LOCAL_ARCHIVE:-1}"
LOG="$ROOT/logs/demos_only_e2e.log"
exec > >(tee -a "$LOG") 2>&1
echo "=== demos only start $(date -Iseconds) ==="
bash "$ROOT/scripts/reset_demo_env.sh"
if [ "${YETI_DEMO_E2E_PARALLEL:-0}" = "1" ]; then
  bash "$ROOT/scripts/run_demos_matrix.sh" --parallel
else
  bash "$ROOT/scripts/run_demos_matrix.sh"
fi
echo "=== demos only done $(date -Iseconds) ==="