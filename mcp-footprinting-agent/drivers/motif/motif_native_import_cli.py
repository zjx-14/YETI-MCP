#!/usr/bin/env python3
"""Native motif import for motif-informed callers (no second FIMO pass).

Mirrors pipelines/*_benchmark/*_import.py for the MCP flat layout: the caller
``footprints.bed`` must carry a motif or TF label in column 4 (and a score in
column 5). Writes the same evaluate-facing artifacts as the FIMO motif stage:

    footprints_scored.bed
    footprints_3.bed              (BED3 alias of scored coords)
    footprint_tf_annotations.tsv  (row-aligned)
    tf_footprint_counts.tsv
    motif_summary.json

Label modes:
  motif   — map col4 through FIMO accession / JASPAR-style labels (TOBIAS, PIQ, …)
  tf      — col4 is already a TF symbol (BinDNase)
  tf_motif — col4 is ``TF;…`` (MILLIPEDE-style); TF is the part before ``;``
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))
import score_hooks  # noqa: E402

from motif_label import (  # type: ignore[import-not-found]
    build_canonical_tf_map,
    build_motif_accession_to_tf,
    motif_label_to_tf,
)

from pipelines.benchmark_evaluate.evaluate import MAIN_CHR
from pipelines.footprint_motif.evaluate_bed import SCORED_BED_NAME
from pipelines.footprint_motif.sample_annotation import FOOTPRINT_TF_ANNOTATIONS_NAME
from pipelines.trace.tf_list import build_effective_tf_list, read_tf_lines

TF_COUNTS_HEADER = "tf\tn_footprints_annotated\tn_overlap_rows\tstatus\n"
ANNOTATIONS_HEADER = "chr\tstart\tend\tannotated_tfs\n"


def _resolve_tf(
    label: str, mode: str, canon: dict[str, str], acc_to_tf: dict[str, str]
) -> str | None:
    raw = str(label or "").strip()
    if not raw or raw == ".":
        return None
    if mode == "tf":
        return canon.get(raw.upper())
    if mode == "tf_motif":
        head = raw.split(";", 1)[0].strip()
        return canon.get(head.upper()) if head else None
    return motif_label_to_tf(raw, canon, acc_to_tf)


def main() -> int:
    p = argparse.ArgumentParser(description="Native TF import from labeled footprint BED")
    p.add_argument("--footprint-bed", required=True, type=Path)
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument(
        "--fimo-root",
        type=Path,
        default=None,
        help="required for --label-mode motif (accession → TF)",
    )
    p.add_argument("--tf-list", required=True, type=Path)
    p.add_argument("--label-mode", choices=("motif", "tf", "tf_motif"), default="motif")
    p.add_argument("--caller", default="", help="recorded in motif_summary.json")
    args = p.parse_args()

    outdir: Path = args.outdir
    outdir.mkdir(parents=True, exist_ok=True)
    bed = args.footprint_bed
    if not bed.is_file():
        sys.stderr.write(f"[motif-import] footprint BED not found: {bed}\n")
        return 1

    effective = build_effective_tf_list(
        args.tf_list.resolve(), outdir / "tf_list.effective.txt"
    )
    tfs = read_tf_lines(effective)
    canon = build_canonical_tf_map(tfs)
    acc_to_tf: dict[str, str] = {}
    if args.label_mode == "motif":
        if args.fimo_root is None or not args.fimo_root.is_dir():
            sys.stderr.write(
                "[motif-import] --fimo-root directory required for --label-mode motif\n"
            )
            return 1
        acc_to_tf = build_motif_accession_to_tf(args.fimo_root.resolve(), tfs)

    scored = outdir / SCORED_BED_NAME
    ann_path = outdir / FOOTPRINT_TF_ANNOTATIONS_NAME
    counts_path = outdir / "tf_footprint_counts.tsv"
    bed3 = outdir / "footprints_3.bed"

    tf_counter: Counter[str] = Counter()
    n_rows = 0
    n_with = 0
    n_unmapped = 0
    direction = score_hooks.resolve_direction(args.caller, bed)
    wins = score_hooks.wins_for_direction(direction)
    emit = score_hooks.emit_for_direction(direction)
    # One representative score per interval (Wellington: most negative col5 wins).
    # TF labels on the same interval are merged so annotations stay row-aligned.
    best: dict[tuple[str, int, int], float] = {}
    tfs_at: dict[tuple[str, int, int], set[str]] = {}

    with bed.open(encoding="utf-8", errors="replace") as src:
        for line_no, line in enumerate(src, start=1):
            s = line.strip()
            if not s or s.startswith(("#", "track", "browser")):
                continue
            fields = s.split("\t")
            if len(fields) < 5:
                sys.stderr.write(
                    f"[motif-import] row {line_no}: need >=5 columns "
                    f"(chrom start end label score)\n"
                )
                return 1
            chrom, start_s, end_s, label, score_s = (
                fields[0],
                fields[1],
                fields[2],
                fields[3],
                fields[4],
            )
            if chrom not in MAIN_CHR:
                continue
            try:
                start, end = int(start_s), int(end_s)
                score = float(score_s)
            except ValueError:
                sys.stderr.write(f"[motif-import] row {line_no}: invalid coords/score\n")
                return 1
            if end <= start:
                continue
            key = (chrom, start, end)
            prev = best.get(key)
            if prev is None or wins(score, prev):
                best[key] = score
            tf = _resolve_tf(label, args.label_mode, canon, acc_to_tf)
            if tf:
                tfs_at.setdefault(key, set()).add(tf)

    with scored.open("w", encoding="utf-8") as fp_out, ann_path.open(
        "w", encoding="utf-8"
    ) as ann_out, bed3.open("w", encoding="utf-8") as bed3_out:
        ann_out.write(ANNOTATIONS_HEADER)
        for chrom, start, end in sorted(best, key=lambda k: (k[0], k[1], k[2])):
            score = best[(chrom, start, end)]
            if emit is not None:
                score = emit(score)
            labels = sorted(tfs_at.get((chrom, start, end), ()))
            fp_out.write(f"{chrom}\t{start}\t{end}\t.\t{score:.8g}\n")
            bed3_out.write(f"{chrom}\t{start}\t{end}\n")
            if labels:
                for tf in labels:
                    tf_counter[tf] += 1
                ann_out.write(f"{chrom}\t{start}\t{end}\t{'，'.join(labels)}\n")
                n_with += 1
            else:
                ann_out.write(f"{chrom}\t{start}\t{end}\t\n")
                n_unmapped += 1
            n_rows += 1

    with counts_path.open("w", encoding="utf-8") as fh:
        fh.write(TF_COUNTS_HEADER)
        for tf in sorted(tf_counter):
            n = tf_counter[tf]
            fh.write(f"{tf}\t{n}\t{n}\tok\n")

    summary = {
        "footprint_bed": str(bed),
        "footprints_scored": str(scored),
        "annotation_source": "native_import",
        "caller": args.caller or None,
        "label_mode": args.label_mode,
        "n_footprints": n_rows,
        "n_footprints_with_tf": n_with,
        "n_unmapped_labels": n_unmapped,
        "n_tf_total": len(tf_counter),
        "annotations_tsv": str(ann_path),
        "written_at": datetime.now(timezone.utc).isoformat(),
        "score_direction": direction,
    }
    (outdir / "motif_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    (outdir / f"{SCORED_BED_NAME.rsplit('.', 1)[0]}.summary.json").write_text(
        json.dumps(
            {
                "score": {
                    "direction": direction,
                    "caller": args.caller or None,
                    "source": "motif_native_import_cli",
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        f"[motif-import] {n_with}/{n_rows} labeled footprints "
        f"({len(tf_counter)} TFs, {n_unmapped} unmapped) -> {ann_path}"
    )
    if n_rows == 0:
        sys.stderr.write("[motif-import] WARNING: no MAIN_CHR rows written\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
