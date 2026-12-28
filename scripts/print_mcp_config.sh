#!/bin/sh
# Print an MCP registration for this checkout.
#
# stdout is the registration. Diagnostics stay on stderr.
# This does not write a client settings file and does not start a server.
#
# --format mcpServers   JSON used by clients that store servers under mcpServers
# --format servers      JSON used by clients that store servers under servers
# --format fields       one block per server, for a client form or for a model
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
SITE="$ROOT/mcp-footprinting-agent/config/site/workstation.example.yaml"
CLUSTER=0
SSH_HOST=""
PARTITION=""
SITE_SET=0
FORMAT="mcpServers"

reject() {
  echo "print_mcp_config: $*" >&2
  exit 1
}

usage() {
  echo "usage: scripts/print_mcp_config.sh [--format mcpServers|servers|fields]" >&2
  echo "       scripts/print_mcp_config.sh --cluster --ssh-host HOST --partition PARTITION [--site FILE] [--format mcpServers|servers|fields]" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --cluster)
      CLUSTER=1
      shift
      ;;
    --ssh-host)
      [ $# -ge 2 ] || reject "--ssh-host needs a value"
      SSH_HOST=$2
      shift 2
      ;;
    --partition)
      [ $# -ge 2 ] || reject "--partition needs a value"
      PARTITION=$2
      shift 2
      ;;
    --site)
      [ $# -ge 2 ] || reject "--site needs a value"
      SITE=$2
      SITE_SET=1
      shift 2
      ;;
    --format)
      [ $# -ge 2 ] || reject "--format needs a value"
      FORMAT=$2
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage
      reject "unknown option $1"
      ;;
  esac
done

case "$FORMAT" in
  mcpServers|servers|fields) ;;
  *)
    usage
    reject "format must be mcpServers, servers, or fields"
    ;;
esac

if [ "$CLUSTER" = 1 ]; then
  [ -n "$SSH_HOST" ] || reject "cluster registration needs --ssh-host"
  [ -n "$PARTITION" ] || reject "cluster registration needs --partition"
  if [ "$SITE_SET" = 0 ]; then
    SITE="$ROOT/mcp-footprinting-agent/config/site/hpc.example.yaml"
    echo "print_mcp_config: using $SITE; copy and edit that example before a real cluster run" >&2
  fi
else
  [ -z "$SSH_HOST" ] || reject "--ssh-host is only used with --cluster"
  [ -z "$PARTITION" ] || reject "--partition is only used with --cluster"
fi

case "$SITE" in
  /*) ;;
  *) SITE="$ROOT/$SITE" ;;
esac
[ -f "$SITE" ] || reject "site file does not exist: $SITE"

FOOTPRINT_CMD="$ROOT/scripts/run_yeti_mcp.sh"
HPC_CMD="$ROOT/scripts/run_yeti_hpc_mcp.sh"
[ -f "$FOOTPRINT_CMD" ] || reject "missing $FOOTPRINT_CMD"
[ -f "$HPC_CMD" ] || reject "missing $HPC_CMD"

PY=""
if PY_CAND=$("$ROOT/scripts/yeti_runtime_python.sh" core 2>/dev/null) && [ -x "$PY_CAND" ]; then
  PY=$PY_CAND
elif command -v python3 >/dev/null 2>&1; then
  PY=$(command -v python3)
else
  reject "python is missing; run scripts/setup_mcp_venv.sh first"
fi

if [ "$CLUSTER" = 1 ]; then
  MODE=ssh
  SCHEDULER=slurm
  TRANSPORT=ssh
else
  MODE=local
  SCHEDULER=none
  TRANSPORT=local
fi

"$PY" - "$FORMAT" "$SITE" "$FOOTPRINT_CMD" "$HPC_CMD" "$MODE" "$SCHEDULER" "$TRANSPORT" "$SSH_HOST" "$PARTITION" <<'PY'
import json
import sys

(
    fmt,
    site,
    footprint_cmd,
    hpc_cmd,
    mode,
    scheduler,
    transport,
    ssh_host,
    partition,
) = sys.argv[1:]

foot_env = {
    "FOOTPRINT_MCP_TOOLSET_REV": "55-20261203b",
    "FOOTPRINT_MCP_CONFIG": site,
    "FOOTPRINT_MCP_MODE": mode,
    "FOOTPRINT_MCP_SCHEDULER": scheduler,
}
hpc_env = {
    "HPC_MCP_TOOLSET_REV": "10-20261202b",
    "HPC_TRANSPORT": transport,
    "HPC_SCHEDULER": scheduler,
}
if transport == "ssh":
    hpc_env["HPC_SSH_HOST"] = ssh_host
    hpc_env["HPC_SLURM_PARTITION"] = partition

servers = {
    "yeti-hpc-slurm": {
        "command": hpc_cmd,
        "args": [],
        "env": hpc_env,
    },
    "yeti-footprint": {
        "command": footprint_cmd,
        "args": [],
        "env": foot_env,
    },
}

if fmt == "fields":
    for name, spec in servers.items():
        sys.stdout.write(f"server: {name}\n")
        sys.stdout.write("transport: stdio\n")
        sys.stdout.write(f"command: {spec['command']}\n")
        sys.stdout.write("args:\n")
        sys.stdout.write("env:\n")
        for key, value in spec["env"].items():
            sys.stdout.write(f"  {key}={value}\n")
        sys.stdout.write("\n")
    raise SystemExit(0)

if fmt == "servers":
    doc = {
        "servers": {
            name: {"type": "stdio", **spec} for name, spec in servers.items()
        }
    }
else:
    doc = {"mcpServers": servers}

json.dump(doc, sys.stdout, indent=2)
sys.stdout.write("\n")
PY
