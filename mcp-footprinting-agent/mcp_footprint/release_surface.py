"""Default tool surface for a Clean release tree.

The filter runs only when ``RELEASE.json`` is in the tree root. Benchmark
execution, evaluation, and figure tools stay registered: they are product
workflows. ``YETI_TOOL_SURFACE=all`` also registers the obsolete names below.
"""

from __future__ import annotations

import os
from pathlib import Path

# Names that are not product tools. ``render_figure_script`` has no
# implementation; tests assert the server does not provide it.
HIDDEN_FROM_RELEASE = frozenset({
    "render_figure_script",
})


def apply_release_surface(mcp, root: Path | None = None) -> None:
    root = Path(__file__).resolve().parents[2] if root is None else Path(root)
    if not (root / "RELEASE.json").is_file():
        return
    if os.environ.get("YETI_TOOL_SURFACE", "release") == "all":
        return
    for name in sorted(HIDDEN_FROM_RELEASE):
        try:
            mcp.remove_tool(name)
        except Exception:
            continue
