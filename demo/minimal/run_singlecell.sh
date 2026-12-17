#!/usr/bin/env bash
# Run one single-cell demo, or all four, through analyse and report.
# Usage: ./run_singlecell.sh <scatac|bmmc|all> [motif-agnostic|motif-informed|both] [--continue-on-error]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
if [ "$(uname -s)" = "Darwin" ]; then
  exec "$REPO/scripts/sync_mcp_tree.sh" --run demo/minimal/run_singlecell.sh "$@"
fi
cd "$ROOT"

PYTHON="${ROOT}/.venv/bin/python"
PROMPT="${ROOT}/scripts/demo_peer_prompt.py"

extra_args=()
positional=()
for arg in "$@"; do
  case "$arg" in
    --continue-on-error) extra_args+=(--continue-on-error) ;;
    --accept-workdir) extra_args+=(--accept-workdir) ;;
    -h|--help)
      sed -n '1,4p' "$0"
      exit 0
      ;;
    -*)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
    *) positional+=("$arg") ;;
  esac
done
if [ "${YETI_DEMO_CONTINUE_ON_ERROR:-0}" = "1" ]; then
  extra_args+=(--continue-on-error)
fi

if [ "${#positional[@]}" -eq 0 ]; then
  IFS=$'\t' read -r dataset strategy < <("$PYTHON" "$PROMPT" singlecell)
elif [ "${#positional[@]}" -eq 1 ]; then
  IFS=$'\t' read -r dataset strategy < <("$PYTHON" "$PROMPT" singlecell "${positional[0]}")
else
  dataset="${positional[0]}"
  strategy="${positional[1]}"
fi
demo_state="${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo"
if [ ! -f "$demo_state/logs/setup_summary.json" ]; then
  echo "Run ./setup_demo.sh first. The single-cell demos use that Mini Reference." >&2
  exit 1
fi
if [ -x "$HOME/.local/bin/apptainer" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi
if [ ! -x "$PYTHON" ]; then
  echo "Missing $PYTHON. Run ./setup_demo.sh first." >&2
  exit 1
fi

mkdir -p logs output
log_tag="$dataset"
if [ "$strategy" != "both" ]; then
  log_tag="${dataset}_${strategy//-/_}"
fi
if [ -z "${YETI_DEMO_PEER:-}" ]; then
  export YETI_DEMO_PEER="$log_tag"
fi
echo "run_singlecell: peer ${YETI_DEMO_PEER} ${dataset} ${strategy}"
set +e
if [ -x /usr/bin/time ]; then
  PYTHONUNBUFFERED=1 /usr/bin/time -v -o "logs/run_singlecell_${log_tag}.time" \
    "$PYTHON" "$ROOT/scripts/run_singlecell_demo.py" --dataset "$dataset" --strategy "$strategy" \
    "${extra_args[@]}" \
    2>&1 | tee "logs/run_singlecell_${log_tag}.log"
else
  PYTHONUNBUFFERED=1 "$PYTHON" "$ROOT/scripts/run_singlecell_demo.py" --dataset "$dataset" --strategy "$strategy" \
    "${extra_args[@]}" \
    2>&1 | tee "logs/run_singlecell_${log_tag}.log"
fi
status=${PIPESTATUS[0]}
set -e
handoff="output/peers/${YETI_DEMO_PEER}/presenter_handoff.txt"
if [ -f "$handoff" ]; then
  echo "Presenter handoff:"
  cat "$handoff"
fi
if [ "$status" -ne 0 ]; then
  echo "run_singlecell failed. See logs/run_singlecell_${log_tag}.log" >&2
  exit "$status"
fi
echo "run_singlecell complete."
echo "Trace: output/peers/${YETI_DEMO_PEER}/tool_trace.json"
