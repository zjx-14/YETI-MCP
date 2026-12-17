#!/bin/sh
# Ensure this checkout's runtime environments.
#
# If runtime/bin/uv is missing, scripts/yeti_runtime_python.sh downloads the
# pinned uv from release/uv-pin.txt, checks the tarball, and then installs
# CPython 3.12.13 plus the selected lock. An existing runtime/bin/uv is kept.
# The default command installs the core environment used by both MCP servers.
# --host-bio adds optional local pysam. This tree has no development environment.
# A valid environment is reused. This does not create a package .venv and
# does not start MCP.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
CORE=$("$ROOT/scripts/yeti_runtime_python.sh" core --install) || exit 1
echo "setup_mcp_venv: core=$CORE" >&2
for arg in "$@"; do
  case "$arg" in
    --dev)
      echo "setup_mcp_venv: this tree has no development environment" >&2
      exit 1
      ;;
    --host-bio)
      BIO=$("$ROOT/scripts/yeti_runtime_python.sh" host-bio --install) || exit 1
      echo "setup_mcp_venv: host-bio=$BIO" >&2
      ;;
    *)
      echo "setup_mcp_venv: unknown option $arg (expected --host-bio)" >&2
      exit 1
      ;;
  esac
done
echo "setup_mcp_venv: next: scripts/run_yeti_mcp.sh --check" >&2
