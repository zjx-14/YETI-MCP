#!/usr/bin/env python3
"""Prepare evaluate inputs: scored BED + optional DHS / score filters.

Pipeline parity defaults (config.global.toml):
  - Neph / FLR: footprints must overlap sample peaks (DHS filter)
  - PIQ: purity >= 0.7
  - CENTIPEDE / msCentipede: posterior >= 0.5

Writes under ``<outdir>/eval_inputs/`` when any filter runs; otherwise returns the
resolved scored BED + annotations unchanged.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_LIB = Path(__file__).resolve().parent.parent / "_lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
import score_hooks  # noqa: E402

from pipelines.benchmark_evaluate.peak_filter import (
    filter_bed_by_peaks,
    filter_footprints_and_annotations,
    write_filter_meta,
)
from pipelines.footprint_motif.evaluate_bed import (
    SCORED_BED_NAME,
    build_scored_bed,
    footprints_bed_ann_row_aligned,
)

# Prefer shared names when imported via drivers/_lib on PYTHONPATH
try:
    from artifact_paths import (  # type: ignore[import-not-found]
        ANNOTATIONS_NAME,
        EVAL_INPUTS_SUBDIR,
        FILTER_META_NAME,
        SCORED_BED_NAME as _SCORED,
        resolve_scored_bed_candidate,
    )
except ImportError:  # pragma: no cover
    ANNOTATIONS_NAME = "footprint_tf_annotations.tsv"
    EVAL_INPUTS_SUBDIR = "eval_inputs"
    FILTER_META_NAME = "filter_meta.json"
    _SCORED = SCORED_BED_NAME

    def resolve_scored_bed_candidate(path: Path) -> Path:
        return path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedEvaluateInputs:
    footprint_bed: Path
    annotations_tsv: Path | None
    filter_meta: dict
    filtered: bool


def _filter_by_min_score(
    *,
    footprint_bed: Path,
    annotations_tsv: Path | None,
    min_score: float,
    filtered_bed: Path,
    filtered_ann: Path | None,
) -> tuple[int, int]:
    """Keep rows with col5 >= min_score; preserve row alignment when annotations given."""
    filtered_bed.parent.mkdir(parents=True, exist_ok=True)
    n_total = n_keep = 0
    if annotations_tsv is None or not annotations_tsv.is_file():
        with footprint_bed.open(encoding="utf-8", errors="replace") as src, filtered_bed.open(
            "w", encoding="utf-8"
        ) as out:
            for line in src:
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3:
                    continue
                n_total += 1
                try:
                    score = float(parts[4]) if len(parts) >= 5 else 0.0
                except ValueError:
                    score = 0.0
                if score >= min_score:
                    out.write(line if line.endswith("\n") else line + "\n")
                    n_keep += 1
        return n_total, n_keep

    assert filtered_ann is not None
    with footprint_bed.open(encoding="utf-8", errors="replace") as bed_fh, annotations_tsv.open(
        encoding="utf-8", errors="replace"
    ) as ann_fh, filtered_bed.open("w", encoding="utf-8") as out_bed, filtered_ann.open(
        "w", encoding="utf-8"
    ) as out_ann:
        first_ann = True
        for bed_line in bed_fh:
            if not bed_line.strip():
                continue
            parts = bed_line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            while True:
                ann_line = ann_fh.readline()
                if not ann_line:
                    raise RuntimeError(
                        f"annotation ended before BED at row {n_total + 1}"
                    )
                if first_ann and ann_line.startswith("chr\t"):
                    first_ann = False
                    out_ann.write(ann_line if ann_line.endswith("\n") else ann_line + "\n")
                    continue
                first_ann = False
                break
            n_total += 1
            try:
                score = float(parts[4]) if len(parts) >= 5 else 0.0
            except ValueError:
                score = 0.0
            if score >= min_score:
                out_bed.write(bed_line if bed_line.endswith("\n") else bed_line + "\n")
                out_ann.write(ann_line if ann_line.endswith("\n") else ann_line + "\n")
                n_keep += 1
    return n_total, n_keep


def ensure_scored_for_evaluate(
    footprint_bed: Path,
    *,
    work_scratch: Path,
    caller: str = "",
) -> Path:
    """Return a scored BED path; build one if the input is a caller / BED3 export.

    Duplicate intervals keep the stronger raw column 5 for this caller
    (Wellington: more negative log-p). The scored BED stores that winner already
    negated, matching ``pipelines/wellington_benchmark/scored_bed.py``.
    """
    resolved = resolve_scored_bed_candidate(footprint_bed)
    if resolved.name == _SCORED and resolved.is_file() and resolved.stat().st_size > 0:
        with resolved.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith("#"):
                    continue
                if len(line.split("\t")) >= 5:
                    return resolved
                break
    out = work_scratch / _SCORED
    if out.is_file() and out.stat().st_size > 0:
        return out
    direction = score_hooks.resolve_direction(caller, footprint_bed)
    build_scored_bed(
        caller_bed=footprint_bed,
        out_bed=out,
        score_better=score_hooks.wins_for_direction(direction),
        emit_score=score_hooks.emit_for_direction(direction),
    )
    (work_scratch / f"{Path(_SCORED).stem}.summary.json").write_text(
        json.dumps(
            {
                "score": {
                    "direction": direction,
                    "caller": caller or None,
                    "source": "evaluate_prepare.ensure_scored_for_evaluate",
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return out


def prepare_evaluate_inputs(
    *,
    footprint_bed: Path,
    outdir: Path,
    annotations_tsv: Path | None = None,
    peaks_path: Path | None = None,
    filter_peaks: bool = False,
    min_score: float | None = None,
    caller: str = "",
) -> PreparedEvaluateInputs:
    """Resolve scored BED, optionally DHS-filter and/or score-threshold, return paths."""
    scratch = outdir / EVAL_INPUTS_SUBDIR
    scratch.mkdir(parents=True, exist_ok=True)

    scored = ensure_scored_for_evaluate(
        footprint_bed, work_scratch=scratch, caller=caller
    )
    ann = annotations_tsv if annotations_tsv and annotations_tsv.is_file() else None

    if ann is not None and ann.parent.name != "annotation" and not footprints_bed_ann_row_aligned(scored, ann):
        # A canonical annotation/ table was already provenance-checked. Do not
        # replace it with a sibling TSV. Other tables may still use a row-aligned sibling.
        sibling = scored.parent / ANNOTATIONS_NAME
        if sibling.is_file() and footprints_bed_ann_row_aligned(scored, sibling):
            logger.warning(
                "Using %s (row-aligned to scored) instead of %s", sibling, ann
            )
            ann = sibling
        else:
            logger.warning(
                "annotation/BED not row-aligned (%s vs %s); evaluate may abort",
                ann,
                scored,
            )

    meta: dict = {
        "caller": caller or None,
        "source_footprint_bed": str(footprint_bed),
        "resolved_scored_bed": str(scored),
        "filter_peaks": bool(filter_peaks),
        "min_score": min_score,
        "prepared_at": datetime.now(timezone.utc).isoformat(),
    }
    current_bed = scored
    current_ann = ann
    filtered = False

    if score_hooks.drops_nonpositive_scores(caller):
        pos_bed = scratch / "score_gt_0.bed"
        pos_ann = scratch / "score_gt_0.ann.tsv" if current_ann else None
        n_total, n_keep = _filter_by_min_score(
            footprint_bed=current_bed,
            annotations_tsv=current_ann,
            min_score=1e-300,
            filtered_bed=pos_bed,
            filtered_ann=pos_ann,
        )
        meta["drop_nonpositive"] = {
            "n_total": n_total,
            "n_keep": n_keep,
            "n_drop": n_total - n_keep,
        }
        current_bed = pos_bed
        if pos_ann is not None:
            current_ann = pos_ann
        filtered = True

    if min_score is not None and float(min_score) > 0:
        score_bed = scratch / f"score_ge_{float(min_score):g}.bed"
        score_ann = scratch / f"score_ge_{float(min_score):g}.ann.tsv" if current_ann else None
        n_total, n_keep = _filter_by_min_score(
            footprint_bed=current_bed,
            annotations_tsv=current_ann,
            min_score=float(min_score),
            filtered_bed=score_bed,
            filtered_ann=score_ann,
        )
        meta["score_filter"] = {
            "min_score": float(min_score),
            "n_total": n_total,
            "n_keep": n_keep,
            "n_drop": n_total - n_keep,
        }
        logger.info(
            "score filter (>=%g): kept %d/%d -> %s",
            float(min_score),
            n_keep,
            n_total,
            score_bed,
        )
        current_bed = score_bed
        if score_ann is not None:
            current_ann = score_ann
        filtered = True

    if filter_peaks:
        if peaks_path is None or not peaks_path.is_file():
            raise FileNotFoundError(
                "filter_peaks=True requires an existing --peaks BED "
                f"(got {peaks_path!r})"
            )
        peak_bed = scratch / SCORED_BED_NAME
        peak_ann = scratch / ANNOTATIONS_NAME
        if current_ann is not None:
            n_total, n_in, n_out = filter_footprints_and_annotations(
                footprint_bed=current_bed,
                annotations_tsv=current_ann,
                peaks_path=peaks_path,
                filtered_bed=peak_bed,
                filtered_ann=peak_ann,
            )
            current_ann = peak_ann
        else:
            n_total, n_in, n_out = filter_bed_by_peaks(
                footprint_bed=current_bed,
                peaks_path=peaks_path,
                filtered_bed=peak_bed,
            )
        write_filter_meta(
            out_dir=scratch,
            peaks_path=peaks_path,
            source_footprint_bed=current_bed,
            n_total=n_total,
            n_in=n_in,
        )
        meta["dhs_filter"] = {
            "peaks": str(peaks_path),
            "n_total": n_total,
            "n_in_peak": n_in,
            "n_out_peak": n_out,
            "frac_in_peak": (n_in / n_total) if n_total else 0.0,
        }
        logger.info(
            "DHS/peaks filter: %d/%d in peaks (%.1f%%) -> %s",
            n_in,
            n_total,
            100.0 * meta["dhs_filter"]["frac_in_peak"],
            peak_bed,
        )
        current_bed = peak_bed
        filtered = True

    if filtered:
        # Canonical names inside eval_inputs for consumers / debugging
        final_bed = scratch / SCORED_BED_NAME
        if current_bed.resolve() != final_bed.resolve():
            shutil.copy2(current_bed, final_bed)
            current_bed = final_bed
        if current_ann is not None:
            final_ann = scratch / ANNOTATIONS_NAME
            if current_ann.resolve() != final_ann.resolve():
                shutil.copy2(current_ann, final_ann)
                current_ann = final_ann
        meta_path = scratch / FILTER_META_NAME
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        meta["filter_meta_path"] = str(meta_path)

    return PreparedEvaluateInputs(
        footprint_bed=current_bed,
        annotations_tsv=current_ann,
        filter_meta=meta,
        filtered=filtered,
    )
