#!/usr/bin/env python3
"""Write a cell-line TF list: ChIP BED column 4 intersect motif names.

Output is a text file under the reference cache. It is not TRACE/tf_list.txt.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

_MOTIF_LINE = re.compile(r"^MOTIF\s+(\S+)(?:\s+(\S+))?")


def motif_name_index(
    motif_db: str | Path | None = None,
    fimo_root: str | Path | None = None,
) -> dict[str, str]:
    index: dict[str, str] = {}
    root = Path(fimo_root) if fimo_root else None
    if root and root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and child.name and not child.name.startswith("."):
                index.setdefault(child.name.upper(), child.name)
    meme = Path(motif_db) if motif_db else None
    if meme and meme.is_file():
        for line in meme.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _MOTIF_LINE.match(line.strip())
            if not match:
                continue
            name = match.group(2) or match.group(1)
            index.setdefault(name.upper(), name)
    return index


def tfs_from_chip_and_motif(
    chip_bed: str | Path,
    motif_db: str | Path | None = None,
    fimo_root: str | Path | None = None,
) -> list[str]:
    index = motif_name_index(motif_db, fimo_root)
    if not index:
        return []
    kept: list[str] = []
    seen: set[str] = set()
    path = Path(chip_bed)
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4 or not parts[3].strip():
                continue
            raw = parts[3].strip()
            for cand in (raw, raw.split("_")[0], raw.split("-")[0]):
                key = cand.upper()
                if key in index and key not in seen:
                    seen.add(key)
                    kept.append(index[key])
                    break
    return sorted(kept, key=str.upper)


def write_tf_list(path: str | Path, names: list[str], *, cell_line: str = "") -> None:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    label = cell_line or "cell line"
    body = [
        f"# {label} TFs: ChIP BED column 4 intersect motif names (MEME and/or FIMO directories).",
        "# Not the TRACE annotate list.",
        *names,
        "",
    ]
    dest.write_text("\n".join(body), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chip-bed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--motif-db", type=Path, default=None)
    parser.add_argument("--fimo-root", type=Path, default=None)
    parser.add_argument("--cell-line", default="")
    args = parser.parse_args()
    names = tfs_from_chip_and_motif(args.chip_bed, args.motif_db, args.fimo_root)
    if not names:
        raise SystemExit("no TFs in both the ChIP BED and the motif set")
    write_tf_list(args.out, names, cell_line=args.cell_line)
    print(f"[tf-list] {len(names)} TFs -> {args.out}")


if __name__ == "__main__":
    main()
