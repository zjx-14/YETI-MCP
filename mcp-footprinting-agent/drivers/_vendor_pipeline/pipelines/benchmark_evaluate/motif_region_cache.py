"""Build once, reuse: per-TF FIMO scan regions + ChIP-bound flags for motif AUPRC."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pipelines.benchmark_evaluate.evaluate import (
    MotifHit,
    _motif_overlaps_chip,
    load_chip_index,
    load_fimo_hits,
    merge_intervals,
)
from pipelines.benchmark_evaluate.gt_cache import (
    _meta_matches,
    _tf_list_digest,
    cache_key,
)

logger = logging.getLogger(__name__)

CACHE_VERSION = 1


@dataclass(frozen=True)
class CachedMotifRegion:
    chrom: str
    start: int
    end: int
    bound: bool


def motif_region_cache_dir(cache_root: Path) -> Path:
    """Primary motif-region cache under the calling method root."""
    return Path(cache_root) / "cache" / "motif_region_bound"


def legacy_motif_region_cache_dirs(cache_root: Path) -> tuple[Path, ...]:
    """Older / shared locations still accepted as read-only fallbacks."""
    from pipelines.benchmark_evaluate.gt_cache import SHARED_EVALUATE_GT_NAME

    root = Path(cache_root)
    parent = root.parent
    candidates = [
        parent / SHARED_EVALUATE_GT_NAME / "cache" / "motif_region_bound",
        parent / "hint_benchmark" / "cache" / "motif_region_bound",
        parent / "bindnase_benchmark" / "cache" / "motif_region_bound",
        parent / "neph_benchmark" / "cache" / "motif_region_bound",
        # historic typo path (missing cache/)
        parent / SHARED_EVALUATE_GT_NAME / "motif_region_bound",
    ]
    primary = motif_region_cache_dir(root).resolve()
    out: list[Path] = []
    seen = {primary}
    for p in candidates:
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp in seen:
            continue
        seen.add(rp)
        out.append(p)
    return tuple(out)


def legacy_motif_region_cache_dir(cache_root: Path) -> Path:
    from pipelines.benchmark_evaluate.gt_cache import shared_gt_cache_root

    dirs = legacy_motif_region_cache_dirs(cache_root)
    return (
        dirs[0]
        if dirs
        else shared_gt_cache_root(Path(cache_root).parent) / "cache" / "motif_region_bound"
    )


def _key_dir(cache_dir: Path, key: str) -> Path:
    return cache_dir / key


def _tf_region_path(key_dir: Path, tf: str) -> Path:
    safe = tf.replace("/", "_").replace("\\", "_")
    return key_dir / f"{safe}.bound.tsv"


def _meta_path(key_dir: Path) -> Path:
    return key_dir / "meta.json"


def _motif_cache_dirs(cache_root: Path) -> tuple[Path, ...]:
    """Primary first, then legacy fallbacks."""
    return (motif_region_cache_dir(cache_root), *legacy_motif_region_cache_dirs(cache_root))


def _meta_ok_for_lookup(
    meta: dict,
    *,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    key: str,
) -> bool:
    """Accept current or legacy cache_key when chip/FIMO/TF-set still match."""
    return _meta_matches(
        meta, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list, key=key
    ) or _meta_matches(
        meta,
        chip_bed=chip_bed,
        fimo_root=fimo_root,
        tf_list=tf_list,
        key=str(meta.get("cache_key") or key),
    )


def _find_cached_motif_region_path(
    *,
    cache_root: Path,
    key: str,
    tf: str,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
) -> Path | None:
    for cache_dir in _motif_cache_dirs(cache_root):
        if not cache_dir.is_dir():
            continue
        # Prefer exact key, then scan sibling key dirs (legacy digests / tool trees).
        key_dirs = [_key_dir(cache_dir, key)]
        key_dirs.extend(
            sorted(p for p in cache_dir.iterdir() if p.is_dir() and p.name != key)
        )
        for key_dir in key_dirs:
            region_path = _tf_region_path(key_dir, tf)
            meta_path = _meta_path(key_dir)
            if not (region_path.is_file() and meta_path.is_file()):
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if _meta_ok_for_lookup(
                meta, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list, key=key
            ):
                return region_path
    return None


def write_motif_regions(path: Path, regions: list[CachedMotifRegion]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["chrom\tstart\tend\tbound\n"]
    for r in regions:
        lines.append(f"{r.chrom}\t{r.start}\t{r.end}\t{1 if r.bound else 0}\n")
    # Unique tmp avoids collisions when multiple workers rebuild the same TF.
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)


def read_motif_regions(path: Path) -> list[CachedMotifRegion]:
    rows: list[CachedMotifRegion] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if not line.strip():
                continue
            if first:
                first = False
                if line.startswith("chrom\t"):
                    continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
                bound = parts[3].strip() in ("1", "true", "True")
            except ValueError:
                continue
            rows.append(CachedMotifRegion(parts[0], start, end, bound))
    return rows


def read_bound_intervals(path: Path) -> list[tuple[str, int, int]]:
    """Stream ``*.bound.tsv`` and keep only ChIP-bound motif intervals (no unbound rows)."""
    rows: list[tuple[str, int, int]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if not line.strip():
                continue
            if first:
                first = False
                if line.startswith("chrom\t"):
                    continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            if parts[3].strip() not in ("1", "true", "True"):
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            rows.append((parts[0], start, end))
    return rows


def build_motif_bound_regions(
    *,
    fimo_root: Path,
    tf: str,
    chip_rows: list[tuple[str, int, int]],
) -> list[CachedMotifRegion]:
    motifs = load_fimo_hits(fimo_root, tf)
    if not motifs:
        return []
    out: list[CachedMotifRegion] = []
    ci = 0
    for m in motifs:
        bound, ci = _motif_overlaps_chip(m, chip_rows, ci)
        out.append(CachedMotifRegion(m.chrom, m.start, m.end, bound))
    return out


def count_motif_regions_cached(
    *,
    cache_root: Path,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    tf: str,
) -> int | None:
    """Line count in a cached ``*.bound.tsv`` without loading all regions."""
    key = cache_key(chip_bed, fimo_root, tf_list)
    region_path = _find_cached_motif_region_path(
        cache_root=cache_root,
        key=key,
        tf=tf,
        chip_bed=chip_bed,
        fimo_root=fimo_root,
        tf_list=tf_list,
    )
    if region_path is None:
        return None
    count = 0
    with region_path.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if not line.strip():
                continue
            if first and line.startswith("chrom\t"):
                first = False
                continue
            count += 1
    return count


def load_or_build_motif_regions_for_tf(
    *,
    cache_root: Path,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    tf: str,
    chip_rows: list[tuple[str, int, int]] | None = None,
    force_rebuild: bool = False,
) -> list[CachedMotifRegion]:
    """
    Return sorted FIMO regions with precomputed ChIP-bound flags for one TF.

    Primary: ``{cache_root}/cache/motif_region_bound/{key}/{TF}.bound.tsv``
    (``cache_root`` = method root, e.g. ``…/neph_benchmark``).
    Legacy read fallbacks include shared ``hint_benchmark/cache/…``.
    """
    key = cache_key(chip_bed, fimo_root, tf_list)
    if not force_rebuild:
        hit = _find_cached_motif_region_path(
            cache_root=cache_root,
            key=key,
            tf=tf,
            chip_bed=chip_bed,
            fimo_root=fimo_root,
            tf_list=tf_list,
        )
        if hit is not None:
            regions = read_motif_regions(hit)
            logger.debug(
                "Loaded motif region cache for %s (%d regions): %s",
                tf,
                len(regions),
                hit,
            )
            return regions

    if chip_rows is None:
        chip_rows = load_chip_index(chip_bed).get(tf, [])

    logger.info("Building motif region cache for %s...", tf)
    regions = build_motif_bound_regions(
        fimo_root=fimo_root, tf=tf, chip_rows=chip_rows
    )
    # Always write under this method's cache/ tree.
    key_dir = _key_dir(motif_region_cache_dir(cache_root), key)
    region_path = _tf_region_path(key_dir, tf)
    meta_path = _meta_path(key_dir)
    key_dir.mkdir(parents=True, exist_ok=True)
    write_motif_regions(region_path, regions)
    digest = _tf_list_digest(tf_list)
    from pipelines.trace.tf_list import read_tf_lines

    meta = {
        "cache_version": CACHE_VERSION,
        "cache_key": key,
        "chip_bed": str(chip_bed.resolve()),
        "fimo_root": str(fimo_root.resolve()),
        "tf_list": str(tf_list.resolve()),
        "tf_list_digest": digest,
        "tf_set_digest": digest,
        "n_tfs": len(read_tf_lines(tf_list)),
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    if not meta_path.is_file():
        meta["gt_source"] = "computed_fimo_chip"
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    else:
        existing = json.loads(meta_path.read_text(encoding="utf-8"))
        if existing.get("imported_from") == "zenodo_reference_set":
            pass
        elif not _meta_ok_for_lookup(
            existing, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list, key=key
        ):
            if not existing.get("imported_from"):
                meta["gt_source"] = "computed_fimo_chip"
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    logger.info(
        "Wrote motif region cache for %s (%d regions): %s",
        tf,
        len(regions),
        region_path,
    )
    return regions


def write_motif_region_key_meta(
    key_dir: Path,
    *,
    key: str,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    extra: dict | None = None,
) -> Path:
    """Write / refresh ``meta.json`` for a motif_region_bound key directory."""
    from pipelines.trace.tf_list import read_tf_lines

    digest = _tf_list_digest(tf_list)
    meta = {
        "cache_version": CACHE_VERSION,
        "cache_key": key,
        "chip_bed": str(chip_bed.resolve()),
        "fimo_root": str(fimo_root.resolve()),
        "tf_list": str(tf_list.resolve()),
        "tf_list_digest": digest,
        "tf_set_digest": digest,
        "n_tfs": len(read_tf_lines(tf_list)),
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        meta.update(extra)
    elif not meta.get("imported_from"):
        meta.setdefault("gt_source", "computed_fimo_chip")
    key_dir.mkdir(parents=True, exist_ok=True)
    meta_path = _meta_path(key_dir)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta_path


def migrate_motif_region_bound_dir(
    src_key_dir: Path,
    dst_key_dir: Path,
    *,
    key: str,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
) -> dict:
    """Hardlink/copy ``*.bound.tsv`` from an old key dir into the shared cache."""
    import shutil

    src_key_dir = Path(src_key_dir)
    dst_key_dir = Path(dst_key_dir)
    dst_key_dir.mkdir(parents=True, exist_ok=True)
    linked = 0
    copied = 0
    skipped = 0
    for src in sorted(src_key_dir.glob("*.bound.tsv")):
        dst = dst_key_dir / src.name
        if dst.is_file() and dst.stat().st_size > 0:
            skipped += 1
            continue
        try:
            if dst.exists():
                dst.unlink()
            os.link(src, dst)
            linked += 1
        except OSError:
            shutil.copy2(src, dst)
            copied += 1
    write_motif_region_key_meta(
        dst_key_dir,
        key=key,
        chip_bed=chip_bed,
        fimo_root=fimo_root,
        tf_list=tf_list,
        extra={
            "migrated_from": str(src_key_dir),
            "migrate_linked": linked,
            "migrate_copied": copied,
            "migrate_skipped": skipped,
        },
    )
    n_bound = len(list(dst_key_dir.glob("*.bound.tsv")))
    logger.info(
        "Migrated motif_region_bound %s → %s (linked=%d copied=%d skipped=%d total=%d)",
        src_key_dir,
        dst_key_dir,
        linked,
        copied,
        skipped,
        n_bound,
    )
    return {
        "src": str(src_key_dir),
        "dst": str(dst_key_dir),
        "linked": linked,
        "copied": copied,
        "skipped": skipped,
        "n_bound": n_bound,
    }


def build_motif_region_bound_caches(
    *,
    cache_root: Path,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    tfs: list[str] | None = None,
    force_rebuild: bool = False,
    workers: int = 1,
) -> dict:
    """Pre-build per-TF ``*.bound.tsv`` under ``cache_root`` for all TFs in ``tf_list``."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from pipelines.trace.tf_list import read_tf_lines

    tf_names = list(tfs) if tfs is not None else read_tf_lines(tf_list)
    key = cache_key(chip_bed, fimo_root, tf_list)
    key_dir = _key_dir(motif_region_cache_dir(cache_root), key)
    key_dir.mkdir(parents=True, exist_ok=True)
    write_motif_region_key_meta(
        key_dir, key=key, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list
    )

    chip_index = load_chip_index(chip_bed)
    built = 0
    loaded = 0
    empty = 0

    def _one(tf: str) -> str:
        hit = None
        if not force_rebuild:
            hit = _find_cached_motif_region_path(
                cache_root=cache_root,
                key=key,
                tf=tf,
                chip_bed=chip_bed,
                fimo_root=fimo_root,
                tf_list=tf_list,
            )
        # Ensure canonical path under this cache_root/key exists (migrate if found elsewhere).
        dest = _tf_region_path(key_dir, tf)
        if hit is not None and hit.resolve() != dest.resolve():
            if not dest.is_file():
                try:
                    os.link(hit, dest)
                except OSError:
                    import shutil

                    shutil.copy2(hit, dest)
            return "loaded"
        if hit is not None and dest.is_file():
            return "loaded"
        regions = load_or_build_motif_regions_for_tf(
            cache_root=cache_root,
            fimo_root=fimo_root,
            chip_bed=chip_bed,
            tf_list=tf_list,
            tf=tf,
            chip_rows=chip_index.get(tf, []),
            force_rebuild=force_rebuild,
        )
        return "empty" if not regions else "built"

    n_workers = max(1, int(workers))
    if n_workers == 1:
        statuses = [_one(tf) for tf in tf_names]
    else:
        statuses = []
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = {pool.submit(_one, tf): tf for tf in tf_names}
            for fut in as_completed(futs):
                statuses.append(fut.result())

    for s in statuses:
        if s == "built":
            built += 1
        elif s == "loaded":
            loaded += 1
        else:
            empty += 1

    n_bound = len(list(key_dir.glob("*.bound.tsv")))
    summary = {
        "cache_root": str(cache_root),
        "cache_key": key,
        "key_dir": str(key_dir),
        "n_tfs": len(tf_names),
        "n_bound_files": n_bound,
        "built": built,
        "loaded": loaded,
        "empty": empty,
    }
    logger.info(
        "motif_region_bound prebuild key=%s n_tfs=%d files=%d built=%d loaded=%d empty=%d",
        key,
        len(tf_names),
        n_bound,
        built,
        loaded,
        empty,
    )
    return summary


