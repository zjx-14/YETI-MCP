#!/usr/bin/env bash
# Run one of the six demo peers. With no args, shows an interactive menu.
# Usage: ./run_peer.sh [peer_id]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
if [ "$(uname -s)" = "Darwin" ]; then
  exec "$REPO/scripts/sync_mcp_tree.sh" --run demo/minimal/run_peer.sh "$@"
fi
cd "$ROOT"

PYTHON="${ROOT}/.venv/bin/python"
PROMPT="${ROOT}/scripts/demo_peer_prompt.py"
if [ ! -x "$PYTHON" ]; then
  echo "Missing $PYTHON. Run ./setup_demo.sh first." >&2
  exit 1
fi

extra_args=()
for arg in "$@"; do
  case "$arg" in
    --accept-workdir) extra_args+=(--accept-workdir) ;;
    --continue-on-error) extra_args+=(--continue-on-error) ;;
    -h|--help)
      sed -n '1,4p' "$0"
      echo ""
      sed -n '31,38p' "$ROOT/README.md"
      exit 0
      ;;
    -*)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

peer_arg=""
for arg in "$@"; do
  case "$arg" in
    --accept-workdir|--continue-on-error|-h|--help) ;;
    *) peer_arg="$arg" ;;
  esac
done

IFS=$'\t' read -r kind field1 field2 < <("$PYTHON" "$PROMPT" peer ${peer_arg:+"$peer_arg"})
case "$kind" in
  bulk)
    exec "$ROOT/run_demo.sh" "$field1" "${extra_args[@]}"
    ;;
  singlecell)
    exec "$ROOT/run_singlecell.sh" "$field1" "$field2" "${extra_args[@]}"
    ;;
  *)
    echo "demo peer prompt returned unexpected line: $kind" >&2
    exit 2
    ;;
esac