"""Prefer a sorted FIMO BED over parsing every ``fimo.tsv``.

The pipeline ``load_fimo_hits`` reads TSV only. This wrapper stays outside
``_vendor_pipeline`` so ``evaluate.py`` can be replaced wholesale.
``evaluate_cli`` installs it before ``run_evaluation``, which is also before
``motif_region_cache`` binds ``load_fimo_hits``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def install(evaluate_mod: Any) -> None:
    original = evaluate_mod.load_fimo_hits

    def load_fimo_hits(fimo_root: Path, tf: str):
        from pipelines.footprint_motif.fimo_bed_cache import sorted_bed_path
        from pipelines.footprint_motif.interval_intersect import load_fimo_bed6

        bed = sorted_bed_path(fimo_root, tf)
        if bed.is_file() and bed.stat().st_size > 0:
            return [
                evaluate_mod.MotifHit(h.chrom, h.start, h.end, h.motif_id)
                for h in load_fimo_bed6(bed)
            ]
        return original(fimo_root, tf)

    evaluate_mod.load_fimo_hits = load_fimo_hits
