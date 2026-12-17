#!/usr/bin/env python3
"""Convert scPrinter Step 4.8 FiNeMo BED6 to a deduplicated scored BED5."""
import argparse
import json
from pathlib import Path


def convert(source: Path, target: Path) -> int:
    best = {}
    with source.open(encoding="utf-8", errors="replace") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 5:
                raise ValueError(f"{source}:{line_no}: expected FiNeMo BED5+")
            chrom, start, end = fields[0], int(fields[1]), int(fields[2])
            score = float(fields[4])
            if start < 0 or end <= start or score <= 0:
                continue
            key = chrom, start, end
            if key not in best or score > best[key][1]:
                best[key] = (fields[3] or ".", score)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w") as handle:
        for (chrom, start, end), (name, score) in sorted(best.items()):
            handle.write(f"{chrom}\t{start}\t{end}\t{name}\t{score:.6g}\n")
    return len(best)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("--sample", required=True)
    args = parser.parse_args()
    source = args.outdir / "seq2print" / "step4_8" / f"{args.sample}.finemo_hits.bed"
    if not source.is_file() or source.stat().st_size == 0:
        raise FileNotFoundError(f"missing Step 4.8 FiNeMo hits: {source}")
    target = args.outdir / "footprints.finemo.bed"
    count = convert(source, target)
    if count == 0:
        raise RuntimeError("FiNeMo produced no positive genomic hits")
    marker = args.outdir / "scprinter_finemo_summary.json"
    marker.write_text(json.dumps({"source": str(source), "output": str(target),
                                  "n_footprints": count}, indent=2) + "\n")
    print(f"[scprinter-finemo] {count} footprints -> {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

