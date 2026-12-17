#!/usr/bin/env python3
"""Footprint x FIMO motif annotation — CLI over the vendored pipeline modules.

Port of pipelines/footprint_motif/worker.py's annotation path, reduced to the
single-sample case the MCP needs (the benchmark's resume/shard/Slurm machinery is
dropped; the scoring code itself is the vendored original, unmodified).

Flow, same as the pipeline motif-agnostic path:
    footprint BED -> footprints_scored.bed (best col5 per interval, sorted)
    per TF: FIMO hits x footprints intersect        (annotate_tfs_native_batch)
    merge TF hits per footprint coordinate          (merge_tf_footprint_keys)
    write footprint_tf_annotations.tsv              (aligned to footprints_scored.bed)

Also writes footprints_3.bed (BED3 coords only) for older consumers that still
look for that name. Evaluate should prefer footprints_scored.bed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# _lib carries score_hooks.py (per-caller column-5 direction). run_motif.sh puts
# it on PYTHONPATH, but this module is also invoked directly (tests, ad-hoc runs),
# so it locates _lib itself rather than depending on the caller getting that right.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))

import score_hooks  # noqa: E402
from pipelines.benchmark_evaluate.evaluate import MAIN_CHR
from pipelines.footprint_motif.batch_annotate import annotate_tfs_native_batch
from pipelines.footprint_motif.evaluate_bed import SCORED_BED_NAME, build_scored_bed
from pipelines.footprint_motif.sample_annotation import (
    FOOTPRINT_TF_ANNOTATIONS_NAME,
    merge_tf_footprint_keys,
    write_footprint_tf_annotations_from_map,
)
from pipelines.trace.tf_list import build_effective_tf_list, read_tf_lines

from fimo_ma_filter import filter_tfs_by_motif_accessions, load_motif_accessions


def _filter_main_chr_bed(src: Path, dst: Path) -> int:
    """Copy BED rows on MAIN_CHR only (MCP evaluate parity)."""
    n = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open(encoding="utf-8", errors="replace") as fin, dst.open(
        "w", encoding="utf-8"
    ) as fout:
        for line in fin:
            s = line.strip()
            if not s or s.startswith(("#", "track", "browser")):
                continue
            parts = s.split("\t")
            if len(parts) < 3 or parts[0] not in MAIN_CHR:
                continue
            fout.write(line if line.endswith("\n") else line + "\n")
            n += 1
    return n


def _write_bed3_from_scored(scored: Path, out_bed3: Path) -> int:
    n = 0
    with scored.open(encoding="utf-8", errors="replace") as fin, out_bed3.open(
        "w", encoding="utf-8"
    ) as fout:
        for line in fin:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            fout.write(f"{parts[0]}\t{parts[1]}\t{parts[2]}\n")
            n += 1
    return n


def main() -> int:
    p = argparse.ArgumentParser(description="Annotate footprints with TF motifs (FIMO)")
    p.add_argument("--footprint-bed", required=True, type=Path)
    p.add_argument("--fimo-root", required=True, type=Path,
                   help="FIMO tree: <root>/<TF>/<MOTIF_AC>/fimo.tsv")
    p.add_argument("--motif-db", required=True, type=Path,
                   help="TRANSFAC/JASPAR motif file used to resolve a TF's motif id")
    p.add_argument("--tf-list", required=True, type=Path,
                   help="one TF per line; names must match the FIMO subdirectory names")
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--fimo-top", type=int, default=0,
                   help="keep only the top N FIMO hits per TF by score (0 = keep all)")
    p.add_argument("--write-matched", action="store_true",
                   help="also keep per-TF <TF>_matched_footprints.bed under tmp/")
    p.add_argument("--caller", default="",
                   help="caller name; selects the column-5 direction when picking "
                        "the representative score per interval (wellington's score "
                        "is stronger when more negative)")
    p.add_argument(
        "--motif-accessions",
        type=Path,
        default=None,
        help="Optional ChIP MA allowlist (one JASPAR accession per line); "
        "same filter as drivers/mpbs/run_mpbs_peak.py",
    )
    args = p.parse_args()

    outdir: Path = args.outdir
    outdir.mkdir(parents=True, exist_ok=True)

    if not args.fimo_root.is_dir():
        sys.stderr.write(f"[motif] FIMO root not found: {args.fimo_root}\n")
        return 1

    effective = build_effective_tf_list(args.tf_list.resolve(),
                                        outdir / "tf_list.effective.txt")
    tfs = read_tf_lines(effective)
    allow_ma = load_motif_accessions(args.motif_accessions)
    tfs = filter_tfs_by_motif_accessions(args.fimo_root.resolve(), tfs, allow_ma)
    if allow_ma:
        (outdir / "motif_accessions.allowlist.txt").write_text(
            "\n".join(sorted(allow_ma)) + "\n", encoding="utf-8"
        )
    print(f"[motif] {len(tfs)} TFs")

    filtered = outdir / "_caller_mainchr.bed"
    n_filt = _filter_main_chr_bed(args.footprint_bed, filtered)
    print(f"[motif] {n_filt} MAIN_CHR rows from {args.footprint_bed}")

    scored = outdir / SCORED_BED_NAME
    # One row is kept per (chrom,start,end), so which row wins decides the score
    # the whole evaluation is ranked on. The default comparison is `new > old`,
    # which for Wellington (log p-value, more negative = stronger) keeps the
    # WEAKEST score of a duplicated interval. Measured on a real K562 run: 127
    # duplicated intervals out of 44178 rows.
    #
    # The direction comes from --caller when supplied, else from the
    # footprints.summary.json that finalize_outputs.py wrote next to the caller's
    # BED — which is the path that actually fires, because run_downstream did not
    # expose a caller argument.
    direction = score_hooks.resolve_direction(args.caller, args.footprint_bed)
    n_fp = build_scored_bed(
        caller_bed=filtered,
        out_bed=scored,
        score_better=score_hooks.wins_for_direction(direction),
        emit_score=score_hooks.emit_for_direction(direction),
    )
    if direction == score_hooks.LOWER_IS_STRONGER:
        print(f"[motif] column 5 is stronger when more negative "
              f"(caller={args.caller or 'from footprints.summary.json'}): keeping "
              f"the most negative raw score and storing its negation")
    print(f"[motif] {n_fp} footprints -> {scored}")
    # Record the direction — and the caller, when the chain knows it — next to the
    # scored BED so the evaluate stage (whose input is THIS bed, not the caller's)
    # resolves the same semantics without being told the caller name. The caller is
    # what lets evaluate record the score KIND, not just the ranking direction.
    recorded_caller = args.caller or score_hooks.caller_from_summary(args.footprint_bed)
    (outdir / f"{scored.stem}.summary.json").write_text(
        json.dumps({"score": {"direction": direction,
                              "caller": recorded_caller or None,
                              "source": "footprint_motif.motif_annotate_cli"}},
                   indent=2) + "\n", encoding="utf-8")
    footprints3 = outdir / "footprints_3.bed"
    _write_bed3_from_scored(scored, footprints3)
    if n_fp == 0:
        sys.stderr.write("[motif] footprint BED is empty after MAIN_CHR / scored filter\n")

    tmp_base = outdir / "tmp"
    tmp_base.mkdir(parents=True, exist_ok=True)
    rows = annotate_tfs_native_batch(
        tfs=tfs,
        footprints3=scored,
        fimo_root=args.fimo_root.resolve(),
        motif_transfac=args.motif_db.resolve(),
        fimo_top=int(args.fimo_top),
        method="twopointer",
        chr_workers=1,
        tf_workers=max(1, int(args.threads)),
        tmp_base=tmp_base,
        write_matched=bool(args.write_matched),
        skip_on_empty=True,
    )

    ann: dict[tuple[str, int, int], set[str]] = {}
    for row in rows:
        tf = str(row.get("tf") or "")
        if tf:
            merge_tf_footprint_keys(ann, tf, row.get("footprint_keys") or [])

    out_tsv = outdir / FOOTPRINT_TF_ANNOTATIONS_NAME
    n_total, n_with_tf = write_footprint_tf_annotations_from_map(scored, ann, out_tsv)

    counts = outdir / "tf_overlap_counts.tsv"
    with counts.open("w", encoding="utf-8") as fh:
        fh.write("tf\tstatus\tn_footprints_annotated\tn_overlap_rows\tmessage\n")
        for row in rows:
            message = str(row.get("message") or "").replace("\t", " ").replace("\n", " ")
            fh.write("{}\t{}\t{}\t{}\t{}\n".format(
                row.get("tf", ""), row.get("status", ""),
                row.get("n_footprints_annotated", 0), row.get("n_overlap_rows", 0),
                message))

    summary = {
        "footprint_bed": str(args.footprint_bed),
        "footprints_scored": str(scored),
        "annotation_source": "fimo_intersect",
        "n_tfs": len(tfs),
        "n_tfs_ok": sum(1 for r in rows if r.get("status") == "ok"),
        "n_tfs_skipped_empty": sum(1 for r in rows if r.get("status") == "skipped_empty"),
        "n_tfs_error": sum(1 for r in rows if r.get("status") == "error"),
        "n_footprints": n_total,
        "n_footprints_with_tf": n_with_tf,
        "annotations_tsv": str(out_tsv),
    }
    (outdir / "motif_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[motif] {n_with_tf}/{n_total} footprints annotated -> {out_tsv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
