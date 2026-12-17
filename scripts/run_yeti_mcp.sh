#!/bin/sh
# Official MCP entry for the checkout that contains this script.
#
# Portable defaults stay in mcp-footprinting-agent/run_mcp_server.sh.
# This script does not set execution mode, scheduler, or container runtime.
# A site file selected by FOOTPRINT_MCP_CONFIG keeps those values.
#
# Identity hashes are not reimplemented here. --check and
# FOOTPRINT_MCP_LAUNCHER_EXEC=0 ask mcp_footprint.runtime_launch and exit
# without serving. A real start execs python -m mcp_footprint, which calls
# authorize_process() in that process before server.main().
#
# Diagnostics go to stderr. stdout is reserved for MCP.
set -eu

# Bytecode stays out of the checkout.
export PYTHONDONTWRITEBYTECODE=1

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
CHECK=0
if [ "${1:-}" = "--check" ]; then
  CHECK=1
  shift
fi

reject() {
  echo "yeti-mcp: $*" >&2
  exit 1
}

PY=$("$ROOT/scripts/yeti_runtime_python.sh" core)
PKG="$ROOT/mcp-footprinting-agent/mcp_footprint"
if [ ! -x "$PY" ]; then
  reject "interpreter missing: ${PY:-unresolved}"
fi
if [ ! -f "$PKG/runtime_identity.py" ] || [ ! -f "$PKG/runtime_launch.py" ]; then
  reject "runtime package is incomplete under $PKG"
fi

if [ -n "${PYTHONPATH:-}" ]; then
  FIRST=${PYTHONPATH%%:*}
  FIRST_RESOLVED=$(cd "$FIRST" 2>/dev/null && pwd -P || true)
  EXPECTED=$(cd "$ROOT/mcp-footprinting-agent" && pwd -P)
  if [ -z "$FIRST_RESOLVED" ] || [ "$FIRST_RESOLVED" != "$EXPECTED" ]; then
    reject "PYTHONPATH selects ${FIRST}, not $EXPECTED"
  fi
fi
export PYTHONPATH="$ROOT/mcp-footprinting-agent"

# The system CA bundle does not include SSL.com's 2022 ECC root. Point Python
# at the venv's certifi bundle so urllib on this process and its children can
# fetch UCSC. Leave an explicit SSL_CERT_FILE from the environment unchanged.
if [ -z "${SSL_CERT_FILE:-}" ]; then
  CA=$("$PY" -c 'import certifi; print(certifi.where())' 2>/dev/null || true)
  if [ -n "$CA" ] && [ -f "$CA" ]; then
    export SSL_CERT_FILE="$CA"
    export REQUESTS_CA_BUNDLE="$CA"
  fi
fi

if [ -n "${FOOTPRINT_MCP_WORKDIR:-}" ]; then
  WD=$(cd "$FOOTPRINT_MCP_WORKDIR" 2>/dev/null && pwd -P || true)
  if [ -z "$WD" ] || [ "$WD" != "$ROOT" ]; then
    reject "FOOTPRINT_MCP_WORKDIR selects ${FOOTPRINT_MCP_WORKDIR}, not $ROOT"
  fi
fi
export FOOTPRINT_MCP_WORKDIR="$ROOT"

cd "$ROOT"

if [ -n "${FOOTPRINT_MCP_CONFIG:-}" ]; then
  case "$FOOTPRINT_MCP_CONFIG" in
    /*) ;;
    *) FOOTPRINT_MCP_CONFIG="$ROOT/$FOOTPRINT_MCP_CONFIG" ;;
  esac
  if [ ! -f "$FOOTPRINT_MCP_CONFIG" ]; then
    reject "FOOTPRINT_MCP_CONFIG does not exist: $FOOTPRINT_MCP_CONFIG"
  fi
  export FOOTPRINT_MCP_CONFIG
elif [ ! -f "$ROOT/mcp-footprinting-agent/config/config.yaml" ]; then
  reject "FOOTPRINT_MCP_CONFIG is unset and config/config.yaml is missing"
fi

STAMP="$ROOT/demo/minimal/logs/mcp_source_stamp"
if [ -f "$STAMP" ]; then
  CURRENT=$("$PY" "$ROOT/scripts/mcp_tree_digest.py" "$ROOT")
  RECORDED=$(awk 'NR==1 { print; exit }' "$STAMP")
  if [ -z "$RECORDED" ] || [ "$CURRENT" != "$RECORDED" ]; then
    reject "MCP tree digest $CURRENT does not match the sync stamp ${RECORDED:-empty}. Run scripts/sync_mcp_tree.sh from the official checkout before starting this copy."
  fi
  echo "yeti-mcp: source_digest=$CURRENT" >&2
fi

if [ -f "$ROOT/runtime-manifest.json" ]; then
  export YETI_RELEASE_ROOT="$ROOT"
  YETI_RELEASE_ID=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("release_id") or "")' "$ROOT/runtime-manifest.json")
  export YETI_RELEASE_ID
  echo "yeti-mcp: release_id=$YETI_RELEASE_ID release_root=$YETI_RELEASE_ROOT" >&2
fi

echo "yeti-mcp: repository=$ROOT interpreter=$PY" >&2

if [ "$CHECK" = 1 ] || [ "${FOOTPRINT_MCP_LAUNCHER_EXEC:-1}" = "0" ]; then
  if ! "$PY" -m mcp_footprint.runtime_launch; then
    reject "runtime identity rejected this process"
  fi
  exit 0
fi

# Serving starts here. Do not sync or SSH while the MCP client is connecting.
# A remote checkout is checked when a run selects that host, via
# scripts/sync_mcp_tree.sh. A copy that already carries mcp_source_stamp
# verified that local stamp above.

# One in-process authorization. Do not call runtime_launch again here.
exec "$PY" -m mcp_footprint "$@"
