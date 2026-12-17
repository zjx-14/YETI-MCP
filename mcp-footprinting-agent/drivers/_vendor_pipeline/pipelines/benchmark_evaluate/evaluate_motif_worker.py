"""Process-pool worker for parallel per-TF motif evaluate (pickle-safe)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MotifTfEvalTask:
    tf: str
    fimo_root: str
    chip_bed: str
    tf_list: str
    cache_root: str | None
    use_motif_cache: bool
    footprint_tuples: tuple[tuple[str, int, int, float], ...] = field(default_factory=tuple)
    shard_path: str = ""


def run_motif_tf_eval_task(task: MotifTfEvalTask) -> dict[str, Any] | None:
    """Evaluate one TF; return aggregate fields or None when skipped.

    Prefer ``shard_path`` (read one TF bed). With motif-region cache enabled, skip
    loading the full ChIP index in the worker.
    """
    from pipelines.benchmark_evaluate.evaluate import (
        FootprintInterval,
        _evaluate_one_motif_tf,
        load_chip_index,
    )
    from pipelines.benchmark_evaluate.tf_footprint_shards import read_tf_footprint_shard

    if task.shard_path:
        footprints = read_tf_footprint_shard(Path(task.shard_path))
    else:
        footprints = [
            FootprintInterval(chrom, start, end, score)
            for chrom, start, end, score in task.footprint_tuples
        ]
    if not footprints:
        return None

    chip_bed = Path(task.chip_bed)
    cache_root = Path(task.cache_root) if task.cache_root else None
    chip_index = None
    chip_rows: list[tuple[str, int, int]] = []
    if not task.use_motif_cache or cache_root is None:
        chip_index = load_chip_index(chip_bed)
        if task.tf not in chip_index:
            return None
        chip_rows = chip_index[task.tf]

    return _evaluate_one_motif_tf(
        tf=task.tf,
        fimo_root=Path(task.fimo_root),
        chip_bed=chip_bed,
        tf_list=Path(task.tf_list),
        chip_rows=chip_rows,
        footprints=footprints,
        cache_root=cache_root,
        use_motif_cache=task.use_motif_cache,
        chip_index=chip_index,
    )
