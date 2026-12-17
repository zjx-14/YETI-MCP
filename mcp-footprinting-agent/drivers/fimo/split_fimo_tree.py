#!/usr/bin/env python3
"""Split one genome-wide FIMO table into <root>/<TF>/<accession>/fimo.tsv."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

_MOTIF = re.compile(r"^MOTIF\s+(\S+)(?:\s+(\S+))?")
_BAD = re.compile(r"[^A-Za-z0-9._+-]")


def motif_names(meme: Path) -> dict[str, str]:
    """Map motif id -> TF name from MEME ``MOTIF <id> <name>`` lines."""
    names: dict[str, str] = {}
    for line in meme.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _MOTIF.match(line.strip())
        if not match:
            continue
        motif_id, alt = match.group(1), match.group(2)
        names[motif_id] = alt or motif_id
    return names


def _safe(token: str) -> str:
    cleaned = _BAD.sub("_", token.strip())
    return cleaned or "motif"


def split_fimo(fimo_tsv: Path, meme: Path, root: Path) -> int:
    names = motif_names(meme)
    handles: dict[str, object] = {}
    written = 0
    try:
        with fimo_tsv.open(encoding="utf-8", errors="replace") as fh:
            header = ""
            columns: list[str] = []
            id_col = alt_col = -1
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                if not columns:
                    columns = stripped.lstrip("#").strip().split("\t")
                    lowered = [c.strip().lower() for c in columns]
                    if "motif_id" not in lowered:
                        if stripped.startswith("#"):
                            continue
                        raise SystemExit("fimo.tsv has no motif_id column")
                    id_col = lowered.index("motif_id")
                    alt_col = lowered.index("motif_alt_id") if "motif_alt_id" in lowered else -1
                    header = "\t".join(c.strip() for c in columns) + "\n"
                    continue
                if stripped.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) <= id_col:
                    continue
                motif_id = parts[id_col].strip()
                if not motif_id:
                    continue
                alt = parts[alt_col].strip() if alt_col >= 0 and len(parts) > alt_col else ""
                tf = alt if alt and alt != motif_id else names.get(motif_id, motif_id)
                key = f"{_safe(tf)}/{_safe(motif_id)}"
                handle = handles.get(key)
                if handle is None:
                    dest = root / key
                    dest.mkdir(parents=True, exist_ok=True)
                    handle = (dest / "fimo.tsv").open("w", encoding="utf-8")
                    handle.write(header if header.endswith("\n") else header + "\n")
                    handles[key] = handle
                handle.write(line if line.endswith("\n") else line + "\n")
                written += 1
    finally:
        for handle in handles.values():
            handle.close()
    return written


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fimo-tsv", type=Path, required=True)
    parser.add_argument("--motif-db", type=Path, required=True)
    parser.add_argument("--fimo-root", type=Path, required=True)
    args = parser.parse_args()
    args.fimo_root.mkdir(parents=True, exist_ok=True)
    n = split_fimo(args.fimo_tsv, args.motif_db, args.fimo_root)
    print(f"[fimo] wrote {n} hits under {args.fimo_root}")


if __name__ == "__main__":
    main()
