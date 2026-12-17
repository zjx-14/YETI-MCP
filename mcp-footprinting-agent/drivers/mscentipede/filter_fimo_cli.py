#!/usr/bin/env python3
"""CLI over peaks_filter.filter_fimo_to_peaks (pipeline module, unchanged)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from peaks_filter import filter_fimo_to_peaks


def main() -> int:
    p = argparse.ArgumentParser(description="Restrict FIMO rows to accessible peaks")
    p.add_argument("--fimo", required=True, type=Path)
    p.add_argument("--peaks", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--motif-id", default=None)
    args = p.parse_args()
    n = filter_fimo_to_peaks(
        args.fimo, args.peaks, args.out, motif_id=args.motif_id or None
    )
    print(f"[mscentipede-fimo] {n} rows in peaks -> {args.out}")
    if n <= 0:
        print("No FIMO sites overlap peaks", file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
