"""Build once, reuse: merged FIMO∩ChIP ground truth for motif-agnostic AUPRC."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from pipelines.benchmark_evaluate.evaluate import (
    load_chip_index,
    merge_intervals,
    motif_chip_gt_regions,
)
from pipelines.trace.tf_list import read_tf_lines

logger = logging.getLogger(__name__)

# Shared evaluate GT lives under ``pipeline_runs/evaluate_gt_cache/`` (unified
# across tools). Per-tool ``…/<tool>/cache/`` and ``hint_benchmark/cache/`` remain
# read-only fallbacks for older runs.

SHARED_EVALUATE_GT_NAME = "evaluate_gt_cache"


def shared_gt_cache_root(output_root: Path) -> Path:
    """Canonical shared cache root for all benchmark evaluate tools."""
    return Path(output_root) / SHARED_EVALUATE_GT_NAME


def merged_gt_cache_dir(cache_root: Path) -> Path:
    """Primary denovo GT cache under ``cache_root`` (shared or per-tool)."""
    return Path(cache_root) / "cache" / "merged_fimo_chip_gt"


def legacy_merged_gt_cache_dirs(cache_root: Path) -> tuple[Path, ...]:
    """Older / alternate locations still accepted as read-only fallbacks."""
    root = Path(cache_root)
    parent = root.parent
    # Prefer unified evaluate_gt_cache, then historic hint_benchmark prebuilds.
    candidates = [
        parent / SHARED_EVALUATE_GT_NAME / "cache" / "merged_fimo_chip_gt",
        parent / "hint_benchmark" / "cache" / "merged_fimo_chip_gt",
    ]
    if root.name != SHARED_EVALUATE_GT_NAME:
        candidates.insert(
            1, root / SHARED_EVALUATE_GT_NAME / "cache" / "merged_fimo_chip_gt"
        )
    primary = merged_gt_cache_dir(root).resolve()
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


def legacy_merged_gt_cache_dir(cache_root: Path) -> Path:
    """First shared/legacy fallback path (tests / callers that expect a single Path)."""
    dirs = legacy_merged_gt_cache_dirs(cache_root)
    return dirs[0] if dirs else shared_gt_cache_root(Path(cache_root).parent) / "cache" / "merged_fimo_chip_gt"


def _path_fingerprint(path: Path) -> str:
    p = path.resolve()
    if not p.exists():
        return f"{p}:missing"
    st = p.stat()
    return f"{p}:{st.st_mtime_ns}:{st.st_size}"


def _tf_list_digest(tf_list: Path) -> str:
    """Stable digest of the TF *name set* (order/comments/path-insensitive).

    Raw ``tf_list.chip_k562.txt`` and its effective (comment-stripped) form
    therefore share one cache key, so prebuilt K562/GM12878 GT is reusable.
    """
    names = sorted(read_tf_lines(tf_list))
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:16]


def motif_ma_allowlist_digest(allowed: frozenset[str] | None) -> str:
    """Stable digest for JASPAR MA allowlist (empty = no MA filter / legacy GT cache)."""
    if not allowed:
        return ""
    names = sorted(a.strip().upper() for a in allowed if str(a).strip())
    if not names:
        return ""
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:16]


def cache_key(
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    *,
    motif_ma_digest: str = "",
) -> str:
    raw = "|".join(
        [
            _path_fingerprint(chip_bed),
            _path_fingerprint(fimo_root),
            _tf_list_digest(tf_list),
            motif_ma_digest or "",
        ]
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _bed_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{key}.bed"


def _meta_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{key}.meta.json"


def read_gt_bed(path: Path) -> list[tuple[str, int, int]]:
    rows: list[tuple[str, int, int]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                rows.append((parts[0], int(parts[1]), int(parts[2])))
            except ValueError:
                continue
    return rows


def write_gt_bed(path: Path, regions: list[tuple[str, int, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{c}\t{s}\t{e}\n" for c, s, e in regions]
    tmp = path.with_suffix(".bed.tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)


def build_merged_global_gt(
    *,
    fimo_root: Path,
    chip_bed: Path,
    tfs: list[str],
    allowed_motif_accessions: frozenset[str] | None = None,
) -> list[tuple[str, int, int]]:
    chip_index = load_chip_index(chip_bed)
    chip_tf_set = set(chip_index)
    gt_parts: list[tuple[str, int, int]] = []
    n_tfs = len(tfs)
    for i, tf in enumerate(tfs, start=1):
        gt_parts.extend(
            motif_chip_gt_regions(
                fimo_root,
                chip_bed,
                tf,
                chip_tf_set=chip_tf_set,
                chip_index=chip_index,
                allowed_motif_accessions=allowed_motif_accessions,
            )
        )
        if i == 1 or i % 50 == 0 or i == n_tfs:
            logger.info(
                "Merged GT progress: %d/%d TFs (%d intervals so far)",
                i,
                n_tfs,
                len(gt_parts),
            )
    return merge_intervals(gt_parts)


def _meta_matches(
    meta: dict,
    *,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    key: str,
    motif_ma_digest: str = "",
) -> bool:
    if meta.get("chip_bed") != str(chip_bed.resolve()):
        return False
    if meta.get("fimo_root") != str(fimo_root.resolve()):
        return False
    if motif_ma_digest:
        if meta.get("motif_ma_digest") != motif_ma_digest:
            return False
    want = _tf_list_digest(tf_list)
    want_n = len(read_tf_lines(tf_list))
    try:
        n_meta = int(meta.get("n_tfs") or -1)
    except (TypeError, ValueError):
        n_meta = -1

    # New metas: explicit TF-set digest.
    if meta.get("tf_set_digest") == want:
        return True

    # Recompute from meta tf_list when the file still exists.
    # If meta also records n_tfs, require agreement (guards overwritten effective.txt).
    raw = str(meta.get("tf_list") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_file() and _tf_list_digest(p) == want:
            if n_meta < 0 or n_meta == len(read_tf_lines(p)):
                return True

    # Legacy prebuilds: same chip/FIMO and the current per-cell TF count (K562=185 / GM12878=62).
    if not motif_ma_digest and n_meta == want_n and n_meta > 0:
        return True
    return meta.get("cache_key") == key and meta.get("tf_list_digest") == want


def _find_cached_merged_gt(
    cache_dirs: tuple[Path, ...],
    *,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    key: str,
    motif_ma_digest: str = "",
) -> Path | None:
    """Locate a reusable GT bed by key, then by chip/FIMO/TF-set scan."""
    for cache_dir in cache_dirs:
        if not cache_dir.is_dir():
            continue
        bed = _bed_path(cache_dir, key)
        meta_path = _meta_path(cache_dir, key)
        if bed.is_file() and meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if _meta_matches(
                meta,
                chip_bed=chip_bed,
                fimo_root=fimo_root,
                tf_list=tf_list,
                key=key,
                motif_ma_digest=motif_ma_digest,
            ):
                return bed
    for cache_dir in cache_dirs:
        if not cache_dir.is_dir():
            continue
        for meta_path in cache_dir.glob("*.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not _meta_matches(
                meta,
                chip_bed=chip_bed,
                fimo_root=fimo_root,
                tf_list=tf_list,
                key=key,
                motif_ma_digest=motif_ma_digest,
            ):
                continue
            ck = str(meta.get("cache_key") or meta_path.name[: -len(".meta.json")])
            bed = _bed_path(cache_dir, ck)
            if bed.is_file():
                return bed
    return None


def load_or_build_merged_global_gt(
    *,
    cache_root: Path,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    tfs: list[str] | None = None,
    force_rebuild: bool = False,
    allowed_motif_accessions: frozenset[str] | None = None,
) -> list[tuple[str, int, int]]:
    """
    Return merged FIMO∩ChIP intervals; build at most once per (chip, FIMO, TF set).

    Primary cache: ``{cache_root}/cache/merged_fimo_chip_gt/``
    (``cache_root`` = method root, e.g. ``…/neph_benchmark``).
    Legacy read-only fallbacks include shared ``hint_benchmark/cache/…``.
    """
    primary_dir = merged_gt_cache_dir(cache_root)
    ma_digest = motif_ma_allowlist_digest(allowed_motif_accessions)
    key = cache_key(chip_bed, fimo_root, tf_list, motif_ma_digest=ma_digest)
    cache_dirs = (primary_dir, *legacy_merged_gt_cache_dirs(cache_root))

    if not force_rebuild:
        bed = _find_cached_merged_gt(
            cache_dirs,
            chip_bed=chip_bed,
            fimo_root=fimo_root,
            tf_list=tf_list,
            key=key,
            motif_ma_digest=ma_digest,
        )
        if bed is not None:
            regions = read_gt_bed(bed)
            logger.info(
                "Loaded merged FIMO∩ChIP GT from cache (%d regions): %s",
                len(regions),
                bed,
            )
            return regions

    tf_names = tfs if tfs is not None else read_tf_lines(tf_list)
    logger.info(
        "Building merged FIMO∩ChIP GT (%d TFs, chip=%s)...",
        len(tf_names),
        chip_bed.name,
    )
    regions = build_merged_global_gt(
        fimo_root=fimo_root,
        chip_bed=chip_bed,
        tfs=tf_names,
        allowed_motif_accessions=allowed_motif_accessions,
    )
    primary_dir.mkdir(parents=True, exist_ok=True)
    bed = _bed_path(primary_dir, key)
    meta_path = _meta_path(primary_dir, key)
    write_gt_bed(bed, regions)
    digest = _tf_list_digest(tf_list)
    meta = {
        "cache_key": key,
        "chip_bed": str(chip_bed.resolve()),
        "fimo_root": str(fimo_root.resolve()),
        "tf_list": str(tf_list.resolve()),
        "tf_list_digest": digest,
        "tf_set_digest": digest,
        "n_tfs": len(tf_names),
        "n_regions": len(regions),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "gt_source": "computed_fimo_chip",
    }
    if ma_digest:
        meta["motif_ma_digest"] = ma_digest
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    logger.info(
        "Wrote merged FIMO∩ChIP GT cache (%d regions): %s",
        len(regions),
        bed,
    )
    return regions


def resolve_gt_tf_list(global_cfg: dict, cache_dir: Path) -> Path:
    """Same canonical → effective TF list as footprint_motif / evaluate."""
    from pipelines.trace.chip_motif_lists import resolve_chip_tf_list
    from pipelines.trace.tf_list import build_effective_tf_list

    fm = global_cfg.get("tools", {}).get("footprint_motif", {})
    canonical = resolve_chip_tf_list(global_cfg, fm)
    effective = cache_dir / "footprint_motif_tf_list.effective.txt"
    build_effective_tf_list(canonical.resolve(), effective)
    return effective


def _donor_tool_cfg(global_cfg: dict, tool_key: str) -> dict:
    """Chip/FIMO paths: use tool section, or hint/footprint_motif for shared cache."""
    tools = global_cfg.get("tools") or {}
    if tool_key != SHARED_EVALUATE_GT_NAME:
        cfg = tools.get(tool_key) or {}
        if cfg:
            return cfg
    for donor in ("hint_benchmark", "footprint_motif", "neph_benchmark"):
        cfg = tools.get(donor) or {}
        if cfg.get("chip_bed_k562") or cfg.get("default_fimo_root"):
            return cfg
    return {}


def build_benchmark_gt_caches(
    global_cfg: dict,
    tool_key: str,
    *,
    cell_lines: tuple[str, ...] = ("K562", "GM12878"),
    tf_list: Path | None = None,
    force_rebuild: bool = False,
) -> list[dict]:
    """Pre-build merged FIMO∩ChIP GT for each main-profile cell line.

    Prefer ``tool_key='evaluate_gt_cache'`` so all methods share one store.
    """
    tool_cfg = _donor_tool_cfg(global_cfg, tool_key)
    output_root = Path(global_cfg["global"]["output_root"])
    tool_root = (
        shared_gt_cache_root(output_root)
        if tool_key == SHARED_EVALUATE_GT_NAME
        else output_root / tool_key
    )
    fimo_root = Path(
        str(tool_cfg.get("default_fimo_root") or "").strip()
        or global_cfg.get("tools", {})
        .get("footprint_motif", {})
        .get("default_fimo_root")
        or ""
    )
    if not fimo_root.is_dir():
        raise FileNotFoundError(f"FIMO root not found: {fimo_root}")

    cache_dir = merged_gt_cache_dir(tool_root)
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Pass canonical TF lists directly (set-digest keys; no effective rewrite).
    if tf_list is not None:
        tf_list_path = tf_list.resolve()
    else:
        tf_list_path = resolve_gt_tf_list(global_cfg, cache_dir)

    chip_keys = {
        "K562": "chip_bed_k562",
        "GM12878": "chip_bed_gm12878",
    }
    summaries: list[dict] = []
    for cl in cell_lines:
        key = chip_keys.get(cl)
        if not key:
            raise ValueError(f"Unknown cell line {cl!r}; use K562 or GM12878")
        chip_path = Path(str(tool_cfg.get(key) or "").strip())
        if not chip_path.is_file():
            raise FileNotFoundError(f"ChIP BED not found for {cl}: {chip_path}")

        logger.info("Building merged GT cache for %s (chip=%s)", cl, chip_path.name)
        regions = load_or_build_merged_global_gt(
            cache_root=tool_root,
            fimo_root=fimo_root,
            chip_bed=chip_path,
            tf_list=tf_list_path,
            force_rebuild=force_rebuild,
        )
        key = cache_key(chip_bed=chip_path, fimo_root=fimo_root, tf_list=tf_list_path)
        summaries.append(
            {
                "cell_line": cl,
                "chip_bed": str(chip_path.resolve()),
                "fimo_root": str(fimo_root.resolve()),
                "tf_list": str(tf_list_path.resolve()),
                "n_regions": len(regions),
                "cache_key": key,
                "cache_bed": str(_bed_path(cache_dir, key)),
            }
        )
    return summaries


def build_hint_benchmark_gt_caches(
    global_cfg: dict,
    *,
    cell_lines: tuple[str, ...] = ("K562", "GM12878"),
    tf_list: Path | None = None,
    force_rebuild: bool = False,
) -> list[dict]:
    """Pre-build shared evaluate GT (legacy name; writes ``evaluate_gt_cache``)."""
    return build_benchmark_gt_caches(
        global_cfg,
        SHARED_EVALUATE_GT_NAME,
        cell_lines=cell_lines,
        tf_list=tf_list,
        force_rebuild=force_rebuild,
    )


# Legacy GT builder names (motif-agnostic terminology).
build_merged_denovo_gt = build_merged_global_gt
load_or_build_merged_denovo_gt = load_or_build_merged_global_gt
