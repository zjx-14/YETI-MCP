"""One-pass annotation×BED invert: per-TF footprint shards for low-memory motif evaluate."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from pipelines.footprint_motif.sample_annotation import _TF_SEP
from pipelines.benchmark_evaluate.evaluate import MAIN_CHR, FootprintInterval

logger = logging.getLogger(__name__)

SHARD_DIR_NAME = "tf_footprint_shards"
INDEX_NAME = "index.tsv"
META_NAME = "meta.json"
_SAFE_TF_RE = re.compile(r"[^\w.\-]+", re.UNICODE)


@dataclass(frozen=True)
class ShardBuildResult:
    shard_dir: Path
    shard_paths: dict[str, Path]
    n_footprints: int
    n_annotation_rows: int
    n_annotated_rows: int


def safe_tf_filename(tf: str) -> str:
    cleaned = _SAFE_TF_RE.sub("_", tf.strip())
    return cleaned or "unknown_tf"


def shard_path_for_tf(shard_dir: Path, tf: str) -> Path:
    return shard_dir / f"{safe_tf_filename(tf)}.bed"


def _path_fingerprint(path: Path) -> dict[str, int | str]:
    st = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
    }


def _write_index(shard_dir: Path, counts: dict[str, int]) -> None:
    lines = ["tf\tn_rows\tshard\n"]
    for tf in sorted(counts):
        lines.append(f"{tf}\t{counts[tf]}\t{shard_path_for_tf(shard_dir, tf).name}\n")
    (shard_dir / INDEX_NAME).write_text("".join(lines), encoding="utf-8")


def _write_meta(
    shard_dir: Path,
    *,
    footprint_bed: Path,
    annotations_tsv: Path,
    n_footprints: int,
    n_annotation_rows: int,
    n_annotated_rows: int,
    n_tfs: int,
) -> None:
    meta = {
        "footprint_bed": _path_fingerprint(footprint_bed),
        "annotations_tsv": _path_fingerprint(annotations_tsv),
        "n_footprints": n_footprints,
        "n_annotation_rows": n_annotation_rows,
        "n_annotated_rows": n_annotated_rows,
        "n_tfs": n_tfs,
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    (shard_dir / META_NAME).write_text(json.dumps(meta, indent=2), encoding="utf-8")


def load_shard_index(shard_dir: Path) -> dict[str, Path]:
    index_path = shard_dir / INDEX_NAME
    if not index_path.is_file():
        return {}
    out: dict[str, Path] = {}
    with index_path.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if first:
                first = False
                if line.startswith("tf\t"):
                    continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3 or not parts[0]:
                continue
            p = shard_dir / parts[2]
            if p.is_file():
                out[parts[0]] = p
    return out


def shards_are_fresh(
    shard_dir: Path,
    *,
    footprint_bed: Path,
    annotations_tsv: Path,
) -> bool:
    meta_path = shard_dir / META_NAME
    index_path = shard_dir / INDEX_NAME
    if not meta_path.is_file() or not index_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    for key, path in (
        ("footprint_bed", footprint_bed),
        ("annotations_tsv", annotations_tsv),
    ):
        saved = meta.get(key) or {}
        try:
            cur = _path_fingerprint(path)
        except OSError:
            return False
        if saved.get("size") != cur["size"] or saved.get("mtime_ns") != cur["mtime_ns"]:
            return False
    return bool(load_shard_index(shard_dir))


def read_tf_footprint_shard(path: Path) -> list[FootprintInterval]:
    """Read one TF shard (chrom/start/end/score), already coord-sorted from build."""
    out: list[FootprintInterval] = []
    if not path.is_file():
        return out
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            score = 0.0
            if len(parts) >= 4:
                try:
                    score = float(parts[3])
                except ValueError:
                    score = 0.0
            chrom = parts[0]
            if chrom not in MAIN_CHR or end <= start:
                continue
            out.append(FootprintInterval(chrom, start, end, score))
    return out


def _parse_bed_line(line: str) -> tuple[str, int, int, float] | None:
    if not line.strip() or line.startswith("#") or line.startswith("track"):
        return None
    parts = line.rstrip("\n").split("\t")
    if len(parts) < 3:
        return None
    try:
        start, end = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    chrom = parts[0]
    if chrom not in MAIN_CHR or end <= start:
        return None
    score = 0.0
    if len(parts) >= 5:
        try:
            score = float(parts[4])
        except ValueError:
            score = 0.0
    return chrom, start, end, score


def _parse_ann_line(line: str) -> tuple[str, int, int, str] | None:
    if not line.strip():
        return None
    parts = line.rstrip("\n").split("\t")
    if len(parts) < 3:
        return None
    try:
        start, end = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    chrom = parts[0]
    if chrom not in MAIN_CHR or end <= start:
        return None
    label = parts[3].strip() if len(parts) >= 4 else ""
    return chrom, start, end, label


def build_tf_footprint_shards(
    *,
    footprint_bed: Path,
    annotations_tsv: Path,
    shard_dir: Path,
) -> ShardBuildResult:
    """
    Stream BED ∥ annotation (row-aligned) and append labeled footprints to per-TF beds.

    Each shard is written in genome order (same as the annotation scan). Peak memory
    is open-file buffers + small counters — not the full by-TF Python graph.
    """
    if shard_dir.exists():
        for p in shard_dir.glob("*.bed"):
            p.unlink()
        for name in (INDEX_NAME, META_NAME):
            q = shard_dir / name
            if q.is_file():
                q.unlink()
    shard_dir.mkdir(parents=True, exist_ok=True)

    handles: dict[str, TextIO[str]] = {}
    counts: dict[str, int] = {}
    n_footprints = 0
    n_annotation_rows = 0
    n_annotated_rows = 0

    def _fh_for(tf: str) -> TextIO[str]:
        h = handles.get(tf)
        if h is None:
            h = shard_path_for_tf(shard_dir, tf).open("w", encoding="utf-8")
            handles[tf] = h
            counts[tf] = 0
        return h

    try:
        with footprint_bed.open(encoding="utf-8", errors="replace") as bed_fh, annotations_tsv.open(
            encoding="utf-8", errors="replace"
        ) as ann_fh:
            first_ann = True
            for bed_line in bed_fh:
                bed = _parse_bed_line(bed_line)
                if bed is None:
                    # BED skips non-main chromosomes (e.g. chrM); drop the paired ann row.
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
                        raise RuntimeError(
                            f"annotation ended before BED at footprint #{n_footprints + 1} "
                            f"({footprint_bed})"
                        )
                    if first_ann:
                        first_ann = False
                        if ann_line.startswith("chr\t"):
                            continue
                    ann = _parse_ann_line(ann_line)
                    if ann is None:
                        continue
                    break

                b_chrom, b_start, b_end, score = bed
                a_chrom, a_start, a_end, label = ann
                if (a_chrom, a_start, a_end) != (b_chrom, b_start, b_end):
                    ref_bed = annotations_tsv.parent / "footprints_scored.bed"
                    raise RuntimeError(
                        "annotation/BED coordinate mismatch at footprint "
                        f"#{n_footprints + 1}: ann={(a_chrom, a_start, a_end)} "
                        f"bed={(b_chrom, b_start, b_end)}. "
                        "Usually stale footprints_scored.bed / annotations vs a newer "
                        f"evaluate BED ({footprint_bed.name}); rebuild motif "
                        f"(delete {ref_bed.name} + annotations) and re-evaluate."
                    )

                n_footprints += 1
                n_annotation_rows += 1
                if not label:
                    continue
                n_annotated_rows += 1
                row = f"{b_chrom}\t{b_start}\t{b_end}\t{score}\n"
                for tf in label.split(_TF_SEP):
                    tf = tf.strip()
                    if not tf:
                        continue
                    _fh_for(tf).write(row)
                    counts[tf] += 1

            for ann_line in ann_fh:
                if first_ann:
                    first_ann = False
                    if ann_line.startswith("chr\t"):
                        continue
                ann = _parse_ann_line(ann_line)
                if ann is None:
                    continue
                if ann[3]:
                    raise RuntimeError(
                        f"annotation has labeled rows after BED ended ({annotations_tsv})"
                    )
    finally:
        for h in handles.values():
            h.close()

    _write_index(shard_dir, counts)
    _write_meta(
        shard_dir,
        footprint_bed=footprint_bed,
        annotations_tsv=annotations_tsv,
        n_footprints=n_footprints,
        n_annotation_rows=n_annotation_rows,
        n_annotated_rows=n_annotated_rows,
        n_tfs=len(counts),
    )
    paths = {tf: shard_path_for_tf(shard_dir, tf) for tf in counts}
    logger.info(
        "Built TF footprint shards: %d footprints, %d annotated rows, %d TFs → %s",
        n_footprints,
        n_annotated_rows,
        len(paths),
        shard_dir,
    )
    return ShardBuildResult(
        shard_dir=shard_dir,
        shard_paths=paths,
        n_footprints=n_footprints,
        n_annotation_rows=n_annotation_rows,
        n_annotated_rows=n_annotated_rows,
    )


def ensure_tf_footprint_shards(
    *,
    footprint_bed: Path,
    annotations_tsv: Path,
    shard_dir: Path,
    force_rebuild: bool = False,
) -> ShardBuildResult:
    if not force_rebuild and shards_are_fresh(
        shard_dir, footprint_bed=footprint_bed, annotations_tsv=annotations_tsv
    ):
        paths = load_shard_index(shard_dir)
        meta = json.loads((shard_dir / META_NAME).read_text(encoding="utf-8"))
        logger.info(
            "Reusing TF footprint shards (%d TFs): %s",
            len(paths),
            shard_dir,
        )
        return ShardBuildResult(
            shard_dir=shard_dir,
            shard_paths=paths,
            n_footprints=int(meta.get("n_footprints") or 0),
            n_annotation_rows=int(meta.get("n_annotation_rows") or 0),
            n_annotated_rows=int(meta.get("n_annotated_rows") or 0),
        )
    return build_tf_footprint_shards(
        footprint_bed=footprint_bed,
        annotations_tsv=annotations_tsv,
        shard_dir=shard_dir,
    )
