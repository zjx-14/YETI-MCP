#!/usr/bin/env python3
"""Validate and publish PRINT, seq2PRINT, and FiNeMo outputs from one scPrinter run."""
import argparse
import json
import shutil
from pathlib import Path


def rows(path: Path) -> int:
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open() as handle:
        return sum(bool(line.strip()) and not line.startswith(("#", "track", "browser"))
                   for line in handle)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", type=Path, required=True)
    args = parser.parse_args()
    outputs = {mode: args.outdir / f"footprints.{mode}.bed"
               for mode in ("print", "seq2print", "finemo")}
    counts = {mode: rows(path) for mode, path in outputs.items()}
    shutil.copyfile(outputs["seq2print"], args.outdir / "footprints.bed")
    summary = {"status": "complete", "canonical": "seq2print",
               "outputs": {mode: {"path": str(outputs[mode]), "n_footprints": counts[mode]}
                           for mode in outputs}}
    (args.outdir / "scprinter_outputs.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
