#!/usr/bin/env python3
"""Install merged TF ChIP BED from Zenodo 23060054 staging into chip_gt/."""
from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path


def install_bed(*, staged_bed: Path, output: Path, force: bool) -> dict:
    if not staged_bed.is_file():
        raise RuntimeError(f"staged bed missing: {staged_bed}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and not force:
        return {"status": "present", "path": str(output)}
    tmp = output.with_suffix(".bed.tmp")
    shutil.copy2(staged_bed, tmp)
    os.replace(tmp, output)
    return {"status": "installed", "path": str(output), "source": str(staged_bed.resolve())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install")
    p.add_argument("--staged-bed", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--force", action="store_true")
    args = parser.parse_args()
    result = install_bed(staged_bed=args.staged_bed, output=args.output, force=args.force)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
