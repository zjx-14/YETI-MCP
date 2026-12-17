#!/bin/sh
# yeti-hpc-slurm stdio entry. Uses this checkout's core runtime.
set -eu

# Bytecode stays out of the checkout.
export PYTHONDONTWRITEBYTECODE=1

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
PY=$("$ROOT/scripts/yeti_runtime_python.sh" core)
if [ ! -x "$PY" ]; then
  echo "yeti-hpc-mcp: interpreter missing: ${PY:-unresolved}" >&2
  exit 1
fi
if [ -n "${PYTHONPATH:-}" ]; then
  FIRST=${PYTHONPATH%%:*}
  FIRST_RESOLVED=$(cd "$FIRST" 2>/dev/null && pwd -P || true)
  EXPECTED=$(cd "$ROOT/mcp-footprinting-agent" && pwd -P)
  if [ -z "$FIRST_RESOLVED" ] || [ "$FIRST_RESOLVED" != "$EXPECTED" ]; then
    echo "yeti-hpc-mcp: PYTHONPATH selects ${FIRST}, not $EXPECTED" >&2
    exit 1
  fi
fi
export PYTHONPATH="$ROOT/mcp-footprinting-agent"
if [ -f "$ROOT/runtime-manifest.json" ]; then
  export YETI_RELEASE_ROOT="$ROOT"
  YETI_RELEASE_ID=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("release_id") or "")' "$ROOT/runtime-manifest.json")
  export YETI_RELEASE_ID
fi
SERVER="$ROOT/mcp-hpc-slurm/server.py"

if [ ! -f "$SERVER" ]; then
  echo "yeti-hpc-mcp: missing $SERVER" >&2
  exit 1
fi

echo "yeti-hpc-mcp: interpreter=$PY" >&2
exec "$PY" "$SERVER" "$@"