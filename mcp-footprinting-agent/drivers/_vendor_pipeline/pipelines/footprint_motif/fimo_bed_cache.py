"""Persistent coordinate-sorted FIMO BED cache (build once, reuse across runs)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from pipelines.footprint_motif.interval_intersect import write_sorted_bed6

_CACHE_DIR = "_sorted_bed_cache"


def _motif_tf_module():
    mt_dir = Path(__file__).resolve().parents[1] / "trace" / "in_container"
    if str(mt_dir) not in sys.path:
        sys.path.insert(0, str(mt_dir))
    import motif_tf as mf  # type: ignore

    return mf


def cache_dir(fimo_root: Path) -> Path:
    return fimo_root / _CACHE_DIR


def sorted_bed_path(fimo_root: Path, tf: str) -> Path:
    safe = tf.replace("::", "_").replace("/", "_")
    return cache_dir(fimo_root) / f"{safe}.coords_sorted.bed6"


def manifest_path(fimo_root: Path, tf: str) -> Path:
    safe = tf.replace("::", "_").replace("/", "_")
    return cache_dir(fimo_root) / f"{safe}.manifest.json"


def _fimo_sources(fimo_root: Path, tf: str, motif_transfac: Path) -> List[Path]:
    mf = _motif_tf_module()
    motif_id = mf._resolve_jaspar_motif_id(tf, motif_transfac, fimo_root=str(fimo_root))
    tsvs = mf._collect_fimo_tsvs(str(fimo_root), tf, motif_id)
    return [Path(p) for p in tsvs]


def _source_fingerprint(paths: List[Path]) -> List[dict]:
    out: List[dict] = []
    for p in paths:
        st = p.stat()
        out.append(
            {
                "path": str(p.resolve()),
                "mtime_ns": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
                "size": st.st_size,
            }
        )
    out.sort(key=lambda x: x["path"])
    return out


def cache_is_fresh(fimo_root: Path, tf: str, motif_transfac: Path) -> bool:
    bed = sorted_bed_path(fimo_root, tf)
    man = manifest_path(fimo_root, tf)
    if not bed.is_file() or not man.is_file() or bed.stat().st_size == 0:
        return False
    try:
        meta = json.loads(man.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    try:
        current = _source_fingerprint(_fimo_sources(fimo_root, tf, motif_transfac))
    except FileNotFoundError:
        return False
    return meta.get("sources") == current


def build_sorted_fimo_cache(
    *,
    fimo_root: Path,
    tf: str,
    motif_transfac: Path,
    fp_chroms: Optional[Set[str]] = None,
    fimo_top: int = 0,
    force: bool = False,
) -> Tuple[Path, dict]:
    """
    Build or reuse coordinate-sorted FIMO BED6 for ``tf``.

    ``fimo_top=0`` keeps all hits (no score truncation).
    Returns ``(bed_path, stats)`` with timing fields.
    """
    fimo_root = fimo_root.resolve()
    bed_out = sorted_bed_path(fimo_root, tf)
    man_out = manifest_path(fimo_root, tf)

    if not force and cache_is_fresh(fimo_root, tf, motif_transfac):
        try:
            meta = json.loads(man_out.read_text(encoding="utf-8"))
            n_lines = int(
                meta.get("n_sorted_written")
                or meta.get("n_after_chrom_filter")
                or 0
            )
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            n_lines = 0
        if n_lines <= 0:
            n_lines = sum(1 for _ in bed_out.open(encoding="utf-8", errors="replace"))
        return bed_out, {
            "cache_hit": True,
            "bed_path": str(bed_out),
            "n_lines": n_lines,
            "bytes": bed_out.stat().st_size,
            "build_sec": 0.0,
        }

    mf = _motif_tf_module()
    t0 = time.perf_counter()
    sources = _fimo_sources(fimo_root, tf, motif_transfac)
    motif_id = mf._resolve_jaspar_motif_id(tf, motif_transfac, fimo_root=str(fimo_root))
    tsvs = [str(p) for p in sources]

    tmp_bed = cache_dir(fimo_root) / f".{tf}.building.bed6"
    cache_dir(fimo_root).mkdir(parents=True, exist_ok=True)
    mf._merge_fimo_tsvs_to_bed6(tsvs, str(tmp_bed), allowed_motif_ac=None)
    n_merge = mf._count_nonempty_bed_like_lines(str(tmp_bed))

    if fp_chroms is not None:
        n_kept, n_drop = mf._filter_bed6_by_peak_chroms(str(tmp_bed), fp_chroms)
    else:
        n_kept, n_drop = n_merge, 0

    if fimo_top > 0:
        n_kept, _before = mf._bed6_truncate_top_by_score(str(tmp_bed), fimo_top)

    with tmp_bed.open(encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    n_sorted = write_sorted_bed6(bed_out, lines)
    try:
        tmp_bed.unlink()
    except FileNotFoundError:
        pass

    manifest = {
        "tf": tf,
        "motif_id": motif_id,
        "fimo_top": fimo_top,
        "sources": _source_fingerprint(sources),
        "n_merged": n_merge,
        "n_after_chrom_filter": n_kept,
        "n_sorted_written": n_sorted,
        "n_chrom_dropped": n_drop,
        "built_at": time.time(),
    }
    man_out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    build_sec = time.perf_counter() - t0
    return bed_out, {
        "cache_hit": False,
        "bed_path": str(bed_out),
        "n_lines": n_sorted,
        "build_sec": round(build_sec, 4),
        **{k: v for k, v in manifest.items() if k != "sources"},
    }
