#!/usr/bin/env bash
# Resolve the Python executable inside Apptainer caller images.
#
# Ubuntu 22.04 Hub images (biotools, access-atac, …) usually expose python3.
# Legacy RGT / mltools stacks (hint.sif, mltools.sif) often ship only /usr/bin/python
# -> python3.7 with no python3 name — benchmark/pipeline uses "python" there.
#
# Usage (after set -euo pipefail):
#   source "$HERE/../_lib/py.sh"
#   MCP_PY="$(_mcp_py)" || exit 3
#   "$MCP_PY" script.py ...

_mcp_py() {
  if command -v python3 >/dev/null 2>&1; then
    echo python3
  elif command -v python >/dev/null 2>&1; then
    echo python
  else
    echo "[mcp] ERROR: neither python3 nor python on PATH" >&2
    return 1
  fi
}
