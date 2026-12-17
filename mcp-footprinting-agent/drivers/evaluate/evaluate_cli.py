#!/usr/bin/env python3
"""Footprint evaluation (AUPRC vs a ChIP ground truth) — CLI over the vendored pipeline.

Calls ``pipelines.benchmark_evaluate.evaluate.run_evaluation`` unmodified (vendored
verbatim under drivers/_vendor_pipeline), so the metrics are the benchmark's own.

Before scoring, prepares inputs via ``evaluate_prepare``:
  - resolves / builds ``footprints_scored.bed``
  - optional ``--min-score`` (PIQ purity, CENTIPEDE/msCentipede posterior)
  - optional ``--filter-peaks`` + ``--peaks`` (Neph DHS / FLR DHS)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# _lib carries score_hooks.py (per-caller column-5 direction). run_evaluate.sh puts
# it on PYTHONPATH; this keeps the module importable when invoked directly too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))

import fimo_bed_hits  # noqa: E402


def confirmed_annotation(path: Path | None, caller: str) -> Path | None:
    """Return the TF TSV only when the shared manifest check accepts it."""
    import motif_annotation
    accepted = motif_annotation.accept_tf_annotation(path, caller)
    if path is not None and accepted is None:
        sys.stderr.write(
            "[evaluate] annotation rejected — per-TF AUPRC will be skipped\n")
    return accepted
import score_hooks  # noqa: E402
from evaluate_prepare import prepare_evaluate_inputs
from pipelines.benchmark_evaluate.evaluate import read_hint_bed, run_evaluation


def main() -> int:
    p = argparse.ArgumentParser(description="Evaluate footprints against a ChIP ground truth")
    p.add_argument("--footprint-bed", required=True, type=Path)
    p.add_argument("--chip-bed", required=True, type=Path,
                   help="ChIP ground truth BED; col4 carries the TF name")
    p.add_argument("--fimo-root", required=True, type=Path,
                   help="FIMO tree: <root>/<TF>/<MOTIF_AC>/fimo.tsv")
    p.add_argument("--tf-list", required=True, type=Path)
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--motif-annotations-tsv", type=Path, default=None,
                   help="footprint_tf_annotations.tsv from the motif stage; "
                        "without it only the global AUPRC is computed")
    p.add_argument("--cache-root", type=Path, default=None,
                   help="reuse/store the merged FIMO∩ChIP ground truth here")
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--no-motif-cache", action="store_true")
    p.add_argument("--footprint-score-kind", default=None,
                   help="recorded in metrics.json (e.g. 'posterior', 'neg_fos')")
    p.add_argument("--peaks", type=Path, default=None,
                   help="sample peaks/narrowPeak for DHS-in-peak evaluate filter")
    p.add_argument("--filter-peaks", action="store_true",
                   help="keep only footprints overlapping --peaks (Neph/FLR default)")
    p.add_argument("--min-score", type=float, default=None,
                   help="keep rows with col5 >= this (PIQ purity / posterior defaults)")
    p.add_argument("--caller", default="",
                   help="caller name recorded in filter_meta / metrics")
    args = p.parse_args()

    # --- per-caller score direction -------------------------------------------
    # The vendored core ranks footprints by raw column 5 (higher = stronger).
    # Wellington's column 5 is a log p-value where MORE NEGATIVE is stronger, so
    # without this hook its strongest calls rank last and the AUPRC comes out
    # inverted. Upstream does not call the core unmodified either: it loads
    # pipelines/wellington_benchmark/evaluate.py, which installs exactly these two
    # hooks before delegating. Vendoring only the core dropped that wrapper.
    #
    # Resolved from --caller when supplied, else from the sibling summary that the
    # motif stage (or the caller's own run dir) recorded next to the BED. That
    # fallback is what fires in practice: run_downstream did not expose a caller
    # argument, so this stage's --caller arrived empty.
    # See drivers/_lib/score_hooks.py.
    import pipelines.benchmark_evaluate.evaluate as _core_eval
    # Sorted FIMO BED shortcut lives here, not in the vendored evaluate.py,
    # so that file stays on the replace list in sync_manifest.txt.
    fimo_bed_hits.install(_core_eval)

    # The caller name may have arrived as an argument or, more often, not at all —
    # run_downstream did not expose one for a long time, so `--caller` is empty in
    # practice. Recover it from the provenance chain so metrics.json can still
    # record WHAT column 5 was (score_kind), not only which way to rank it.
    recorded_caller = args.caller or score_hooks.caller_from_summary(args.footprint_bed)

    direction = score_hooks.resolve_direction(recorded_caller, args.footprint_bed)
    _core_eval.footprint_rank_score = score_hooks.rank_for_direction(direction)
    _core_eval.footprint_overlap = score_hooks.overlap()
    if args.footprint_score_kind is None:
        args.footprint_score_kind = score_hooks.score_kind(recorded_caller)
    if direction == score_hooks.LOWER_IS_STRONGER:
        sys.stderr.write(
            f"[evaluate] column 5 is stronger when more negative (log p-value). "
            f"A negative value is negated once for ranking; a non-negative value "
            f"already stored in footprints_scored.bed is left unchanged. "
            f"(caller={recorded_caller or 'unknown'!r}, "
            f"score_kind={args.footprint_score_kind!r})\n")

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%S")

    ann = confirmed_annotation(args.motif_annotations_tsv, str(recorded_caller or ""))

    args.outdir.mkdir(parents=True, exist_ok=True)
    prepared = prepare_evaluate_inputs(
        footprint_bed=args.footprint_bed.resolve(),
        outdir=args.outdir.resolve(),
        annotations_tsv=ann.resolve() if ann is not None else None,
        peaks_path=args.peaks.resolve() if args.peaks and args.peaks.is_file() else None,
        filter_peaks=bool(args.filter_peaks),
        min_score=args.min_score,
        caller=str(args.caller or ""),
    )

    payload = run_evaluation(
        footprint_bed=prepared.footprint_bed.resolve(),
        chip_bed=args.chip_bed.resolve(),
        fimo_root=args.fimo_root.resolve(),
        tf_list=args.tf_list.resolve(),
        motif_annotations_tsv=(
            prepared.annotations_tsv.resolve()
            if prepared.annotations_tsv is not None
            else None
        ),
        out_dir=args.outdir.resolve(),
        cache_root=args.cache_root.resolve() if args.cache_root else None,
        evaluate_tf_workers=max(1, int(args.threads)),
        use_motif_cache=not args.no_motif_cache,
        footprint_score_kind=args.footprint_score_kind,
        read_bed=(
            (lambda path: [fp for fp in read_hint_bed(path) if fp.score > 0.0])
            if score_hooks.drops_nonpositive_scores(args.caller)
            else None
        ),
    )
    if isinstance(payload, dict) and prepared.filter_meta:
        payload = dict(payload)
        payload["evaluate_prepare"] = prepared.filter_meta
        if "dhs_filter" in prepared.filter_meta:
            payload["dhs_filter_meta"] = prepared.filter_meta["dhs_filter"]
        metrics_path = args.outdir / "metrics.json"
        if metrics_path.is_file():
            metrics_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    keys = ("n_footprints", "n_footprints_annotated", "auprc_per_tf",
            "auprc_per_tf_median", "n_tfs_per_tf_evaluated", "n_tfs_evaluated",
            "auprc_global")
    print("[evaluate] " + " ".join(
        f"{k}={payload.get(k)}" for k in keys if k in payload and payload.get(k) is not None))
    print(f"[evaluate] metrics -> {args.outdir / 'metrics.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
