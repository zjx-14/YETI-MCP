#!/usr/bin/env python3
"""Convert JSON config to YAML for snakemake --configfile.
Copied VERBATIM from the validated HPC pipeline (pipelines/tobias/json_to_yaml.py).
Runs inside the TOBIAS SIF (conda env `bio`, which has PyYAML)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml


def main() -> None:
    if len(sys.argv) != 3:
        print("Usage: json_to_yaml.py <input.json> <output.yaml>", file=sys.stderr)
        sys.exit(2)
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out = Path(sys.argv[2])
    with open(out, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)


if __name__ == "__main__":
    main()
