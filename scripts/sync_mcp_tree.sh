#!/usr/bin/env bash
# Copy this checkout's MCP code to the remote agent tree, then refuse to
# continue unless that tree hashes to the same digest.
#
#   ./scripts/sync_mcp_tree.sh
#   ./scripts/sync_mcp_tree.sh --if-stale
#   ./scripts/sync_mcp_tree.sh --run demo/minimal/run_demo.sh motif-informed
#
# --if-stale compares digests first and transfers only when they differ.
# The destination is the execution host selected for the run:
#   FOOTPRINT_MCP_CONFIG execution.mode=ssh and execution.ssh_host,
#   or FOOTPRINT_MCP_SSH_HOST. YETI_DEMO_SSH and YETI_DEMO_DIR override those.
# mode=local has nothing to copy. This script does not assume a site address.
#
# Direct ssh uses -n so it does not read the caller's stdin.
# rsync must not pass -n: that flag closes the stream rsync uses for its protocol.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${YETI_DEMO_DIR:-}"
SSH=(ssh -n -o BatchMode=yes -o ConnectTimeout=10)
IF_STALE=0
RUN=()
if [ "${1:-}" = "--if-stale" ]; then
  IF_STALE=1
  shift
fi
if [ "${1:-}" = "--run" ]; then
  shift
  RUN=("$@")
fi

# Resolve the host after flags, so a local run never opens SSH.
if [ -n "${YETI_DEMO_SSH:-}" ]; then
  MODE=ssh
  HOST="$YETI_DEMO_SSH"
else
  PY=$("$SRC/scripts/yeti_runtime_python.sh" core)
  if [ ! -x "$PY" ]; then
    echo "sync_mcp_tree: interpreter missing: ${PY:-unresolved}" >&2
    exit 1
  fi
  TARGET="$(
    SRC="$SRC" "$PY" -c '
import os, sys
sys.path.insert(0, os.path.join(os.environ["SRC"], "mcp-footprinting-agent"))
os.environ.setdefault("FOOTPRINT_MCP_WORKDIR", os.environ["SRC"])
from mcp_footprint.config import load_config
cfg = load_config()
print(cfg.execution.mode)
print(cfg.execution.ssh_host)
'
  )"
  MODE="$(printf '%s\n' "$TARGET" | awk 'NR==1 { print; exit }')"
  HOST="$(printf '%s\n' "$TARGET" | awk 'NR==2 { print; exit }')"
fi
if [ "$MODE" != "ssh" ] || [ -z "$HOST" ]; then
  echo "sync_mcp_tree: execution mode is ${MODE:-local}; this machine runs the job" >&2
  if [ "${#RUN[@]}" -gt 0 ]; then
    echo "sync_mcp_tree: no remote host is configured, so the run was not started" >&2
    exit 1
  fi
  exit 0
fi
if [ -z "$DEST" ]; then
  echo "sync_mcp_tree: execution host is $HOST but YETI_DEMO_DIR is unset" >&2
  exit 1
fi

copy() {
  rsync -a --delete -e "ssh -o BatchMode=yes -o ConnectTimeout=10" \
    --exclude '__pycache__/' --exclude '*.pyc' "$1" "$HOST:$2"
}

write_stamp() {
  local digest="$1"
  "${SSH[@]}" "$HOST" "mkdir -p '$DEST/demo/minimal/logs' && printf '%s\n%s\n%s\n' '$digest' \"\$(date -Iseconds)\" '$SRC' > '$DEST/demo/minimal/logs/mcp_source_stamp'"
}

LOCAL="$(python3 "$SRC/scripts/mcp_tree_digest.py" "$SRC")"
REMOTE=""
if REMOTE="$("${SSH[@]}" "$HOST" "python3 '$DEST/scripts/mcp_tree_digest.py' '$DEST'" 2>/dev/null)"; then
  REMOTE="${REMOTE%%$'\n'*}"
fi
STAMPED=""
if STAMPED="$("${SSH[@]}" "$HOST" "awk 'NR==1 { print; exit }' '$DEST/demo/minimal/logs/mcp_source_stamp'" 2>/dev/null)"; then
  STAMPED="${STAMPED%%$'\n'*}"
fi
if [ "$IF_STALE" = 1 ] && [ -n "$REMOTE" ] && [ "$LOCAL" = "$REMOTE" ]; then
  if [ "$LOCAL" != "$STAMPED" ]; then
    write_stamp "$LOCAL"
  fi
  echo "sync_mcp_tree: remote already matches source_digest=$LOCAL" >&2
else
  echo "sync_mcp_tree: $SRC -> $HOST:$DEST" >&2
  copy "$SRC/mcp-footprinting-agent/mcp_footprint/" "$DEST/mcp-footprinting-agent/mcp_footprint/"
  copy "$SRC/mcp-footprinting-agent/registry/" "$DEST/mcp-footprinting-agent/registry/"
  copy "$SRC/mcp-footprinting-agent/drivers/" "$DEST/mcp-footprinting-agent/drivers/"
  copy "$SRC/mcp-footprinting-agent/data/benchmark_results.json" "$DEST/mcp-footprinting-agent/data/benchmark_results.json"
  copy "$SRC/mcp-footprinting-agent/data/benchmark_catalog.json" "$DEST/mcp-footprinting-agent/data/benchmark_catalog.json"
  copy "$SRC/scripts/run_yeti_mcp.sh" "$DEST/scripts/run_yeti_mcp.sh"
  copy "$SRC/scripts/mcp_tree_digest.py" "$DEST/scripts/mcp_tree_digest.py"
  copy "$SRC/scripts/sync_mcp_tree.sh" "$DEST/scripts/sync_mcp_tree.sh"
  copy "$SRC/demo/minimal/scripts/" "$DEST/demo/minimal/scripts/"
  copy "$SRC/demo/minimal/config/" "$DEST/demo/minimal/config/"
  copy "$SRC/demo/minimal/run_demo.sh" "$DEST/demo/minimal/run_demo.sh"
  copy "$SRC/demo/minimal/run_singlecell.sh" "$DEST/demo/minimal/run_singlecell.sh"

  REMOTE="$("${SSH[@]}" "$HOST" "python3 '$DEST/scripts/mcp_tree_digest.py' '$DEST'")"
  REMOTE="${REMOTE%%$'\n'*}"
  if [ "$LOCAL" != "$REMOTE" ]; then
    echo "sync_mcp_tree: digest mismatch local=$LOCAL remote=$REMOTE" >&2
    exit 1
  fi
  write_stamp "$LOCAL"
  echo "sync_mcp_tree: source_digest=$LOCAL" >&2
fi

if [ "${#RUN[@]}" -gt 0 ]; then
  remote_cmd=$(printf '%q ' "${RUN[@]}")
  "${SSH[@]}" "$HOST" "cd '$DEST' && ${remote_cmd}"
fi
