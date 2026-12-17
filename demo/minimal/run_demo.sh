#!/usr/bin/env bash
# Run one bulk strategy, or both, through the live YETI-MCP server.
# Usage: ./run_demo.sh [motif-agnostic|motif-informed|both]
# Each strategy is goal=balanced. They are separate peers.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
if [ "$(uname -s)" = "Darwin" ]; then
  exec "$REPO/scripts/sync_mcp_tree.sh" --run demo/minimal/run_demo.sh "$@"
fi
cd "$ROOT"

PYTHON="${ROOT}/.venv/bin/python"
PROMPT="${ROOT}/scripts/demo_peer_prompt.py"

accept_workdir_args=()
strategy_args=()
for arg in "$@"; do
  case "$arg" in
    --accept-workdir) accept_workdir_args+=(--accept-workdir) ;;
    -h|--help)
      sed -n '1,4p' "$0"
      exit 0
      ;;
    -*)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
    *) strategy_args+=("$arg") ;;
  esac
done

if [ "${#strategy_args[@]}" -eq 0 ]; then
  strategy="$("$PYTHON" "$PROMPT" bulk)"
else
  strategy="${strategy_args[0]}"
fi
if [ "$strategy" = "both" ]; then
  env -u YETI_DEMO_PEER "$0" motif-agnostic
  env -u YETI_DEMO_PEER "$0" motif-informed
  exit 0
fi
if [ "$strategy" != "motif-agnostic" ] && [ "$strategy" != "motif-informed" ]; then
  echo "Usage: $0 [motif-agnostic|motif-informed|both]" >&2
  exit 2
fi

demo_state="${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo"
if [ ! -f "$demo_state/logs/setup_summary.json" ]; then
  echo "Run ./setup_demo.sh first." >&2
  exit 1
fi
if [ -x "$HOME/.local/bin/apptainer" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi
if [ ! -x "$PYTHON" ]; then
  echo "Missing $PYTHON. Run ./setup_demo.sh first." >&2
  exit 1
fi

tag="${strategy//-/_}"
mkdir -p logs output
export YETI_DEMO_PEER="${YETI_DEMO_PEER:-bulk_${tag}}"
echo "run_demo: peer ${YETI_DEMO_PEER} strategy ${strategy} goal=balanced"
set +e
if [ -x /usr/bin/time ]; then
  PYTHONUNBUFFERED=1 /usr/bin/time -v -o "logs/run_bulk_${tag}.time" \
    "$PYTHON" "$ROOT/scripts/run_agent_demo.py" --strategy "$strategy" \
    "${accept_workdir_args[@]}" \
    2>&1 | tee "logs/run_bulk_${tag}.log"
else
  PYTHONUNBUFFERED=1 "$PYTHON" "$ROOT/scripts/run_agent_demo.py" --strategy "$strategy" \
    "${accept_workdir_args[@]}" \
    2>&1 | tee "logs/run_bulk_${tag}.log"
fi
status=${PIPESTATUS[0]}
set -e
handoff="output/peers/${YETI_DEMO_PEER}/presenter_handoff.txt"
if [ -f "$handoff" ]; then
  echo "Presenter handoff:"
  cat "$handoff"
fi
if [ "$status" -ne 0 ]; then
  echo "run_demo failed. See logs/run_bulk_${tag}.log" >&2
  exit "$status"
fi
echo "run_demo complete."
