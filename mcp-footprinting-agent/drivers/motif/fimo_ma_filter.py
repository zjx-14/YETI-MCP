#!/usr/bin/env python3
"""ChIP MA allowlist filtering for FIMO trees (motif + MPBS parity)."""

from __future__ import annotations

import sys
from pathlib import Path


def load_motif_accessions(path: Path | None) -> set[str] | None:
    if path is None or not path.is_file():
        return None
    allow: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip().split("#", 1)[0].strip()
        if s and not s.lower().startswith("accession"):
            allow.add(s.upper())
    return allow or None


def tf_dir(fimo_root: Path, tf: str) -> Path | None:
    direct = fimo_root / tf
    if direct.is_dir():
        return direct
    matches = [p for p in fimo_root.iterdir() if p.is_dir() and p.name.upper() == tf.upper()]
    return matches[0] if matches else None


def tf_has_allowed_fimo(fimo_root: Path, tf: str, allow_ma: set[str] | None) -> bool:
    td = tf_dir(fimo_root, tf)
    if td is None:
        return False
    paths = list(td.glob("*/fimo.tsv")) + list(td.glob("*/fimo.tsv.gz"))
    if allow_ma:
        paths = [p for p in paths if p.parent.name.upper() in allow_ma]
    if paths:
        return True
    if (td / "fimo.tsv").is_file() or (td / "fimo.tsv.gz").is_file():
        return not allow_ma or td.name.upper() in allow_ma
    return False


def filter_tfs_by_motif_accessions(
    fimo_root: Path, tfs: list[str], allow_ma: set[str] | None
) -> list[str]:
    if not allow_ma:
        return tfs
    kept = [tf for tf in tfs if tf_has_allowed_fimo(fimo_root, tf, allow_ma)]
    if len(kept) < len(tfs):
        print(
            f"[motif] MA allowlist: {len(kept)}/{len(tfs)} TFs with ≥1 allowed FIMO subdir",
            file=sys.stderr,
        )
    return kept
