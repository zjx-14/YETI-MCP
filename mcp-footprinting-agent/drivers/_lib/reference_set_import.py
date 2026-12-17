#!/usr/bin/env python3
"""Link Zenodo per-TF *.bound.tsv into evaluate motif_region_bound cache layout."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path


def _read_tf_lines(path: Path) -> list[str]:
    names: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.split("#", 1)[0].strip()
        if text:
            names.append(text)
    return names


def _path_fingerprint(path: Path) -> str:
    p = path.resolve()
    if not p.exists():
        return f"{p}:missing"
    st = p.stat()
    return f"{p}:{st.st_mtime_ns}:{st.st_size}"


def _tf_list_digest(tf_list: Path) -> str:
    names = sorted(_read_tf_lines(tf_list))
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:16]


def cache_key(chip_bed: Path, fimo_root: Path, tf_list: Path) -> str:
    raw = "|".join(
        [_path_fingerprint(chip_bed), _path_fingerprint(fimo_root), _tf_list_digest(tf_list)]
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _link_or_copy(src: Path, dst: Path, force: bool) -> None:
    if dst.exists():
        if not force:
            return
        dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def link_bound_cache(
    *,
    per_tf_dir: Path,
    cache_root: Path,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    force: bool,
) -> dict:
    if not per_tf_dir.is_dir():
        raise RuntimeError(f"per-TF staging dir missing: {per_tf_dir}")
    for path in (chip_bed, fimo_root, tf_list):
        if not path.is_file() and not path.is_dir():
            raise RuntimeError(f"missing input: {path}")
    key = cache_key(chip_bed, fimo_root, tf_list)
    key_dir = cache_root / "cache" / "motif_region_bound" / key
    linked = 0
    missing: list[str] = []
    for tf in _read_tf_lines(tf_list):
        safe = tf.replace("/", "_").replace("\\", "_")
        src = per_tf_dir / f"{safe}.bound.tsv"
        if not src.is_file():
            missing.append(tf)
            continue
        dst = key_dir / f"{safe}.bound.tsv"
        _link_or_copy(src, dst, force)
        linked += 1
    if missing:
        raise RuntimeError(f"missing bound.tsv for TFs: {', '.join(missing[:20])}"
                           + ("..." if len(missing) > 20 else ""))
    meta = {
        "cache_version": 1,
        "cache_key": key,
        "chip_bed": str(chip_bed.resolve()),
        "fimo_root": str(fimo_root.resolve()),
        "tf_list": str(tf_list.resolve()),
        "tf_list_digest": _tf_list_digest(tf_list),
        "imported_from": "zenodo_reference_set",
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    key_dir.mkdir(parents=True, exist_ok=True)
    (key_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return {"status": "linked", "cache_key": key, "key_dir": str(key_dir), "n_linked": linked}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    link = sub.add_parser("link")
    link.add_argument("--per-tf-dir", type=Path, required=True)
    link.add_argument("--cache-root", type=Path, required=True)
    link.add_argument("--chip-bed", type=Path, required=True)
    link.add_argument("--fimo-root", type=Path, required=True)
    link.add_argument("--tf-list", type=Path, required=True)
    link.add_argument("--force", action="store_true")
    args = parser.parse_args()
    result = link_bound_cache(
        per_tf_dir=args.per_tf_dir,
        cache_root=args.cache_root,
        chip_bed=args.chip_bed,
        fimo_root=args.fimo_root,
        tf_list=args.tf_list,
        force=args.force,
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
