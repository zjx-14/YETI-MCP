"""Thin MCP client for YETI footprint + hpc-slurm servers."""

from .client import McpClient, McpClientError, ToolInfo
from .payload import parse_tool_result

__all__ = [
    "McpClient",
    "McpClientError",
    "ToolInfo",
    "parse_tool_result",
]

__version__ = "0.1.0"
