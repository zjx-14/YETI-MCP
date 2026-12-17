#!/bin/bash
# MCP-owned execution entrypoint (T5.1 infrastructure only).
# Deploy to ${MCP_EXECUTION_ROOT}/bin/mcp_execution_entry.sh on each address.
# This script does not call the TFBS benchmark Pipeline.
set -euo pipefail
: "${MCP_PROFILE:?MCP_PROFILE is required}"
: "${MCP_ADDRESS_ID:?MCP_ADDRESS_ID is required}"
: "${MCP_EXECUTION_ROOT:?MCP_EXECUTION_ROOT is required}"
: "${MCP_EXECUTION_CONFIG:?MCP_EXECUTION_CONFIG is required}"
: "${MCP_INPUT_DIR:?MCP_INPUT_DIR is required}"
: "${MCP_OUTPUT_DIR:?MCP_OUTPUT_DIR is required}"
: "${MCP_RUN_DIR:?MCP_RUN_DIR is required}"
printf 'mcp_execution_ready address=%s profile=%s\n' "$MCP_ADDRESS_ID" "$MCP_PROFILE"
