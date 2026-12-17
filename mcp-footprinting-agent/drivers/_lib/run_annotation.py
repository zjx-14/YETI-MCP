#!/usr/bin/env python3
"""Run the annotation stage for one finished caller directory.

The process exit is 0 whenever a manifest was written, including status
``failed``. That keeps a caller-stage success distinct from an annotation
failure. The composite job reads the manifest and uses exit 3 for the
annotation gate; job health reports that as a partial job, not a caller failure.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import motif_annotation  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--caller", required=True)
    parser.add_argument("--footprint-bed", required=True, type=Path)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    bed = args.footprint_bed
    run_dir = args.run_dir or bed.parent
    result = motif_annotation.produce_annotation(
        run_dir, args.caller, footprint_bed=bed, force=args.force,
    )
    summary = {
        "status": result.get("status"),
        "reason": result.get("reason"),
        "association": result.get("association"),
        "tf_tsv": result.get("tf_tsv"),
        "caller": result.get("caller"),
    }
    sys.stdout.write(json.dumps(summary) + "\n")
    if not result.get("status"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
