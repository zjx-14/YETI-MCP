"""Build per-sample footprint × TF annotation table aligned to ``footprints_scored.bed``."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

FOOTPRINT_TF_ANNOTATIONS_NAME = "footprint_tf_annotations.tsv"
_ANNOTATIONS_HEADER = "chr\tstart\tend\tannotated_tfs\n"
_TF_SEP = "，"
_ANN_KEYS_DIR = "_ann_keys"


def matched_footprints_path(tmp_base: Path, tf: str) -> Path:
    safe = tf.replace("::", "_").replace("/", "_")
    return tmp_base / safe / f"{tf}_matched_footprints.bed"


def _parse_bed3_key(parts: list[str]) -> tuple[str, int, int] | None:
    if len(parts) < 3:
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2])
    except ValueError:
        return None


def ann_keys_fragment_path(tmp_base: Path, tf: str) -> Path:
    safe = tf.replace("::", "_").replace("/", "_")
    return tmp_base / _ANN_KEYS_DIR / f"{safe}.bed3"


def merge_tf_footprint_keys(
    ann: dict[tuple[str, int, int], set[str]],
    tf: str,
    keys: Iterable[tuple[str, int, int] | list],
) -> None:
    for raw in keys:
        if isinstance(raw, (list, tuple)) and len(raw) >= 3:
            key = (str(raw[0]), int(raw[1]), int(raw[2]))
        else:
            continue
        ann.setdefault(key, set()).add(tf)


def save_ann_keys_fragment(
    tmp_base: Path,
    tf: str,
    keys: Iterable[tuple[str, int, int] | list],
) -> None:
    """Persist unique footprint coords for one TF (resume without matched BED)."""
    path = ann_keys_fragment_path(tmp_base, tf)
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: set[tuple[str, int, int]] = set()
    lines: list[str] = []
    for raw in keys:
        if isinstance(raw, (list, tuple)) and len(raw) >= 3:
            key = (str(raw[0]), int(raw[1]), int(raw[2]))
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"{key[0]}\t{key[1]}\t{key[2]}\n")
    path.write_text("".join(lines), encoding="utf-8")


def load_ann_from_key_fragments(
    tmp_base: Path,
    tfs: list[str],
) -> dict[tuple[str, int, int], set[str]]:
    ann: dict[tuple[str, int, int], set[str]] = {}
    for tf in tfs:
        bed = ann_keys_fragment_path(tmp_base, tf)
        if not bed.is_file():
            continue
        with bed.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                key = _parse_bed3_key(parts)
                if key is None:
                    continue
                ann.setdefault(key, set()).add(tf)
    return ann


def write_empty_footprint_tf_annotations(
    footprints3: Path,
    out_tsv: Path,
) -> tuple[int, int]:
    """Write header-only rows (no TF labels) aligned to ``footprints_3.bed``."""
    return write_footprint_tf_annotations_from_map(footprints3, {}, out_tsv)


def write_footprint_tf_annotations_from_map(
    footprints3: Path,
    ann: dict[tuple[str, int, int], set[str]],
    out_tsv: Path,
) -> tuple[int, int]:
    """Write TSV aligned to ``footprints_3.bed`` from a footprint→TF map."""
    out_tsv.parent.mkdir(parents=True, exist_ok=True)
    n_total = 0
    n_with_tf = 0
    with footprints3.open(encoding="utf-8", errors="replace") as fin, out_tsv.open(
        "w", encoding="utf-8"
    ) as fo:
        fo.write(_ANNOTATIONS_HEADER)
        for line in fin:
            parts = line.rstrip("\n").split("\t")
            key = _parse_bed3_key(parts)
            if key is None:
                continue
            n_total += 1
            tfs_hit = ann.get(key, set())
            if tfs_hit:
                n_with_tf += 1
            label = _TF_SEP.join(sorted(tfs_hit))
            fo.write(f"{key[0]}\t{key[1]}\t{key[2]}\t{label}\n")
    return n_total, n_with_tf


def load_tf_hits_from_matched_beds(tmp_base: Path, tfs: list[str]) -> dict[tuple[str, int, int], set[str]]:
    """Map footprint coordinate → set of TF names with at least one motif overlap."""
    ann: dict[tuple[str, int, int], set[str]] = {}
    for tf in tfs:
        bed = matched_footprints_path(tmp_base, tf)
        if not bed.is_file():
            continue
        with bed.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                key = _parse_bed3_key(parts)
                if key is None:
                    continue
                label = parts[4].strip() if len(parts) > 4 and parts[4].strip() else tf
                ann.setdefault(key, set()).add(label)
    return ann


def build_footprint_tf_annotations(
    footprints3: Path,
    tmp_base: Path,
    tfs: list[str],
    out_tsv: Path,
    *,
    ann: dict[tuple[str, int, int], set[str]] | None = None,
) -> tuple[int, int]:
    """
    Write TSV with one row per footprints_3 interval (same order).

    When ``ann`` is provided, write from that map; otherwise load per-TF matched BEDs
    under ``tmp_base`` (debug / legacy ``write_matched_footprints=true``).
    """
    if ann is None:
        ann = load_tf_hits_from_matched_beds(tmp_base, tfs)
    return write_footprint_tf_annotations_from_map(footprints3, ann, out_tsv)
