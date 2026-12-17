#!/usr/bin/env python3
"""Verify tool_trace for each peer demo path (two bulk strategies + four single-cell)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PEERS: tuple[tuple[str, Path, int], ...] = (
    ("bulk_motif_agnostic", ROOT / "logs/run_bulk_motif_agnostic_tool_trace.json", 8),
    ("bulk_motif_informed", ROOT / "logs/run_bulk_motif_informed_tool_trace.json", 8),
    (
        "scatac_motif_agnostic",
        ROOT / "logs/run_singlecell_scatac_motif_agnostic_tool_trace.json",
        8,
    ),
    (
        "scatac_motif_informed",
        ROOT / "logs/run_singlecell_scatac_motif_informed_tool_trace.json",
        8,
    ),
    (
        "bmmc_motif_agnostic",
        ROOT / "logs/run_singlecell_bmmc_motif_agnostic_tool_trace.json",
        10,
    ),
    (
        "bmmc_motif_informed",
        ROOT / "logs/run_singlecell_bmmc_motif_informed_tool_trace.json",
        10,
    ),
)


def main() -> int:
    errors: list[str] = []
    for label, path, min_steps in PEERS:
        if not path.is_file():
            errors.append(f"{label}: missing {path}")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        trace = data.get("tool_trace") or []
        if len(trace) < min_steps:
            errors.append(f"{label}: {len(trace)} steps (<{min_steps})")
        elif any("seconds" not in row for row in trace):
            errors.append(f"{label}: tool_trace row missing seconds")
        else:
            print(f"{label}: {len(trace)} steps ok")
    if errors:
        for item in errors:
            print(item, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())