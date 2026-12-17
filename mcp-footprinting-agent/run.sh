#!/bin/bash
# Launch the MCP Footprint Advisor server (stdio transport).
#
# The server itself is lightweight — it only orchestrates. Point an MCP client
# (Claude Desktop / Claude Code / Cursor) at this command. Where jobs actually
# run (local vs. HPC over SSH, SLURM vs. detached, apptainer vs. docker) is set
# in config/config.yaml -> execution.
set -euo pipefail
# Compatibility entry. Defaults and the process gate are in run_mcp_server.sh.
exec "$(CDPATH= cd -- "$(dirname "$0")" && pwd)/run_mcp_server.sh" "$@"
