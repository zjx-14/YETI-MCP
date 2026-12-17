#!/usr/bin/env bash
# Prepare the local demo: check the host, install the Mini Reference and
# example dataset, and create the MCP virtualenv. Caller images are pulled
# later by the planned MCP setup steps.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
cd "$ROOT"

if [ -x "$HOME/.local/bin/apptainer" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi

mkdir -p logs output images reference data
PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
  if ! python3 -m venv "$ROOT/.venv"; then
    rm -rf "$ROOT/.venv"
    python3 -m venv --without-pip "$ROOT/.venv"
    curl -fsSL https://bootstrap.pypa.io/get-pip.py | "$PYTHON"
  fi
  "$PYTHON" -m pip install --upgrade pip
  "$PYTHON" -m pip install -r "$REPO/mcp-footprinting-agent/requirements.txt"
  if [ -f "$REPO/mcp-footprinting-agent/requirements.lock" ]; then
    "$PYTHON" -m pip install -r "$REPO/mcp-footprinting-agent/requirements.lock"
  fi
fi

echo "setup_demo: checking host and resources"
set +e
if [ -x /usr/bin/time ]; then
  PYTHONUNBUFFERED=1 /usr/bin/time -v -o logs/setup.time "$PYTHON" "$ROOT/scripts/setup_resources.py" "$@" 2>&1 | tee logs/setup.log
else
  PYTHONUNBUFFERED=1 "$PYTHON" "$ROOT/scripts/setup_resources.py" "$@" 2>&1 | tee logs/setup.log
fi
status=${PIPESTATUS[0]}
set -e
if [ "$status" -ne 0 ]; then
  echo "setup_demo failed. See logs/setup.log" >&2
  exit "$status"
fi
echo "setup_demo complete. Next: ./run_peer.sh  (or ./run_demo.sh with a strategy)"
