#!/bin/sh
# Launcher for the MCP footprint server.
#
# MCP managers sometimes drop the entry's env block. This script applies
# portable defaults for any FOOTPRINT_MCP_* variable the caller left unset.
# It does not select a host, a scheduler queue, or a container runtime.
#
# Cluster use is explicit: export the variables below, or set
# FOOTPRINT_MCP_ENV_FILE to a file of KEY=VALUE lines (see
# config/site/launcher.local.env.example). Values already in the environment
# win over that file.
#
# FOOTPRINT_MCP_LAUNCHER_EXEC=0 prints the resolved settings and exits
# before starting the server.
#
# Cursor's official runtime is scripts/run_yeti_mcp.sh in the primary
# checkout. This file keeps the portable defaults. When it does start the
# server, it execs python -m mcp_footprint, so authorize_process() runs
# before server.main(). FOOTPRINT_MCP_LAUNCHER_EXEC=0 only prints settings.
set -eu

# Bytecode stays out of the checkout.
export PYTHONDONTWRITEBYTECODE=1

REPO=$(CDPATH= cd -- "$(dirname "$0")" && pwd)

snapshot() {
  name=$1
  eval "_set_${name}=0"
  if eval "[ \"\${${name}+x}\" = x ]"; then
    eval "_set_${name}=1"
    eval "_val_${name}=\${${name}}"
  fi
}

restore() {
  name=$1
  eval "if [ \"\$_set_${name}\" = 1 ]; then ${name}=\$_val_${name}; export ${name}; fi"
}

for _key in FOOTPRINT_MCP_CONFIG FOOTPRINT_MCP_MODE FOOTPRINT_MCP_SSH_HOST \
    FOOTPRINT_MCP_EXECUTOR_ID \
    FOOTPRINT_MCP_SCHEDULER FOOTPRINT_MCP_CONTAINER_RUNTIME FOOTPRINT_MCP_RUNS_ROOT \
    FOOTPRINT_MCP_WORKDIR; do
  snapshot "$_key"
done

if [ -n "${FOOTPRINT_MCP_ENV_FILE:-}" ]; then
  if [ ! -f "$FOOTPRINT_MCP_ENV_FILE" ]; then
    echo "FOOTPRINT_MCP_ENV_FILE does not exist: $FOOTPRINT_MCP_ENV_FILE" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$FOOTPRINT_MCP_ENV_FILE"
  set +a
  for _key in FOOTPRINT_MCP_CONFIG FOOTPRINT_MCP_MODE FOOTPRINT_MCP_SSH_HOST \
      FOOTPRINT_MCP_EXECUTOR_ID \
      FOOTPRINT_MCP_SCHEDULER FOOTPRINT_MCP_CONTAINER_RUNTIME FOOTPRINT_MCP_RUNS_ROOT \
      FOOTPRINT_MCP_WORKDIR; do
    restore "$_key"
  done
fi

PYTHONPATH="$REPO"
FOOTPRINT_MCP_CONFIG="${FOOTPRINT_MCP_CONFIG:-$REPO/config/site/workstation.example.yaml}"
FOOTPRINT_MCP_MODE="${FOOTPRINT_MCP_MODE:-local}"
FOOTPRINT_MCP_SCHEDULER="${FOOTPRINT_MCP_SCHEDULER:-none}"
FOOTPRINT_MCP_RUNS_ROOT="${FOOTPRINT_MCP_RUNS_ROOT:-}"
FOOTPRINT_MCP_WORKDIR="${FOOTPRINT_MCP_WORKDIR:-$REPO}"

case "$FOOTPRINT_MCP_MODE" in
  local|ssh) ;;
  *)
    echo "FOOTPRINT_MCP_MODE must be local or ssh (got: $FOOTPRINT_MCP_MODE)" >&2
    exit 1
    ;;
esac
case "$FOOTPRINT_MCP_SCHEDULER" in
  none|local|slurm) ;;
  *)
    echo "FOOTPRINT_MCP_SCHEDULER must be none, local, or slurm (got: $FOOTPRINT_MCP_SCHEDULER)" >&2
    exit 1
    ;;
esac
if [ "$FOOTPRINT_MCP_MODE" = "ssh" ] && [ -z "${FOOTPRINT_MCP_EXECUTOR_ID:-}" ] && [ -z "${FOOTPRINT_MCP_SSH_HOST:-}" ]; then
  echo "FOOTPRINT_MCP_MODE=ssh requires FOOTPRINT_MCP_EXECUTOR_ID. Remote execution is delegated to yeti-hpc-slurm. FOOTPRINT_MCP_SSH_HOST is accepted only as a legacy executor id." >&2
  exit 1
fi
if [ "$FOOTPRINT_MCP_MODE" = "local" ] && [ -n "${FOOTPRINT_MCP_SSH_HOST:-}" ]; then
  echo "FOOTPRINT_MCP_MODE=local cannot be combined with FOOTPRINT_MCP_SSH_HOST. Unset the host, or set FOOTPRINT_MCP_MODE=ssh." >&2
  exit 1
fi
if [ ! -f "$FOOTPRINT_MCP_CONFIG" ]; then
  echo "FOOTPRINT_MCP_CONFIG does not exist: $FOOTPRINT_MCP_CONFIG" >&2
  exit 1
fi

export PYTHONPATH FOOTPRINT_MCP_CONFIG FOOTPRINT_MCP_MODE FOOTPRINT_MCP_SCHEDULER \
  FOOTPRINT_MCP_RUNS_ROOT FOOTPRINT_MCP_WORKDIR
if [ -n "${FOOTPRINT_MCP_SSH_HOST:-}" ]; then
  export FOOTPRINT_MCP_SSH_HOST
fi
if [ -n "${FOOTPRINT_MCP_EXECUTOR_ID:-}" ]; then
  export FOOTPRINT_MCP_EXECUTOR_ID
fi
if [ -n "${FOOTPRINT_MCP_CONTAINER_RUNTIME:-}" ]; then
  export FOOTPRINT_MCP_CONTAINER_RUNTIME
fi

if [ "${FOOTPRINT_MCP_LAUNCHER_EXEC:-1}" = "0" ]; then
  printf 'MODE=%s\nSCHEDULER=%s\nSSH_HOST=%s\nEXECUTOR_ID=%s\nRUNTIME=%s\nRUNS_ROOT=%s\nCONFIG=%s\nWORKDIR=%s\n' \
    "$FOOTPRINT_MCP_MODE" "$FOOTPRINT_MCP_SCHEDULER" "${FOOTPRINT_MCP_SSH_HOST:-}" \
    "${FOOTPRINT_MCP_EXECUTOR_ID:-}" \
    "${FOOTPRINT_MCP_CONTAINER_RUNTIME:-}" "$FOOTPRINT_MCP_RUNS_ROOT" \
    "$FOOTPRINT_MCP_CONFIG" "$FOOTPRINT_MCP_WORKDIR"
  exit 0
fi

ROOT=$(CDPATH= cd -- "$REPO/.." && pwd)
PY=$("$ROOT/scripts/yeti_runtime_python.sh" core)
if [ ! -x "$PY" ]; then
  echo "yeti-mcp: interpreter missing: ${PY:-unresolved}" >&2
  exit 1
fi

# authorize_process() accepts only the integration checkout as cwd.
cd "$ROOT"
exec "$PY" -m mcp_footprint
