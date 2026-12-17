"""Operating rules sent on MCP initialize.

The bytes come from ``YETI_RUNTIME.md``. This module does not keep a second copy.
"""

from __future__ import annotations

from .runtime_knowledge import footprint_instructions, hpc_instructions

FOOTPRINT_INSTRUCTIONS = footprint_instructions()
HPC_INSTRUCTIONS = hpc_instructions()