def motif_regions_to_motif_hits(regions: list[CachedMotifRegion]) -> list[MotifHit]:
    return [MotifHit(r.chrom, r.start, r.end, "") for r in regions]


def load_or_build_merged_bound_gt_for_tf(
    *,
    cache_root: Path,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    tf: str,
    chip_rows: list[tuple[str, int, int]] | None = None,
    force_rebuild: bool = False,
) -> list[tuple[str, int, int]]:
    """
    Merged FIMO∩ChIP intervals for one TF (footprint_v2 motif GT).

    On cache hit, streams only ``bound=1`` rows (skips unbound FIMO) then merges.
    On miss, builds/writes under ``{cache_root}/cache/motif_region_bound/``.
    """
    key = cache_key(chip_bed, fimo_root, tf_list)
    if not force_rebuild:
        hit = _find_cached_motif_region_path(
            cache_root=cache_root,
            key=key,
            tf=tf,
            chip_bed=chip_bed,
            fimo_root=fimo_root,
            tf_list=tf_list,
        )
        if hit is not None:
            gt = merge_intervals(read_bound_intervals(hit))
            logger.debug(
                "Loaded bound GT from motif region cache for %s (%d intervals): %s",
                tf,
                len(gt),
                hit,
            )
            return gt

    regions = load_or_build_motif_regions_for_tf(
        cache_root=cache_root,
        fimo_root=fimo_root,
        chip_bed=chip_bed,
        tf_list=tf_list,
        tf=tf,
        chip_rows=chip_rows,
        force_rebuild=force_rebuild,
    )
    return merge_intervals((r.chrom, r.start, r.end) for r in regions if r.bound)
