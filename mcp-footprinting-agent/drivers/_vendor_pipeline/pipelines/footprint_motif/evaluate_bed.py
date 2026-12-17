"""Canonical ``footprints_scored.bed`` from caller footprint BED (motif + evaluate).

The raw caller ``footprints.bed`` is never modified. Primary scored BED lives at
``<work_dir>/footprints/footprints_scored.bed`` (all profiles). Motif TF annotations
stay under ``footprint_motif/`` (or ``footprint_motif_<track>/`` for sensitivity tracks).
Legacy runs may still have ``footprint_motif/footprints_scored.bed`` — resolve helpers
check the new path first, then legacy.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SCORED_BED_NAME = "footprints_scored.bed"
FOOTPRINTS_SUBDIR = "footprints"
_META_NAME = "footprints_scored.meta.json"
_CALLER_META = "caller_bed"
_PRIMARY_MOTIF_SUFFIXES = frozenset({"", "_dhs"})


def motif_dir_suffix_from_name(dir_name: str) -> str:
    if dir_name == "footprint_motif":
        return ""
    if dir_name.startswith("footprint_motif"):
        return dir_name[len("footprint_motif") :]
    return ""


def is_primary_motif_track(motif_dir_suffix: str) -> bool:
    return motif_dir_suffix in _PRIMARY_MOTIF_SUFFIXES


def scored_bed_dir(work_dir: Path, *, motif_dir_suffix: str = "") -> Path:
    if is_primary_motif_track(motif_dir_suffix):
        return work_dir / FOOTPRINTS_SUBDIR
    return work_dir / f"footprint_motif{motif_dir_suffix}"


def scored_bed_path(work_dir: Path, *, motif_dir_suffix: str = "") -> Path:
    return scored_bed_dir(work_dir, motif_dir_suffix=motif_dir_suffix) / SCORED_BED_NAME


def legacy_scored_bed_path(work_dir: Path, *, motif_dir_suffix: str = "") -> Path:
    return work_dir / f"footprint_motif{motif_dir_suffix}" / SCORED_BED_NAME


def resolve_scored_bed_path(work_dir: Path, *, motif_dir_suffix: str = "") -> Path | None:
    """Return existing scored BED (``footprints/`` first, then legacy ``footprint_motif/``)."""
    for path in (
        scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix),
        legacy_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix),
    ):
        if path.is_file() and path.stat().st_size > 0:
            return path.resolve()
    return None


def resolve_gwas_footprint_bed(
    work_dir: Path,
    caller_bed: Path | None = None,
    *,
    motif_dir_suffix: str = "",
) -> Path | None:
    """Footprint BED for LDSC / g-chromVAR: unified ``footprints/`` scored bed, else caller export."""
    scored = resolve_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
    if scored is not None:
        return scored
    if caller_bed is not None and caller_bed.is_file() and caller_bed.stat().st_size > 0:
        return caller_bed.resolve()
    return None


def _path_fingerprint(path: Path) -> dict[str, int | str]:
    st = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
    }


def _parse_bed5_interval(line: str) -> tuple[str, int, int, float] | None:
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("track") or s.startswith("browser"):
        return None
    parts = s.split("\t")
    if len(parts) < 3:
        return None
    try:
        start, end = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if end <= start:
        return None
    score = 0.0
    if len(parts) >= 5:
        try:
            score = float(parts[4])
        except ValueError:
            score = 0.0
    return parts[0], start, end, score


def _interval_sort_key(key: tuple[str, int, int]) -> tuple:
    chrom, start, end = key
    s = str(chrom).replace("chr", "")
    if s.isdigit():
        chrom_ord = (0, int(s))
    elif s == "X":
        chrom_ord = (1, 23)
    elif s == "Y":
        chrom_ord = (1, 24)
    else:
        chrom_ord = (2, str(chrom))
    return chrom_ord, start, end


def best_score_by_interval(
    caller_bed: Path,
    *,
    score_better: Callable[[float, float], bool] | None = None,
) -> dict[tuple[str, int, int], float]:
    """Best BED col5 score per (chrom, start, end); ``score_better(new, old)`` picks the winner."""

    def wins(new: float, old: float) -> bool:
        if score_better is None:
            return new > old
        return score_better(new, old)

    scores: dict[tuple[str, int, int], float] = {}
    with caller_bed.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parsed = _parse_bed5_interval(line)
            if parsed is None:
                continue
            chrom, start, end, score = parsed
            key = (chrom, start, end)
            prev = scores.get(key)
            if prev is None or wins(score, prev):
                scores[key] = score
    return scores


def _bed_coord_rows(path: Path) -> list[tuple[str, int, int]]:
    rows: list[tuple[str, int, int]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parsed = _parse_bed5_interval(line)
            if parsed is None:
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("track") or s.startswith("browser"):
                    continue
                parts = s.split("\t")
                if len(parts) < 3:
                    continue
                try:
                    key = (parts[0], int(parts[1]), int(parts[2]))
                except ValueError:
                    continue
            else:
                chrom, start, end, _score = parsed
                key = (chrom, start, end)
            rows.append(key)
    return rows


def footprints_bed_row_aligned(bed5: Path, reference_bed: Path) -> bool:
    """True when ``bed5`` matches ``reference_bed`` row-by-row on chr/start/end."""
    if not bed5.is_file() or not reference_bed.is_file():
        return False
    bed_rows = _bed_coord_rows(bed5)
    ref_rows = _bed_coord_rows(reference_bed)
    return len(bed_rows) > 0 and bed_rows == ref_rows


def _parse_bed3_key(line: str) -> tuple[str, int, int] | None:
    parsed = _parse_bed5_interval(line)
    if parsed is not None:
        chrom, start, end, _score = parsed
        return chrom, start, end
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("track") or s.startswith("browser"):
        return None
    parts = s.split("\t")
    if len(parts) < 3:
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2])
    except ValueError:
        return None


def _parse_ann3_key(line: str) -> tuple[str, int, int] | None:
    s = line.strip()
    if not s or s.startswith("chr\t"):
        return None
    parts = s.split("\t")
    if len(parts) < 3:
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2])
    except ValueError:
        return None


def footprints_bed_ann_row_aligned(bed: Path, annotations_tsv: Path) -> bool:
    """True when BED and annotation TSV have matching chr/start/end row-by-row."""
    if not bed.is_file() or not annotations_tsv.is_file():
        return False
    n_rows = 0
    with bed.open(encoding="utf-8", errors="replace") as bed_fh, annotations_tsv.open(
        encoding="utf-8", errors="replace"
    ) as ann_fh:
        first_ann = True
        for bed_line in bed_fh:
            if not bed_line.strip():
                continue
            bed_key = _parse_bed3_key(bed_line)
            if bed_key is None:
                while True:
                    ann_line = ann_fh.readline()
                    if not ann_line:
                        break
                    if first_ann and ann_line.startswith("chr\t"):
                        first_ann = False
                        continue
                    first_ann = False
                    break
                continue
            while True:
                ann_line = ann_fh.readline()
                if not ann_line:
                    return False
                if first_ann:
                    first_ann = False
                    if ann_line.startswith("chr\t"):
                        continue
                ann_key = _parse_ann3_key(ann_line)
                if ann_key is None:
                    continue
                break
            if bed_key != ann_key:
                return False
            n_rows += 1
        for ann_line in ann_fh:
            if first_ann and ann_line.startswith("chr\t"):
                first_ann = False
                continue
            if _parse_ann3_key(ann_line) is not None:
                return False
    return n_rows > 0


def build_scored_bed(
    *,
    caller_bed: Path,
    out_bed: Path,
    score_better: Callable[[float, float], bool] | None = None,
    emit_score: Callable[[float], float] | None = None,
    caller_meta_key: str = _CALLER_META,
) -> int:
    """Write sorted deduplicated BED5 with the best caller score per interval.

    ``emit_score`` maps the winning caller value onto the number stored in
    column 5. Wellington uses it so the stored score is already negated.
    """
    scores = best_score_by_interval(caller_bed, score_better=score_better)
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out_bed.open("w", encoding="utf-8") as fout:
        for chrom, start, end in sorted(scores.keys(), key=_interval_sort_key):
            score = scores[(chrom, start, end)]
            if emit_score is not None:
                score = emit_score(score)
            fout.write(f"{chrom}\t{start}\t{end}\t.\t{score:.8g}\n")
            n += 1
    meta: dict[str, object] = {
        caller_meta_key: _path_fingerprint(caller_bed),
        "n_intervals": n,
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    out_bed.with_name(_META_NAME).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return n


def count_bed5_lines(path: Path) -> int:
    from pipelines.footprint_motif.prep_footprints import count_bed3_lines

    return count_bed3_lines(path)


def scored_bed_is_fresh(
    out_bed: Path,
    *,
    caller_bed: Path,
    caller_meta_key: str = _CALLER_META,
) -> bool:
    meta_path = out_bed.with_name(_META_NAME)
    if not out_bed.is_file() or not meta_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    saved = meta.get(caller_meta_key) or {}
    try:
        cur = _path_fingerprint(caller_bed)
    except OSError:
        return False
    if saved.get("size") != cur["size"] or saved.get("mtime_ns") != cur["mtime_ns"]:
        return False
    expected_n = meta.get("n_intervals")
    if expected_n is not None and int(expected_n) != count_bed5_lines(out_bed):
        return False
    return True


def ensure_scored_bed(
    *,
    work_dir: Path,
    caller_bed: Path,
    out_bed: Path | None = None,
    score_better: Callable[[float, float], bool] | None = None,
    emit_score: Callable[[float], float] | None = None,
    caller_meta_key: str = _CALLER_META,
    motif_dir_suffix: str = "",
) -> Path:
    """Build or reuse ``footprints_scored.bed``; never modifies ``caller_bed``."""
    if not caller_bed.is_file():
        target = out_bed or scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
        resolved = resolve_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
        return target if target.is_file() else (resolved if resolved is not None else caller_bed)
    target = out_bed or scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
    if scored_bed_is_fresh(target, caller_bed=caller_bed, caller_meta_key=caller_meta_key):
        return target
    legacy = legacy_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
    if (
        target != legacy
        and legacy.is_file()
        and scored_bed_is_fresh(legacy, caller_bed=caller_bed, caller_meta_key=caller_meta_key)
    ):
        return target
    n = build_scored_bed(
        caller_bed=caller_bed,
        out_bed=target,
        score_better=score_better,
        emit_score=emit_score,
        caller_meta_key=caller_meta_key,
    )
    logger.info("footprints_scored.bed: %d intervals → %s", n, target)
    return target


def resolve_footprint_bed_for_evaluate(
    *,
    work_dir: Path,
    caller_bed: Path,
    score_better: Callable[[float, float], bool] | None = None,
    emit_score: Callable[[float], float] | None = None,
    caller_meta_key: str = _CALLER_META,
    motif_dir_suffix: str = "",
) -> Path:
    """Return canonical scored BED for evaluate; never modifies the caller export."""
    scored = scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
    if scored.is_file() and scored_bed_is_fresh(
        scored, caller_bed=caller_bed, caller_meta_key=caller_meta_key
    ):
        return scored
    legacy = legacy_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix)
    if legacy.is_file() and scored_bed_is_fresh(
        legacy, caller_bed=caller_bed, caller_meta_key=caller_meta_key
    ):
        return ensure_scored_bed(
            work_dir=work_dir,
            caller_bed=caller_bed,
            out_bed=scored,
            score_better=score_better,
            emit_score=emit_score,
            caller_meta_key=caller_meta_key,
            motif_dir_suffix=motif_dir_suffix,
        )
    return ensure_scored_bed(
        work_dir=work_dir,
        caller_bed=caller_bed,
        out_bed=scored,
        score_better=score_better,
        emit_score=emit_score,
        caller_meta_key=caller_meta_key,
        motif_dir_suffix=motif_dir_suffix,
    )


# Backward-compatible aliases (tool-specific wrappers / older imports).
build_evaluate_bed = build_scored_bed
evaluate_bed_is_fresh = scored_bed_is_fresh
ensure_evaluate_bed = ensure_scored_bed


def invalidate_primary_scored_bed(
    work_dir: Path,
    *,
    motif_dir_suffix: str = "",
) -> list[str]:
    """Remove canonical ``footprints/`` and legacy ``footprint_motif*/`` scored BED artifacts."""
    removed: list[str] = []
    paths = [
        scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix),
        scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix).with_name(_META_NAME),
    ]
    if is_primary_motif_track(motif_dir_suffix):
        paths.extend(
            [
                legacy_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix),
                legacy_scored_bed_path(work_dir, motif_dir_suffix=motif_dir_suffix).with_name(
                    _META_NAME
                ),
            ]
        )
    seen: set[str] = set()
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            path.unlink()
            removed.append(key)
    return removed
