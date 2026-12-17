#!/usr/bin/env python3
"""Readable results summary for one finished MCP footprint run.

Writes three artifacts under ``outdir`` (default ``{run_dir}/results_summary``):

* ``tables/`` — TSV behind every panel, including rows the figure truncates
* ``figures/`` — PNG and PDF, one pair per panel
* ``SUMMARY.md`` and ``summary.html`` — short conclusions, the Q-table
  confirmation tables, and the figures inserted by relative path

Panels that the run did not produce are left out and named in ``manifest.json``.
TF ranks default to the top 10; phenotype-linked cell types default to the top 3.
Cell-type count bars and length violins default to the 10 most and 10 fewest footprints.
"""

from __future__ import annotations

import argparse
import bisect
import colorsys
import csv
import html
import json
import math
import os
import random
import re
import subprocess
import sys
import zlib
from collections import Counter, defaultdict
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

_LIB = Path(__file__).resolve().parent.parent
_VIZ = Path(__file__).resolve().parent
for _p in (str(_LIB), str(_VIZ)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import score_hooks  # noqa: E402
import figure_catalog  # noqa: E402
import motif_annotation  # noqa: E402

MAX_PROFILE_BP = 20_000
_TF_SEPS = ("，", ",", ";", "|")
_SKIP_BED_NAMES = {"footprints_3.bed"}
_SCORE_COLUMNS = ("z", "coefficient_z", "enrichment", "deviation", "score")
_CONFIRM_COLUMNS = (
    "q", "e", "id", "topic", "asks", "value", "resolution", "reason", "how",
)
_BMMC_UNIT_RE = re.compile(r"^(BM_(?:CD34_Rep[12]|Tcelldep_Rep[12]))_(.+)_pe_bulk$")
_BAR = "#0072B2"
_ACCENT = "#D55E00"
# Above this, bar charts and cell-by-TF heatmaps stop being readable.
_CELLTYPE_FIGURE_CAP = 20
# The single-locus profile is the footprint plus this many bases on each side.
_TOP_PROFILE_FLANK = 100
_TOP_PROFILE_N = 3
_MEAN_SIGNAL_N = 5000
# Cell-type count bars and the length violin each keep this many types from
# either end of the footprint-count ranking. Every type still gets its own chart.
_CELLTYPE_RANK_N = 10
# Violin bodies are a draw from the full length histogram, capped so a
# million-footprint cell type does not go through a kernel density of every row.
_VIOLIN_SAMPLE_CAP = 4000

@dataclass(frozen=True)
class GroupLexicon:
    """Display name for the cohort axis (cell type, brain region, …)."""

    singular: str
    plural: str
    title: str
    titles: str
    adj: str


_GROUP_ALIASES = {
    "celltype": "cell type",
    "cell-type": "cell type",
    "cell types": "cell type",
    "region": "brain region",
    "regions": "brain region",
    "brain-region": "brain region",
    "brainregion": "brain region",
    "brain regions": "brain region",
}


def _group_lexicon(label: str | None) -> GroupLexicon:
    raw = " ".join((label or "cell type").strip().lower().split()) or "cell type"
    singular = _GROUP_ALIASES.get(raw, raw)
    if singular.endswith("y") and not singular.endswith(("ay", "ey", "oy", "uy")):
        plural = singular[:-1] + "ies"
    elif singular.endswith(("s", "x", "z", "ch", "sh")):
        plural = singular + "es"
    else:
        plural = singular + "s"
    title = " ".join(part.capitalize() for part in singular.split())
    titles = " ".join(part.capitalize() for part in plural.split())
    return GroupLexicon(
        singular=singular,
        plural=plural,
        title=title,
        titles=titles,
        adj=singular.replace(" ", "-"),
    )


_DEFAULT_GROUP = _group_lexicon("cell type")
_GROUP: ContextVar[GroupLexicon] = ContextVar("summary_group", default=_DEFAULT_GROUP)


def _group() -> GroupLexicon:
    return _GROUP.get()


def _uw(text: str) -> str:
    """Rewrite default 'cell type' wording to the active group lexicon.

    Keeps file/column identifiers like ``cell_type`` and ``celltype_counts`` untouched.
    """
    g = _group()
    if g.singular == "cell type" or not text:
        return text
    adj_title = g.adj[:1].upper() + g.adj[1:] if g.adj else g.adj
    replacements = (
        ("All cell types", f"All {g.plural}"),
        ("all cell types", f"all {g.plural}"),
        ("Cell-type", adj_title),
        ("cell-type", g.adj),
        ("Cell types", g.titles),
        ("cell types", g.plural),
        ("Cell type", g.title),
        ("cell type", g.singular),
    )
    out = text
    for old, new in replacements:
        out = out.replace(old, new)
    return out


_SKIP_TEXT = {
    "no_bindetect": (
        "No overview/bindetect_results.txt with a bound-count column was found. "
        "Bound-count figures were not drawn. This does not fail footprint calling, and it does not invent footprint_tf_annotations.tsv."
    ),
    "no_annotation": (
        "TF count and score ranks that read footprint_tf_annotations.tsv were not drawn. "
        "That table is optional. Motif figures from the BINDetect table or from the motif name column of footprints.bed are decided separately."
    ),
    "no_tf_labels": "The annotation table has no TF names, so occupancy rate and cell-type specificity were not computed.",
    "no_motif_candidates": (
        "Occupancy is bound motif sites divided by candidate motif sites (B/N). "
        "No table with n_candidates and n_bound was found, so the fraction of labeled footprints was not used."
    ),
    "single_celltype": "Only one cell type is present. Cell-type specificity needs at least two.",
    "no_score": "The BED has no usable score in column 5. Score ranks and the top-score profile need that column.",
    "no_celltypes": (
        "This result has one group. Cell-type comparison, cumulative share, Jaccard, and MDS were not drawn because those comparisons were not run. "
        "That is not a failure of footprint calling."
    ),
    "no_cell_counts": "The cell-count figure needs a nucleus count for each cell type (slugs.tsv in the run directory, or split/*/stats.tsv; column n_cells, names matching the cell types).",
    "no_enrichment": (
        "The phenotype figure was not drawn this time. When g-chromVAR results are present "
        "(gchromvar.tsv, with cell_type and z), the same summary writes the cell-type ranking "
        "and the enrichment heatmap. LDSC / g-chromVAR heatmaps are drawn by "
        "plot_gwas_enrichment in the same biotools container."
    ),
    "no_bam": "The top-score footprint profile and the mean signal profile need the BAM used for this calling run.",
    "no_confirmation": "This directory has no session record (mcp_session_record.json), so the confirmation tables were not written into the summary.",
    "samtools_failed": "No signal profile was obtained, so the profile figure was not drawn.",
    "empty_bed": "footprints.bed has no usable intervals.",
    "enrichment_missing": "The specified enrichment path does not exist.",
    "annotations_missing": "The specified annotation table does not exist.",
    "bam_missing": "The specified BAM path does not exist.",
    "no_position_score": "The BED has no usable score, so the position-score distribution and calling-threshold line were not drawn.",
    "no_methods": "Only this calling result is available, so there is no second method to compare.",
    "no_evaluate": "This run has no evaluate/metrics.json (or mpbs_peak/metrics.json), so there is no evaluate comparison.",
    "method_bed_missing": "The specified comparison BED does not exist.",
    "evaluate_missing": "The specified evaluate JSON does not exist.",
}


@dataclass
class Interval:
    chrom: str
    start: int
    end: int
    score: float | None
    sample: str = ""
    name: str = ""

    @property
    def width(self) -> int:
        return self.end - self.start


@dataclass
class SummaryRequest:
    run_dir: Path
    outdir: Path | None = None
    bed: Path | None = None
    motif_dir: Path | None = None
    annotations: Path | None = None
    celltype_dirs: list[Path] = field(default_factory=list)
    footprint_dir: Path | None = None
    enrichment: Path | None = None
    confirmation_json: Path | None = None
    bam: Path | None = None
    caller: str | None = None
    top_tfs: int = 10
    top_celltypes: int = 3
    celltype_rank_n: int = _CELLTYPE_RANK_N
    profile_flank: int = 250
    depth_rows: list[tuple[str, int, int]] | None = None
    chrom_sizes: Path | None = None
    calling_threshold: float | None = None
    method_beds: list[str] = field(default_factory=list)
    evaluate_jsons: list[str] = field(default_factory=list)
    signal: str = "auto"
    assay: str | None = None
    aggregate_rows: list[tuple[int, float]] | None = None
    motif_signal_tsv: Path | None = None
    motif_signal_stats: Path | None = None
    motif_db: Path | None = None
    cell_class_tsv: Path | None = None
    footprint_annotated_motif_tsv: Path | None = None
    motif_with_footprint_tsv: Path | None = None
    motif_footprint_contrast_tsv: Path | None = None
    motif_footprint_contrast_stats: Path | None = None
    figures: str = "all"
    # Recorded cell type or cell line. A run-directory name is not a cell type.
    cell_type: str | None = None
    # Write summary.catalog.html and leave summary.html, SUMMARY.md, and
    # manifest.json untouched. The catalog page omits the legacy top-3
    # ±100 bp strip and the mean of up to 5,000 footprints.
    catalog_document: bool = False
    # Display name for the cohort axis. Region runs use "brain region"; default
    # stays "cell type". Does not rename TSV columns or figure file stems.
    group_label: str = "cell type"


def _append_phenotype(req: SummaryRequest) -> dict:
    """Add the trait-enrichment section to a summary that was drawn without it."""
    run_dir = Path(req.run_dir)
    outdir = Path(req.outdir) if req.outdir else run_dir / "results_summary"
    fig_dir = outdir / "figures"
    tab_dir = outdir / "tables"
    fig_dir.mkdir(parents=True, exist_ok=True)
    tab_dir.mkdir(parents=True, exist_ok=True)
    enr_path, enr_err = _resolve_enrichment(req, run_dir)
    if enr_err or enr_path is None:
        return {
            "ok": False, "summary": str(outdir / "SUMMARY.md"), "html": str(outdir / "summary.html"),
            "tables": [], "figures": [], "panels": {}, "conclusions": [],
            "skipped": [{"panel": "phenotype_celltypes", "reason": enr_err or "no_enrichment"}],
            "errors": [enr_err or "no g-chromVAR enrichment yet"],
        }
    pheno_rows, pheno_pairs, score_col, pheno_problem = _read_enrichment(enr_path)
    if pheno_problem or not pheno_rows:
        return {
            "ok": False, "summary": str(outdir / "SUMMARY.md"), "html": str(outdir / "summary.html"),
            "tables": [], "figures": [], "panels": {}, "conclusions": [],
            "skipped": [{"panel": "phenotype_celltypes", "reason": pheno_problem or "no_enrichment"}],
            "errors": [pheno_problem or "enrichment table has no cell types"],
        }
    doc = _Doc()
    tables: list[str] = []
    figures: list[str] = []
    pheno_path = tab_dir / "phenotype_celltypes.tsv"
    _write_tsv(pheno_path, list(pheno_rows[0].keys()), pheno_rows)
    tables.append(str(pheno_path))
    pair_path = None
    if pheno_pairs:
        pair_path = tab_dir / "phenotype_by_trait.tsv"
        _write_tsv(pair_path, list(pheno_pairs[0].keys()), pheno_pairs)
        tables.append(str(pair_path))
    shown_pheno = pheno_rows[: req.top_celltypes]
    fig_p = _plot_phenotype(fig_dir / "phenotype_celltypes.png", shown_pheno, score_col)
    figures += fig_p
    heat_rows = _enrichment_matrix(pheno_pairs or pheno_rows, score_col)
    fig_heat: list[str] = []
    panels: dict[str, dict] = {}
    if heat_rows:
        heat_path = tab_dir / "phenotype_enrichment_heatmap.tsv"
        _write_tsv(heat_path, list(heat_rows[0].keys()), heat_rows)
        tables.append(str(heat_path))
        fig_heat = _plot_enrichment_heatmap(
            fig_dir / "phenotype_enrichment_heatmap.png", heat_rows, score_col)
        figures += fig_heat
        panels["phenotype_enrichment_heatmap"] = {
            "n_cells": len({r["cell_type"] for r in heat_rows}),
            "n_traits": len({r["trait"] for r in heat_rows}),
            "n_stars": sum(r["star"] == "1" for r in heat_rows),
            "score_column": score_col,
        }
    panels["phenotype_celltypes"] = {
        "shown": [r["cell_type"] for r in shown_pheno],
        "n_total": len(pheno_rows),
        "top": req.top_celltypes,
        "score_column": score_col,
    }
    sentence = _pheno_sentence(shown_pheno, score_col, req.top_celltypes)
    doc.h2("Cell types associated with the phenotype")
    doc.p(sentence)
    extra = ""
    if pair_path is not None:
        extra = f" z for each phenotype and each cell type is in `{_rel(pair_path, outdir)}`."
    doc.p(f"The figure shows the top {req.top_celltypes}. The full ranking is in `{_rel(pheno_path, outdir)}`.{extra}"
          " To change how many are shown, rerun and set `top_celltypes`.")
    if fig_heat:
        doc.p("Heatmap color is enrichment Z, fixed from -5 to 5. "
              "A star means Z is positive and BH q < 0.05 among the tests on this figure. "
              "q is computed only on tests that entered the figure.")
        doc.image(_rel(Path(fig_heat[0]), outdir), "Enrichment Z of cell types and traits")
    if fig_p:
        doc.image(_rel(Path(fig_p[0]), outdir), "Cell types most associated with the phenotype")
    doc.table(list(shown_pheno[0].keys()),
              [[r[k] for k in shown_pheno[0]] for r in shown_pheno])
    _append_summary_section(outdir, doc)
    manifest_path = outdir / "manifest.json"
    manifest: dict = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["ok"] = True
    manifest["summary"] = str(outdir / "SUMMARY.md")
    manifest["html"] = str(outdir / "summary.html")
    manifest["tables"] = list(dict.fromkeys([*(manifest.get("tables") or []), *tables]))
    manifest["figures"] = list(dict.fromkeys([*(manifest.get("figures") or []), *figures]))
    panels_all = dict(manifest.get("panels") or {})
    panels_all.update(panels)
    manifest["panels"] = panels_all
    manifest["conclusions"] = [*(manifest.get("conclusions") or []), sentence]
    manifest["errors"] = [err for err in (manifest.get("errors") or []) if "gchromvar" not in str(err) and "enrichment" not in str(err)]
    _write_json(manifest_path, manifest)
    manifest["tables"] = tables
    manifest["figures"] = figures
    return manifest


def _append_summary_section(outdir: Path, doc: _Doc) -> None:
    """Add one section to an existing summary. Write a new file when none exists."""
    md_path = outdir / "SUMMARY.md"
    html_path = outdir / "summary.html"
    addition_md = "\n".join(doc.md).rstrip() + "\n"
    addition_html = "\n".join(doc.html)
    if md_path.is_file():
        previous = md_path.read_text(encoding="utf-8").rstrip() + "\n"
        if "## Cell types associated with the phenotype" in previous:
            previous = previous.split("## Cell types associated with the phenotype")[0].rstrip() + "\n"
        md_path.write_text(previous + "\n" + addition_md, encoding="utf-8")
    else:
        md_path.write_text(addition_md, encoding="utf-8")
    if html_path.is_file():
        page = html_path.read_text(encoding="utf-8")
        if "<h2>Cell types associated with the phenotype</h2>" in page:
            page = page.split("<h2>Cell types associated with the phenotype</h2>")[0]
            if "</body>" not in page:
                page += "</body></html>\n"
        if "</body>" in page:
            page = page.replace("</body>", addition_html + "\n</body>", 1)
        else:
            page = page.rstrip() + "\n" + addition_html + "\n"
        html_path.write_text(page, encoding="utf-8")
    else:
        html_path.write_text(_html_page("Footprint results", addition_html), encoding="utf-8")


def summarize(req: SummaryRequest) -> dict:
    """Write tables, figures, and the summary document. Return the manifest."""
    token = _GROUP.set(_group_lexicon(getattr(req, "group_label", None) or "cell type"))
    try:
        return _summarize_with_group(req)
    finally:
        _GROUP.reset(token)


def _summarize_with_group(req: SummaryRequest) -> dict:
    if req.top_tfs < 1 or req.top_celltypes < 1 or req.celltype_rank_n < 1:
        raise ValueError("top_tfs, top_celltypes, and celltype_rank_n must be >= 1")
    if req.profile_flank < 0:
        raise ValueError("profile_flank must be >= 0")
    if req.figures not in {"all", "no_phenotype", "phenotype"}:
        raise ValueError("figures must be all, no_phenotype, or phenotype")
    if req.figures == "phenotype":
        return _append_phenotype(req)

    run_dir = Path(req.run_dir)
    outdir = Path(req.outdir) if req.outdir else run_dir / "results_summary"
    fig_dir = outdir / "figures"
    tab_dir = outdir / "tables"
    fig_dir.mkdir(parents=True, exist_ok=True)
    tab_dir.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    skipped: list[dict[str, str]] = []
    questions: list[dict] = []
    tables: list[str] = []
    figures: list[str] = []
    panels: dict[str, dict] = {}

    primary_path, primary = _resolve_primary(req, errors)
    cell_samples = _resolve_celltypes(req, errors)
    recorded_cell = _recorded_cell_type(req, run_dir, cell_samples)

    pooled_for_main = False
    if primary is None and len(cell_samples) >= 2:
        primary = [iv for _label, _path, ivs in cell_samples for iv in ivs]
        pooled_for_main = True
        primary_path = None
    elif primary is None and len(cell_samples) == 1:
        _label, primary_path, primary = cell_samples[0]
        cell_samples = []

    if primary is None:
        manifest = _empty_manifest(outdir, errors or ["no footprints.bed found"])
        _write_json(outdir / "manifest.json", manifest)
        return manifest

    caller = (req.caller or "").strip() or score_hooks.caller_from_summary(
        str(primary_path) if primary_path else None
    ) or _caller_from_spec(run_dir)
    direction = score_hooks.resolve_direction(
        caller, str(primary_path) if primary_path else None
    )
    rank_of = score_hooks.rank_for_direction(direction)

    doc = _Doc()
    doc.h1("Footprint results")
    catalog = bool(getattr(req, "catalog_document", False))
    if catalog:
        doc.p(
            "This is a catalog summary. It is separate from summary.html and does not replace that report. "
            "Figure text comes from the figure catalog."
        )
    sample_label = run_dir.name
    if caller:
        doc.p(f"Sample directory `{sample_label}`, caller `{caller}`. "
              f"Score direction: {'lower scores are stronger calls' if direction == score_hooks.LOWER_IS_STRONGER else 'higher scores are stronger calls'}.")
    else:
        doc.p(f"Sample directory `{sample_label}`. Scores in column 5 are treated as higher-is-stronger "
              f"(if the caller is Wellington, set it in footprints.summary.json or --caller).")

    conclusions: list[str] = []
    if not primary:
        skipped.append({"panel": "footprint_length", "reason": "empty_bed"})
        conclusions.append("No usable footprint intervals were read.")
        doc.h2("Conclusions")
        doc.ul(conclusions)
        _finish_skips(doc, skipped, errors)
        return _close(
            doc, outdir, tables, figures, panels, conclusions, skipped, errors, False,
            catalog=catalog,
        )

    length_rows, hist_rows, length_stats = _length_block(
        primary, "all_cell_types" if pooled_for_main else sample_label
    )
    sum_path = tab_dir / "footprint_length_summary.tsv"
    hist_path = tab_dir / "footprint_length_distribution.tsv"
    _write_tsv(sum_path, list(length_rows[0].keys()), length_rows)
    _write_tsv(hist_path, ["length_bp", "n"], hist_rows)
    tables += [str(sum_path), str(hist_path)]
    length_color = "#3FA7D6" if caller and "tobias" in str(caller).lower() else None
    fig = _plot_length(fig_dir / "footprint_length.png", hist_rows, length_stats,
                       title="Footprint length" + (" (all cell types)" if pooled_for_main else ""),
                       color=length_color)
    figures += fig
    panels["footprint_length"] = {"n": length_stats["n"], "median": length_stats["median"]}
    conclusions.append(_length_sentence(length_stats, pooled_for_main))
    conclusions.append(_width_sentence(length_stats["median"]))

    doc.h2("Conclusions")
    # conclusions for later panels are appended before this section is flushed;
    # the document writes the conclusion list at the end of collection via a placeholder.
    conclusion_at = doc.mark()

    doc.h2("Footprint count and length")
    doc.p(_length_sentence(length_stats, pooled_for_main) + _width_sentence(length_stats["median"]))
    if fig:
        _record_figure(
            doc, "footprint_length", status="generated",
            sources=["footprints.bed", _rel(hist_path, outdir)],
            rel=_rel(Path(fig[0]), outdir),
        )
    doc.p(f"Count and length summary: `{_rel(sum_path, outdir)}`. Counts at each length: `{_rel(hist_path, outdir)}`.")
    doc.table(list(length_rows[0].keys()), [[r[k] for k in length_rows[0]] for r in length_rows])

    threshold, threshold_source = _calling_threshold(req, primary, primary_path, run_dir)
    higher = direction != score_hooks.LOWER_IS_STRONGER
    score_view = _position_score_view(
        [float(iv.score) for iv in primary if iv.score is not None],
        threshold, higher_is_stronger=higher,
    )
    if score_view is None:
        skipped.append({"panel": "position_score", "reason": "no_position_score"})
    else:
        score_path = tab_dir / "position_score_hist.tsv"
        thr_path = tab_dir / "calling_threshold.tsv"
        _write_tsv(score_path, ["bin_start", "bin_end", "n", "side"], score_view["bins"])
        _write_tsv(thr_path, [
            "threshold", "source", "score_min", "score_max", "n",
            "n_below", "n_above", "n_omitted_high", "display_max",
        ], [{
            "threshold": _fmt_num(threshold) if threshold is not None else "",
            "source": threshold_source,
            "score_min": _fmt_num(score_view["score_min"]),
            "score_max": _fmt_num(score_view["score_max"]),
            "n": score_view["n"],
            "n_below": score_view["n_below"],
            "n_above": score_view["n_above"],
            "n_omitted_high": score_view["n_omitted"],
            "display_max": _fmt_num(score_view["display_max"]),
        }])
        tables += [str(score_path), str(thr_path)]
        fig_score = _plot_score_hist(
            fig_dir / "position_score.png", score_view, threshold, threshold_source, higher,
        )
        figures += fig_score
        panels["position_score"] = {
            "threshold": threshold,
            "threshold_source": threshold_source,
            "n": score_view["n"],
            "n_below": score_view["n_below"],
            "n_above": score_view["n_above"],
            "n_omitted_high": score_view["n_omitted"],
        }
        conclusions.append(_score_sentence(threshold, threshold_source, score_view, higher))
        doc.h2("Position-score distribution")
        doc.p(_score_sentence(threshold, threshold_source, score_view, higher))
        if fig_score:
            _record_figure(
                doc, "position_score", status="generated",
                sources=["footprints.bed score", _rel(thr_path, outdir)],
                rel=_rel(Path(fig_score[0]), outdir),
            )
        doc.p(f"Histogram: `{_rel(score_path, outdir)}`. Threshold and the share on each side: `{_rel(thr_path, outdir)}`.")

    if len(cell_samples) < 2:
        skipped.append({"panel": "position_score_by_celltype", "reason": "no_celltypes"})
    else:
        per_score = _write_celltype_position_scores(
            cell_samples, fig_dir, tab_dir, outdir, higher,
        )
        tables.extend(per_score["tables"])
        figures.extend(per_score["figures"])
        if per_score["n_drawn"] == 0:
            skipped.append({"panel": "position_score_by_celltype", "reason": "no_position_score"})
        else:
            panels["position_score_by_celltype"] = {
                "n_celltypes": per_score["n_drawn"],
                "n_requested": len(cell_samples),
                "thresholds": per_score["thresholds"],
            }
            conclusions.append(per_score["sentence"])
            if score_view is None:
                doc.h2("Position-score distribution")
            doc.p(per_score["sentence"])
            if per_score["where"]:
                doc.p(per_score["where"])
            for label, rel in per_score["images"]:
                doc.h3(label)
                doc.image(rel, f"Position-score distribution of {label}")

    chrom_sizes = _resolve_chrom_sizes(req, run_dir)
    chrom_intervals, chrom_label = _chromosome_overview_source(
        primary, cell_samples, recorded_cell,
    )
    chrom_rows, chrom_note = _chromosome_table(chrom_intervals, chrom_sizes)
    if chrom_rows:
        chrom_path = tab_dir / "chromosome_counts.tsv"
        _write_tsv(chrom_path, list(chrom_rows[0].keys()), chrom_rows)
        tables.append(str(chrom_path))
        fig_chrom = _plot_chromosomes(
            fig_dir / "chromosome_counts.png", chrom_rows, chrom_label,
        )
        figures += fig_chrom
        panels["chromosome_counts"] = {
            "n_chroms": len(chrom_rows),
            "with_length": any(row.get("per_mb") not in ("", None) for row in chrom_rows),
            "label": chrom_label,
        }
        conclusions.append(_chrom_sentence(chrom_rows, chrom_label))
        doc.h2("Chromosome counts")
        doc.p(_chrom_sentence(chrom_rows, chrom_label))
        if chrom_note:
            doc.p(chrom_note)
        if fig_chrom:
            _record_figure(
                doc, "chromosome_counts", status="generated",
                sources=["footprints.bed chrom", _rel(chrom_path, outdir)],
                rel=_rel(Path(fig_chrom[0]), outdir),
            )
        doc.p(f"Chromosome count table: `{_rel(chrom_path, outdir)}`.")

    if len(cell_samples) < 2:
        skipped.append({"panel": "chromosome_counts_by_celltype", "reason": "no_celltypes"})
    else:
        labeled_chroms: list[tuple[str, list[dict]]] = []
        for label, _bed, ivs in cell_samples:
            cell_rows, _cell_note = _chromosome_table(ivs, chrom_sizes)
            if cell_rows:
                labeled_chroms.append((label, cell_rows))
        per_chrom = _write_chromosome_by_celltype(labeled_chroms, fig_dir, tab_dir, outdir)
        tables.extend(per_chrom["tables"])
        figures.extend(per_chrom["figures"])
        if per_chrom["n_drawn"] == 0:
            skipped.append({"panel": "chromosome_counts_by_celltype", "reason": "empty_bed"})
        else:
            panels["chromosome_counts_by_celltype"] = {
                "n_celltypes": per_chrom["n_drawn"],
                "n_requested": len(cell_samples),
            }
            conclusions.append(per_chrom["sentence"])
            if not chrom_rows:
                doc.h2("Chromosome counts")
            doc.p(per_chrom["sentence"])
            if per_chrom["where"]:
                doc.p(per_chrom["where"])
            for label, rel, cell_sentence in per_chrom["images"]:
                doc.h3(label)
                doc.p(cell_sentence)
                doc.image(rel, _chrom_caption(label))

    # --- confirmation tables (collected early, rendered after the opening) ---
    table_a, table_b, conf_note = _load_confirmation(req, run_dir)
    conf_paths = _write_confirmation(tab_dir, table_a, table_b)
    tables += conf_paths

    # --- TF ranks ---
    # Region pipelines write HINT/<slug>/, footprint_motif/<slug>/, by_celltype/<slug>/.
    # Prefer the explicit --motif-dir so plotting matches generation paths.
    motif_dir = Path(req.motif_dir) if req.motif_dir else None
    ann_path, ann_err = _resolve_annotations(req, run_dir)
    pooled_rows: list[dict] | None = None
    if ann_err is None and ann_path is None:
        pooled_rows = _pooled_annotation_rows(
            cell_samples, run_dir, rank_of, motif_dir=motif_dir, caller=req.caller,
        ) or None
    cell_comp_pairs: list[tuple[str, list[dict]]] = []
    if not ann_err and len(cell_samples) >= 2:
        cell_comp_pairs = _load_cell_compositions(
            cell_samples, run_dir, motif_dir=motif_dir,
        )
    if ann_err:
        errors.append(ann_err)
        skipped.append({"panel": "tf_rank", "reason": "annotations_missing"})
        skipped.append({
            "panel": "annotation_composition_by_celltype",
            "reason": "no_celltypes" if len(cell_samples) < 2 else "annotations_missing",
        })
    elif ann_path is None and not pooled_rows:
        skipped.append({"panel": "tf_rank", "reason": "no_annotation"})
        _add_annotation_composition(
            doc, tab_dir, fig_dir, outdir, tables, figures, panels, conclusions, skipped,
            run_rows=None, cell_pairs=cell_comp_pairs, n_cell_samples=len(cell_samples),
            cell_labels=[label for label, _bed, _ivs in cell_samples],
        )
    else:
        if ann_path is not None:
            scored_bed = _scored_bed_near(ann_path, primary_path)
            score_map = _score_map(scored_bed, rank_of) if scored_bed else _score_map_from_intervals(primary)
            ann_rows = _read_annotations(ann_path, score_map, rank_of)
        else:
            ann_rows = pooled_rows or []
        count_table, score_table = _tf_tables(ann_rows)
        count_path = tab_dir / "tf_rank_by_count.tsv"
        score_path = tab_dir / "tf_rank_by_score.tsv"
        _write_tsv(count_path,
                   ["rank", "tf", "n_footprints", "mean_strength", "median_strength",
                    "mean_raw_score", "median_raw_score"],
                   count_table)
        _write_tsv(score_path,
                   ["rank", "tf", "n_footprints", "mean_strength", "median_strength",
                    "mean_raw_score", "median_raw_score"],
                   score_table)
        tables += [str(count_path), str(score_path)]
        shown_count = count_table[: req.top_tfs]
        shown_score = score_table[: req.top_tfs]
        # Columns: rank, tf, n_footprints, mean_strength, ...
        fig_c = _plot_rank(fig_dir / "tf_count_rank.png", shown_count, 2,
                           "Footprints per TF", "footprints")
        figures += fig_c
        fig_s: list[str] = []
        if score_table:
            fig_s = _plot_rank(fig_dir / "tf_score_rank.png", shown_score, 3,
                               "Mean footprint strength per TF", "mean strength")
            figures += fig_s
        else:
            skipped.append({"panel": "tf_score_rank", "reason": "no_score"})
        panels["tf_count_rank"] = {
            "shown": [r[1] for r in shown_count],
            "n_total": len(count_table),
            "top": req.top_tfs,
        }
        panels["tf_score_rank"] = {
            "shown": [r[1] for r in shown_score],
            "n_total": len(score_table),
            "top": req.top_tfs,
        }
        n_with = sum(1 for r in ann_rows if r["tfs"])
        _add_annotation_composition(
            doc, tab_dir, fig_dir, outdir, tables, figures, panels, conclusions, skipped,
            run_rows=_annotation_composition(ann_rows), cell_pairs=cell_comp_pairs,
            n_cell_samples=len(cell_samples),
            cell_labels=[label for label, _bed, _ivs in cell_samples],
        )

        conclusions.append(_tf_sentence(shown_count, shown_score, n_with, len(ann_rows), req.top_tfs))
        doc.h2("Transcription factor annotation")
        doc.p(_tf_sentence(shown_count, shown_score, n_with, len(ann_rows), req.top_tfs))
        doc.p(f"The figure shows the top {req.top_tfs}. The full ranking is in `{_rel(count_path, outdir)}` and `{_rel(score_path, outdir)}`. "
              "To show more or fewer, rerun and set `top_tfs`.")
        if direction == score_hooks.LOWER_IS_STRONGER:
            doc.p("The score figure uses strength (the raw negative score, negated so larger is stronger). The table also keeps the raw score mean.")
        if fig_c:
            doc.image(_rel(Path(fig_c[0]), outdir), "TF footprint count rank")
        if fig_s:
            doc.image(_rel(Path(fig_s[0]), outdir), "TF footprint score rank")
        if shown_count:
            doc.p("Count rank (first rows of the full table):")
            doc.table(
                ["rank", "tf", "n_footprints", "mean_strength"],
                [list(r[:4]) for r in shown_count],
            )
        if shown_score:
            doc.p("Score rank (first rows of the full table):")
            doc.table(
                ["rank", "tf", "n_footprints", "mean_strength", "mean_raw_score"],
                [[r[0], r[1], r[2], r[3], r[5]] for r in shown_score],
            )
        fig_sc = _plot_tf_scatter(
            fig_dir / "tf_count_vs_strength.png", count_table, req.top_tfs,
        )
        figures += fig_sc
        panels["tf_count_vs_strength"] = {
            "n_tfs": len(count_table),
            "labeled": [r[1] for r in count_table[: req.top_tfs]],
            "top": req.top_tfs,
        }
        doc.h2("Footprint count and mean strength per TF")
        doc.p(f"Each point is one TF. The x-axis is the footprint count and the y-axis is mean strength. "
              f"Labels mark the top {req.top_tfs} by count; change `top_tfs` to label a different number. "
              "An axis is logarithmic when its values span more than 20-fold, so a few large TFs do not flatten the rest.")
        if fig_sc:
            doc.image(_rel(Path(fig_sc[0]), outdir), "TF footprint count versus mean strength")
        doc.p(f"The points are the count-rank table `{_rel(count_path, outdir)}`.")

    _append_bindetect_figures(
        doc, run_dir, primary, fig_dir, tab_dir, outdir,
        tables, figures, panels, skipped, req.top_tfs,
    )

    _add_occupancy_specificity(
        req, run_dir, cell_samples, ann_path, tab_dir, fig_dir, doc,
        tables, figures, panels, conclusions, skipped,
        motif_dir=motif_dir,
    )

    # --- cell types ---
    if len(cell_samples) < 2:
        skipped.append({"panel": "celltype_counts", "reason": "no_celltypes"})
        skipped.append({"panel": "celltype_n_cells", "reason": "no_celltypes"})
        skipped.append({"panel": "cells_vs_footprints", "reason": "no_celltypes"})
        skipped.append({"panel": "celltype_length_violin", "reason": "no_celltypes"})
        skipped.append({"panel": "celltype_length", "reason": "no_celltypes"})
        skipped.append({"panel": "footprint_cumulative_share", "reason": "no_celltypes"})
        skipped.append({"panel": "footprint_jaccard", "reason": "no_celltypes"})
    else:
        ct_summary, ct_hist = _celltype_tables(cell_samples)
        ct_sum_path = tab_dir / "celltype_footprint_summary.tsv"
        ct_hist_path = tab_dir / "celltype_length_distribution.tsv"
        _write_tsv(ct_sum_path, list(ct_summary[0].keys()), ct_summary)
        _write_tsv(ct_hist_path, ["cell_type", "length_bp", "n"], ct_hist)
        tables += [str(ct_sum_path), str(ct_hist_path)]
        hist_by: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for row in ct_hist:
            hist_by[row["cell_type"]].append((int(row["length_bp"]), int(row["n"])))
        top_rows, bottom_rows = _celltype_rank_ends(ct_summary, req.celltype_rank_n)
        long_rows, short_rows = _celltype_rank_ends(
            ct_summary, req.celltype_rank_n, key=_length_rank_key,
        )
        cell_counts, cell_count_source = _resolve_cell_counts(
            run_dir, req.footprint_dir, req.celltype_dirs,
        )
        fig_counts = _plot_celltype_counts(
            fig_dir / "celltype_counts.png", top_rows, bottom_rows, cell_counts,
        )
        figures += fig_counts
        cell_rows = [
            {**row, "n_cells": cell_counts[str(row["cell_type"])]}
            for row in ct_summary if str(row["cell_type"]) in cell_counts
        ]
        cell_top, cell_bottom = (
            _celltype_rank_ends(cell_rows, req.celltype_rank_n, key=_cell_count_rank_key)
            if cell_rows else ([], [])
        )
        series = []
        for group, rows in (("top", long_rows), ("bottom", short_rows)):
            for row in rows:
                label = str(row["cell_type"])
                sample = _sample_length_counts(
                    hist_by.get(label, []), _VIOLIN_SAMPLE_CAP, _stable_seed(label),
                )
                median = row.get("median")
                series.append((
                    label, sample, group,
                    float(median) if median not in ("", None) else None,
                ))
        fig_violin = _plot_celltype_length_violin(
            fig_dir / "celltype_length_violin.png", series, req.celltype_rank_n,
        )
        figures += fig_violin
        detail_rels: list[tuple[str, str]] = []
        used_slugs: dict[str, int] = {}
        for row in ct_summary:
            label = str(row["cell_type"])
            slug = _celltype_slug(label)
            n_used = used_slugs.get(slug, 0) + 1
            used_slugs[slug] = n_used
            if n_used > 1:
                slug = f"{slug}_{n_used}"
            drawn = _plot_length(
                fig_dir / "celltype_length" / f"{slug}.png",
                [{"length_bp": length, "n": n} for length, n in hist_by.get(label, [])],
                row,
                label,
            )
            figures += drawn
            if drawn:
                detail_rels.append((label, _rel(Path(drawn[0]), outdir)))
        panels["celltype_counts"] = {
            "cell_types": [row["cell_type"] for row in ct_summary],
            "n": [row["n"] for row in ct_summary],
            "top": [row["cell_type"] for row in top_rows],
            "bottom": [row["cell_type"] for row in bottom_rows],
            "rank_n": req.celltype_rank_n,
            "annotated_n_cells": bool(cell_rows),
        }
        if cell_rows:
            cell_table = tab_dir / "celltype_n_cells.tsv"
            _write_tsv(
                cell_table,
                ["cell_type", "n_cells", "n_footprints"],
                [
                    {
                        "cell_type": row["cell_type"],
                        "n_cells": row["n_cells"],
                        "n_footprints": row["n"],
                    }
                    for row in sorted(cell_rows, key=_cell_count_rank_key)
                ],
            )
            tables.append(str(cell_table))
            fig_cells = _plot_celltype_n_cells(
                fig_dir / "celltype_n_cells.png", cell_top, cell_bottom,
            )
            figures += fig_cells
            panels["celltype_n_cells"] = {
                "top": [row["cell_type"] for row in cell_top],
                "bottom": [row["cell_type"] for row in cell_bottom],
                "n_cells": [row["n_cells"] for row in cell_rows],
                "rank_n": req.celltype_rank_n,
                "source": cell_count_source,
            }
            scatter_labels = _cells_vs_footprints_labels(cell_rows, req.celltype_rank_n)
            assigned = _cells_vs_footprints_classes(req, cell_rows)
            class_of, class_source = assigned.by_label, assigned.source
            fig_scatter = _plot_cells_vs_footprints(
                fig_dir / "cells_vs_footprints.png", cell_rows, scatter_labels,
                class_of, assigned.colors, assigned.order,
            )
            figures += fig_scatter
            panels["cells_vs_footprints"] = {
                "n_celltypes": len(cell_rows),
                "labeled": scatter_labels,
            }
            if class_of:
                panels["cells_vs_footprints"]["classes"] = _ordered_class_names(
                    list(class_of.values()), assigned.order,
                )
                panels["cells_vs_footprints"]["class_source"] = class_source
        else:
            fig_cells = []
            fig_scatter = []
            cell_table = None
            skipped.append({"panel": "celltype_n_cells", "reason": "no_cell_counts"})
            skipped.append({"panel": "cells_vs_footprints", "reason": "no_cell_counts"})
        panels["celltype_length_violin"] = {
            "shown": [label for label, _sample, _group, _median in series],
            "top": [row["cell_type"] for row in long_rows],
            "bottom": [row["cell_type"] for row in short_rows],
            "rank": "median",
            "rank_n": req.celltype_rank_n,
            "sample_cap": _VIOLIN_SAMPLE_CAP,
        }
        panels["celltype_length"] = {
            "n_celltypes": len(detail_rels),
        }
        ct_sentence = _celltype_sentence(ct_summary)
        count_sentence = _celltype_count_sentence(
            ct_summary, top_rows, bottom_rows, req.celltype_rank_n,
            annotated=bool(cell_rows),
        )
        length_sentence = _celltype_length_sentence(
            ct_summary, long_rows, short_rows, req.celltype_rank_n,
        )
        conclusions.extend([ct_sentence, count_sentence, length_sentence])
        doc.h2("Footprint counts by cell type")
        doc.p(ct_sentence)
        doc.p(count_sentence)
        if fig_counts:
            doc.image(_rel(Path(fig_counts[0]), outdir), "Footprint counts by cell type, one group at each end")
        if cell_rows:
            cell_sentence = _cell_count_sentence(
                cell_rows, cell_top, cell_bottom, req.celltype_rank_n,
            )
            conclusions.append(cell_sentence)
            doc.p(cell_sentence)
            if fig_cells:
                doc.image(_rel(Path(fig_cells[0]), outdir), "Cells used by each cell type, one group at each end")
            if fig_scatter:
                scatter_sentence = _cells_vs_footprints_sentence(
                    cell_rows, scatter_labels, class_of, class_source,
                )
                conclusions.append(scatter_sentence)
                doc.p(scatter_sentence)
                doc.image(
                    _rel(Path(fig_scatter[0]), outdir),
                    "Each point is one cell type, colored by class" if class_of
                    else "Each point is one cell type; x is cell count, y is footprint count",
                )
            doc.p(f"Cell counts are the nuclei recorded at pseudobulk time, from `{cell_count_source}`. "
                  f"Full table: `{_rel(cell_table, outdir)}`.")
        doc.p(f"Full table ordered by count: `{_rel(ct_sum_path, outdir)}`. "
              f"Counts at each length: `{_rel(ct_hist_path, outdir)}`.")
        doc.table(list(ct_summary[0].keys()),
                  [[row[k] for k in ct_summary[0]] for row in ct_summary])
        doc.h2("Footprint length by cell type")
        doc.p(length_sentence)
        if fig_violin:
            doc.image(_rel(Path(fig_violin[0]), outdir), "Violin plot of footprint length by cell type")
        doc.p("The y-axis stops a little above the 95th percentile of these distributions, so a few longer footprints do not stretch the axis. "
              "The full length distribution of each cell type is in the next section, including the long tail.")
        doc.h2("Footprint length distribution of each cell type")
        doc.p("Ordered from most footprints to fewest. One figure per cell type, under `figures/celltype_length/`.")
        for label, rel in detail_rels:
            doc.h3(label)
            doc.image(rel, f"Footprint length distribution of {label}")
        share_rows = _cumulative_share_rows(ct_summary)
        share_path = tab_dir / "footprint_cumulative_share.tsv"
        _write_tsv(share_path, list(share_rows[0].keys()), share_rows)
        tables.append(str(share_path))
        fig_share = _plot_cumulative_share(
            fig_dir / "footprint_cumulative_share.png", share_rows,
        )
        figures += fig_share
        half = _half_share_rank(share_rows)
        panels["footprint_cumulative_share"] = {
            "n_celltypes": len(share_rows),
            "total_footprints": int(share_rows[-1]["cumulative_n"]),
            "half_share_rank": half,
        }
        share_sentence = _cumulative_share_sentence(share_rows, half)
        conclusions.append(share_sentence)
        doc.h2("Cumulative footprint share by cell type")
        doc.p(share_sentence)
        if fig_share:
            doc.image(_rel(Path(fig_share[0]), outdir), "Cumulative share of footprints by cell type")
        doc.p(f"The x-axis is how many cell types are included, from most footprints to fewest. "
              f"The y-axis is the percent of all footprints those cell types hold. "
              f"The cumulative share at each rank: `{_rel(share_path, outdir)}`.")
        _add_footprint_jaccard(
            cell_samples, tab_dir, fig_dir, doc, tables, figures, panels, conclusions,
            req, skipped, questions,
        )

    # --- phenotype ---
    if req.figures == "no_phenotype":
        enr_path, enr_err = None, "deferred"
    else:
        enr_path, enr_err = _resolve_enrichment(req, run_dir)
    pheno_rows: list[dict] = []
    score_col = ""
    if enr_err == "deferred":
        doc.h2("Cell types associated with the phenotype")
        doc.p("Phenotype figures are not drawn in this pass. This section is filled in after fine-mapping, LDSC, and g-chromVAR finish.")
    elif enr_err:
        errors.append(enr_err)
        skipped.append({"panel": "phenotype_celltypes", "reason": "enrichment_missing"})
    elif enr_path is None:
        skipped.append({"panel": "phenotype_celltypes", "reason": "no_enrichment"})
    else:
        pheno_rows, pheno_pairs, score_col, pheno_problem = _read_enrichment(enr_path)
        if pheno_problem or not pheno_rows:
            skipped.append({"panel": "phenotype_celltypes", "reason": pheno_problem or "no_enrichment"})
        else:
            pheno_path = tab_dir / "phenotype_celltypes.tsv"
            _write_tsv(pheno_path, list(pheno_rows[0].keys()), pheno_rows)
            tables.append(str(pheno_path))
            if pheno_pairs:
                pair_path = tab_dir / "phenotype_by_trait.tsv"
                _write_tsv(pair_path, list(pheno_pairs[0].keys()), pheno_pairs)
                tables.append(str(pair_path))
            shown_pheno = pheno_rows[: req.top_celltypes]
            fig_p = _plot_phenotype(fig_dir / "phenotype_celltypes.png", shown_pheno, score_col)
            figures += fig_p
            heat_rows = _enrichment_matrix(pheno_pairs or pheno_rows, score_col)
            fig_heat: list[str] = []
            if heat_rows:
                heat_path = tab_dir / "phenotype_enrichment_heatmap.tsv"
                _write_tsv(heat_path, list(heat_rows[0].keys()), heat_rows)
                tables.append(str(heat_path))
                fig_heat = _plot_enrichment_heatmap(
                    fig_dir / "phenotype_enrichment_heatmap.png", heat_rows, score_col)
                figures += fig_heat
                panels["phenotype_enrichment_heatmap"] = {
                    "n_cells": len({r["cell_type"] for r in heat_rows}),
                    "n_traits": len({r["trait"] for r in heat_rows}),
                    "n_stars": sum(r["star"] == "1" for r in heat_rows),
                    "score_column": score_col,
                }
            panels["phenotype_celltypes"] = {
                "shown": [r["cell_type"] for r in shown_pheno],
                "n_total": len(pheno_rows),
                "top": req.top_celltypes,
                "score_column": score_col,
            }
            conclusions.append(_pheno_sentence(shown_pheno, score_col, req.top_celltypes))
            doc.h2("Cell types associated with the phenotype")
            doc.p(_pheno_sentence(shown_pheno, score_col, req.top_celltypes))
            extra = ""
            if pheno_pairs:
                extra = f" z for each phenotype and each cell type is in `{_rel(pair_path, outdir)}`."
            doc.p(f"The figure shows the top {req.top_celltypes}. The full ranking is in `{_rel(pheno_path, outdir)}`.{extra}"
                  " To change how many are shown, rerun and set `top_celltypes`.")
            if fig_heat:
                doc.p("Heatmap color is enrichment Z, fixed from -5 to 5. "
                      "A star means Z is positive and BH q < 0.05 among the tests on this figure. "
                      "q is computed only on tests that entered the figure.")
                doc.image(_rel(Path(fig_heat[0]), outdir), "Enrichment Z of cell types and traits")
            if fig_p:
                doc.image(_rel(Path(fig_p[0]), outdir), "Cell types most associated with the phenotype")
            doc.table(list(shown_pheno[0].keys()),
                      [[r[k] for k in shown_pheno[0]] for r in shown_pheno])

    # --- profiles of the strongest footprints, then the mean of every footprint ---
    # ATAC/scATAC: Tn5 5' ends. DNase: DNase 5' cut sites. Deaminase: C→T/G→A
    # conversions (a pseudo-cutsite BAM already places those events at the 5' end).
    assay = _resolve_assay(req, run_dir, table_a)
    signal_kind = _signal_kind(req.signal, caller, assay)
    assay_norm = _normalize_signal_assay(assay)
    bam_path, bam_err = _resolve_bam(req, run_dir)
    if bam_err:
        errors.append(bam_err)
    mean_set = _top_footprints(primary, rank_of, _MEAN_SIGNAL_N) or list(primary)
    tops = _top_footprints(primary, rank_of, _TOP_PROFILE_N)
    top_windows = [_profile_window(iv, _TOP_PROFILE_FLANK) for iv in tops]
    scanned_agg: list[tuple[int, float]] | None = None
    scanned_tops: list[list[tuple[int, int]]] = []
    scan_err: str | None = None
    want_scan = (
        signal_kind in _EVENT_SIGNALS
        and bam_path is not None
        and (req.depth_rows is None or req.aggregate_rows is None)
    )
    if want_scan and (req.aggregate_rows is None or (tops and req.depth_rows is None)):
        scan_pairs = [] if req.depth_rows is not None else list(zip(tops, [w for w, _c in top_windows]))
        scanned_agg, scanned_tops, scan_err = _scan_event_signal(
            signal_kind, assay_norm, bam_path, mean_set, scan_pairs, _TOP_PROFILE_FLANK,
        )
        if scan_err and req.bam:
            errors.append(scan_err)

    ylabel = _signal_ylabel(signal_kind)
    if not tops:
        skipped.append({"panel": "top_footprint_profile", "reason": "no_score"})
    else:
        motif_of = _motifs_for(ann_path, {(iv.chrom, iv.start, iv.end) for iv in tops})
        drawn: list[tuple[Interval, list[tuple[int, int]], list[str]]] = []
        top_rows: list[dict] = []
        prof_rows: list[dict] = []
        depth_err: str | None = None
        for rank, (iv, (window, clipped)) in enumerate(zip(tops, top_windows), start=1):
            motifs = motif_of.get((iv.chrom, iv.start, iv.end), [])
            if req.depth_rows is not None or signal_kind not in _EVENT_SIGNALS:
                depth, depth_err = _depth_for(iv.chrom, window, bam_path, req.depth_rows, bam_err or scan_err)
            else:
                depth = scanned_tops[rank - 1] if rank - 1 < len(scanned_tops) else []
                depth_err = None if depth else (scan_err or "no signal in the top-footprint window")
            top_rows.append({
                "rank": rank,
                "sample": iv.sample,
                "chrom": iv.chrom,
                "start": iv.start,
                "end": iv.end,
                "width": iv.width,
                "raw_score": _fmt_num(iv.score),
                "strength": _fmt_num(rank_of(iv.score)),
                "direction": direction,
                "motifs": ",".join(motifs),
                "bam": str(bam_path) if bam_path else "",
                "window_start": window[0],
                "window_end": window[1],
                "window_capped": "yes" if clipped else "no",
                "flank_bp": _TOP_PROFILE_FLANK,
            })
            if depth and depth_err is None:
                drawn.append((iv, depth, motifs))
                for pos, value in depth:
                    prof_rows.append({
                        "rank": rank,
                        "chrom": iv.chrom,
                        "pos0": pos,
                        "pos1": pos + 1,
                        "depth": value,
                        "in_footprint": 1 if iv.start <= pos < iv.end else 0,
                    })
        top_path = tab_dir / "top_footprint.tsv"
        _write_tsv(top_path, list(top_rows[0].keys()), top_rows)
        tables.append(str(top_path))
        prof_path = tab_dir / "top_footprint_profile.tsv"
        if prof_rows:
            _write_tsv(prof_path, list(prof_rows[0].keys()), prof_rows)
            tables.append(str(prof_path))
        fig_prof: list[str] = []
        if drawn:
            fig_prof = _plot_profiles(fig_dir / "top_footprint_profile.png", drawn, ylabel=ylabel)
            figures += fig_prof
            panels["top_footprint_profile"] = {
                "n": len(drawn),
                "flank_bp": _TOP_PROFILE_FLANK,
                "signal": signal_kind,
                "loci": [f"{iv.chrom}:{iv.start}-{iv.end}" for iv, _depth, _motifs in drawn],
                "motifs": [motifs for _iv, _depth, motifs in drawn],
            }
        else:
            reason = "samtools_failed" if depth_err else "no_bam"
            skipped.append({"panel": "top_footprint_profile", "reason": reason})
            if depth_err and req.bam:
                errors.append(depth_err)
        sentence = _profile_sentence(tops, motif_of, bool(fig_prof))
        if fig_prof:
            sentence += f" The signal is {_signal_prose(signal_kind)}."
        bam_cell = _celltype_from_bam(bam_path)
        if bam_cell:
            sentence += f" This figure uses the BAM for cell type {bam_cell}."
        if not catalog:
            conclusions.append(sentence)
            doc.h2("Highest-scoring footprints")
            doc.p(sentence)
            doc.p(f"Locus table: `{_rel(top_path, outdir)}`."
                  + (f" Coverage: `{_rel(prof_path, outdir)}`." if prof_rows else ""))
            doc.table(list(top_rows[0].keys()), [[row[k] for k in top_rows[0]] for row in top_rows])
            if fig_prof:
                doc.image(_rel(Path(fig_prof[0]), outdir),
                          "The highest-scoring footprints; shading is the called interval, and motifs are labeled when annotated")
        if fig_prof:
            _append_representative_tn5(
                doc, primary, drawn[0], fig_dir, tab_dir, outdir, figures, panels, skipped, ylabel,
            )
        if len(cell_samples) >= 2 and signal_kind in _EVENT_SIGNALS:
            per_cell = _write_celltype_top_profiles(
                cell_samples, run_dir, fig_dir, tab_dir, rank_of, direction, ylabel,
                signal_kind=signal_kind,
                five_prime=_event_uses_five_prime(signal_kind, assay_norm),
                motif_dir=motif_dir,
            )
            tables.extend(per_cell["tables"])
            figures.extend(per_cell["figures"])
            panels["top_footprint_profile_by_celltype"] = {
                "n_celltypes": per_cell["n_drawn"],
                "n_requested": len(cell_samples),
                "n_missing_bam": per_cell["n_missing_bam"],
                "flank_bp": _TOP_PROFILE_FLANK,
                "n_per_celltype": _TOP_PROFILE_N,
            }
            conclusions.append(per_cell["sentence"])
            doc.p(per_cell["sentence"])
            if per_cell["where"]:
                doc.p(per_cell["where"])

    if req.aggregate_rows is not None:
        aggregate, agg_err = list(req.aggregate_rows), None
    elif signal_kind in _EVENT_SIGNALS and bam_path is not None:
        aggregate, agg_err = list(scanned_agg or []), scan_err
    elif bam_path is None:
        aggregate, agg_err = [], "no_bam"
    else:
        aggregate, agg_err = [], "aggregate_not_event"
    if aggregate and agg_err is None and not catalog:
        agg_path = tab_dir / "mean_signal_profile.tsv"
        _write_tsv(agg_path, ["offset_bp", "mean_signal"], [
            {"offset_bp": off, "mean_signal": _fmt_num(val)} for off, val in aggregate
        ])
        tables.append(str(agg_path))
        n_mean = len(primary) if req.aggregate_rows is not None else len(mean_set)
        median_width = length_stats["median"] if req.aggregate_rows is not None else _fmt_num(_median(sorted(iv.width for iv in mean_set)))
        fig_agg = _plot_aggregate(
            fig_dir / "mean_signal_profile.png", aggregate, median_width, ylabel,
            title=f"Mean signal of the top {n_mean} footprints",
        )
        figures += fig_agg
        panels["mean_signal_profile"] = {
            "n": n_mean,
            "flank_bp": None if req.aggregate_rows is not None else _TOP_PROFILE_FLANK,
            "signal": signal_kind,
        }
        if req.aggregate_rows is not None:
            mean_text = (f"The mean signal profile uses the {len(aggregate)} relative positions that were provided. "
                         "The x-axis is position relative to the footprint center.")
        else:
            mean_text = (f"The mean signal uses the {n_mean} highest-scoring footprints "
                         f"(at most {_MEAN_SIGNAL_N}), "
                         f"each window is {_TOP_PROFILE_FLANK} bp on each side of the footprint center, "
                         "and the windows are averaged after centering.")
        conclusions.append(mean_text)
        signal_name = _signal_prose(signal_kind)
        doc.h2("Mean signal profile")
        doc.p(mean_text + f" The signal is {signal_name}. "
              "Shading marks the median width of these footprints.")
        if fig_agg:
            doc.image(_rel(Path(fig_agg[0]), outdir), "Mean signal profile of the highest-scoring footprints")
        doc.p(f"Profile table: `{_rel(agg_path, outdir)}`.")
    else:
        reason = "no_bam" if agg_err in (None, "no_bam") else (
            "samtools_failed" if agg_err not in ("aggregate_not_event",) else "no_bam"
        )
        if agg_err == "aggregate_not_event":
            reason = "no_bam"
        skipped.append({"panel": "mean_signal_profile", "reason": reason if reason != "no_bam" or bam_path is None else "samtools_failed"})
        if agg_err and agg_err not in ("no_bam", "aggregate_not_event") and req.bam and agg_err not in errors:
            errors.append(agg_err)

    _append_motif_strand(
        req, tab_dir, fig_dir, tables, figures, panels, conclusions, skipped, errors, doc, outdir, ylabel,
    )
    _append_saved_strand_figures(
        req, tab_dir, fig_dir, tables, figures, panels, conclusions, doc, outdir,
    )
    _append_motif_footprint_contrast(
        req, tab_dir, fig_dir, tables, figures, panels, conclusions, skipped, errors, doc, outdir,
    )

    _append_method_compare(
        req, primary, caller or sample_label, primary_path, run_dir,
        tab_dir, fig_dir, tables, figures, panels, conclusions, skipped, errors, doc, outdir,
    )
    _append_evaluate_compare(
        req, primary_path, run_dir,
        tab_dir, fig_dir, tables, figures, panels, conclusions, skipped, errors, doc, outdir,
    )

    doc.h2("Run confirmation")
    if conf_note:
        doc.p(conf_note)
    if table_a:
        last = next((r.get("q") for r in reversed(table_a) if str(r.get("q", "")).startswith("Q")), "")
        span = f" (Q1–{last})" if last else ""
        doc.p(f"Table A is the questions confirmed for this run{span}.")
        doc.table(_columns(table_a), _rows(table_a))
    else:
        doc.p("No confirmation table was found. Record the session and rerun the summary, or pass a session record.")
        skipped.append({"panel": "confirmation", "reason": "no_confirmation"})
    if table_b:
        doc.p("Table B is the extra questions asked about this dataset.")
        doc.table(_columns(table_b), _rows(table_b))

    _finish_skips(doc, skipped, errors)
    doc.fill(conclusion_at, conclusions)
    ok = not errors
    return _close(
        doc, outdir, tables, figures, panels, conclusions, skipped, errors, ok, questions,
        catalog=catalog,
    )


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _resolve_primary(req: SummaryRequest, errors: list[str]) -> tuple[Path | None, list[Interval] | None]:
    if req.bed:
        path = Path(req.bed)
        if not path.is_file():
            errors.append(f"footprint BED not found: {path}")
            return None, None
        return path, _read_bed(path, "")
    run_dir = Path(req.run_dir)
    for path in _candidate_beds(run_dir):
        if path.is_file():
            return path, _read_bed(path, "")
    return None, None


_HINT_BED_GLOBS = (
    "*_HINT_ATAC_pairend.bed",
    "*_HINT_ATAC.bed",
    "*_HINT_BC_pairend.bed",
    "*_HINT_BC.bed",
    "*_HINT_pairend.bed",
    "*_HINT.bed",
)


def _candidate_beds(run_dir: Path) -> list[Path]:
    """Prefer a scored BED. Pipeline HINT units keep the scored file under ``HINT/``."""
    found: list[Path] = []
    for name in ("footprints.bed", "footprints/footprints.bed"):
        found.append(run_dir / name)
    hint = run_dir / "HINT"
    if hint.is_dir():
        for pattern in _HINT_BED_GLOBS:
            found.extend(sorted(hint.glob(pattern)))
            found.extend(sorted(hint.glob(f"*/{pattern}")))
    for name in ("footprints_scored.bed", "footprints/footprints_scored.bed"):
        found.append(run_dir / name)
    return found


def _resolve_celltypes(req: SummaryRequest, errors: list[str]) -> list[tuple[str, Path, list[Interval]]]:
    sources: list[Path] = []
    if req.footprint_dir:
        sources.append(Path(req.footprint_dir))
    sources.extend(Path(p) for p in req.celltype_dirs)
    found: list[tuple[str, Path]] = []
    if not sources:
        found.extend(_cohort_celltype_beds(Path(req.run_dir)))
    for src in sources:
        if not src.exists():
            errors.append(f"cell-type path not found: {src}")
            continue
        found.extend(_beds_under(src))
    # de-duplicate by resolved path, first label wins
    seen: set[Path] = set()
    samples: list[tuple[str, Path, list[Interval]]] = []
    for label, path in found:
        key = path.resolve()
        if key in seen:
            continue
        seen.add(key)
        samples.append((label, path, _read_bed(path, label)))
    return samples


def _beds_under(src: Path) -> list[tuple[str, Path]]:
    if src.is_file() and src.suffix == ".bed" and src.name not in _SKIP_BED_NAMES:
        return [(src.stem, src)]
    if not src.is_dir():
        return []
    nested = [
        (child.name, child / "footprints.bed")
        for child in sorted(src.iterdir())
        if child.is_dir() and (child / "footprints.bed").is_file()
        and child.name not in {"results_summary", "postanalysis", "tracks", "tmp"}
    ]
    if len(nested) >= 2:
        return nested
    loose = [
        (path.stem, path)
        for path in sorted(src.glob("*.bed"))
        if path.name not in _SKIP_BED_NAMES and not path.name.startswith("_")
    ]
    if len(loose) >= 2:
        return loose
    if (src / "footprints.bed").is_file():
        return [(src.name, src / "footprints.bed")]
    return loose


def _resolve_cell_counts(run_dir: Path, footprint_dir: Path | None,
                         celltype_dirs: list[Path]) -> tuple[dict[str, int], str]:
    """Nuclei per cell type recorded by the pseudo-bulk step.

    Prefer an aggregated ``slugs.tsv``. Otherwise sum per-library ``stats.tsv``
    (barcodes are unique within a library). Labels are the slug and the
    cell-type name, so either form matches the footprint BED stem.
    """
    bases = [Path(run_dir), Path(run_dir).parent]
    if footprint_dir:
        fp = Path(footprint_dir)
        bases.extend([fp, fp.parent])
    for extra in celltype_dirs:
        bases.append(Path(extra).parent)
    seen: set[Path] = set()
    ordered: list[Path] = []
    for base in bases:
        key = base.resolve() if base.exists() else base
        if key in seen:
            continue
        seen.add(key)
        ordered.append(base)
    for base in ordered:
        counts = _read_n_cells_table(base / "slugs.tsv")
        if counts:
            return counts, str(base / "slugs.tsv")
    stats: list[Path] = []
    for base in ordered:
        direct = base / "stats.tsv"
        split_one = base / "_split" / "stats.tsv"
        if direct.is_file():
            stats.append(direct)
        if split_one.is_file():
            stats.append(split_one)
        split_dir = base / "split"
        if split_dir.is_dir():
            stats.extend(sorted(split_dir.glob("*/stats.tsv")))
    totals: dict[str, int] = {}
    used: list[Path] = []
    for path in stats:
        part = _read_n_cells_table(path)
        if not part:
            continue
        used.append(path)
        for label, n in part.items():
            totals[label] = totals.get(label, 0) + n
    if not totals:
        return {}, ""
    source = str(used[0]) if len(used) == 1 else f"{len(used)} stats.tsv"
    return totals, source


def _read_n_cells_table(path: Path) -> dict[str, int]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if not reader.fieldnames:
            return {}
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        count_col = fields.get("n_cells")
        if not count_col:
            return {}
        label_cols = [fields[name] for name in ("slug", "cell_type", "celltype", "cell") if name in fields]
        if not label_cols:
            return {}
        out: dict[str, int] = {}
        for row in reader:
            try:
                n = int(str(row.get(count_col) or "").strip())
            except ValueError:
                continue
            if n < 0:
                continue
            labels: list[str] = []
            for col in label_cols:
                label = str(row.get(col) or "").strip()
                if label and label not in labels:
                    labels.append(label)
            for label in labels:
                out[label] = n
        return out


def _resolve_annotations(req: SummaryRequest, run_dir: Path) -> tuple[Path | None, str | None]:
    if req.annotations:
        path = Path(req.annotations)
        if not path.is_file():
            return None, f"annotation TSV not found: {path}"
        allowed = motif_annotation.usable_tf_tsv(path, req.caller)
        if allowed is None:
            return None, "annotation rejected: provenance check failed"
        return allowed, None
    manifest = motif_annotation._read_manifest(run_dir)
    caller = req.caller or (str(manifest.get("caller") or "") if manifest else None)
    if manifest or caller:
        decision = motif_annotation.validate_annotation_product(
            run_dir, caller=caller, product="tf_tsv",
        )
        if decision.get("ok") and decision.get("path"):
            return Path(str(decision["path"])), None
        if manifest:
            reason = str(decision.get("reason") or "")
            if reason == "product_unavailable":
                return None, None
            return None, f"annotation rejected: {reason or 'unconfirmed'}"
    if req.motif_dir and any(Path(req.motif_dir).glob("*/footprint_tf_annotations.tsv")):
        # Region runs write one table per cell type. A manifest, when present,
        # was already accepted or rejected above.
        return None, None
    if req.motif_dir:
        motif_table = Path(req.motif_dir) / "footprint_tf_annotations.tsv"
        if motif_table.is_file():
            return motif_table, None
    for cand in (
        run_dir / "footprint_tf_annotations.tsv",
        _sibling(run_dir, "_motif") / "footprint_tf_annotations.tsv",
    ):
        if cand.is_file():
            return cand, None
    if req.motif_dir:
        return None, f"annotation TSV not found: {Path(req.motif_dir) / 'footprint_tf_annotations.tsv'}"
    return None, None


def _pick_existing_motif_meme(*candidates: str | Path | None) -> Path | None:
    for raw in candidates:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        path = Path(text)
        if path.is_file():
            return path
    return None


def _resolve_motif_db(req: SummaryRequest, run_dir: Path) -> Path | None:
    """JASPAR MEME for sequence logos. Uses the request, env, run metadata, then pipeline defaults."""
    found = _pick_existing_motif_meme(req.motif_db)
    if found:
        return found
    found = _pick_existing_motif_meme(
        os.environ.get("MCP_MOTIF_DB_MEME"),
        os.environ.get("MCP_MOTIF_DB"),
        os.environ.get("FOOTPRINT_MOTIF_DB_MEME"),
    )
    if found:
        return found
    for json_path in (
        run_dir / "spec.json",
        run_dir / "footprints.summary.json",
        run_dir / "run_plan.json",
    ):
        body = _read_json(json_path)
        if not isinstance(body, dict):
            continue
        for key in ("motif_db_meme", "motif_db"):
            found = _pick_existing_motif_meme(body.get(key))
            if found:
                return found
        refs = body.get("references")
        if isinstance(refs, dict):
            found = _pick_existing_motif_meme(refs.get("motif_db_meme"), refs.get("motif_db"))
            if found:
                return found
        params = body.get("params")
        if isinstance(params, dict):
            found = _pick_existing_motif_meme(params.get("motif_db_meme"), params.get("motif_db"))
            if found:
                return found
    return None


def _resolve_enrichment(req: SummaryRequest, run_dir: Path) -> tuple[Path | None, str | None]:
    if req.enrichment:
        path = Path(req.enrichment)
        if path.is_dir():
            found = _enrichment_in_dir(path)
            if found is None:
                return None, f"no gchromvar.tsv under {path}"
            return found, None
        if not path.is_file():
            return None, f"enrichment file not found: {path}"
        return path, None
    for cand in (
        run_dir / "gchromvar.tsv",
        _sibling(run_dir, "_gchromvar") / "gchromvar.tsv",
    ):
        if cand.is_file():
            return cand, None
    sib = _sibling(run_dir, "_gchromvar")
    if sib.is_dir():
        found = _enrichment_in_dir(sib)
        if found is not None:
            return found, None
    cohort = _cohort_enrichment(run_dir)
    if cohort is not None:
        return cohort, None
    return None, None


def _cohort_celltype_beds(run_dir: Path) -> list[tuple[str, Path]]:
    """Other cell types of the same BMMC replicate, each with its HINT BED."""
    match = _BMMC_UNIT_RE.match(run_dir.name)
    if not match:
        return []
    replicate = match.group(1)
    found: list[tuple[str, Path]] = []
    for sib in sorted(run_dir.parent.glob(f"{replicate}_*_pe_bulk")):
        meta = _BMMC_UNIT_RE.match(sib.name)
        if not meta or not sib.is_dir():
            continue
        beds = [path for path in _candidate_beds(sib) if path.is_file() and path.stat().st_size > 0]
        if beds:
            found.append((meta.group(2), beds[0]))
    return found if len(found) >= 2 else []


def _cohort_enrichment(run_dir: Path) -> Path | None:
    """Replicate-level g-chromVAR table, which is not stored inside one cell-type unit."""
    match = _BMMC_UNIT_RE.match(run_dir.name)
    if not match:
        return None
    replicate = match.group(1)
    root = run_dir.parent
    direct = sorted((root / replicate / "gchromvar").glob(f"{replicate}_footprint_*_enrichment.tsv"))
    hinted = [path for path in direct if "_HINT_" in path.name]
    for path in hinted + direct:
        if path.is_file():
            return path
    collected = root / "collect" / "scbenchmark" / "gchromvar" / f"{replicate}_enrichment.tsv"
    if collected.is_file():
        return collected
    return None


def _enrichment_in_dir(directory: Path) -> Path | None:
    direct = directory / "gchromvar.tsv"
    if direct.is_file():
        return direct
    zs = sorted(directory.glob("*_z.tsv"))
    return zs[0] if zs else None


def _resolve_bam(req: SummaryRequest, run_dir: Path) -> tuple[Path | None, str | None]:
    if req.bam:
        path = Path(req.bam)
        if not path.is_file():
            return None, f"BAM not found: {path}"
        return path, None
    pointer = run_dir / "assay_bam.path"
    if pointer.is_file():
        line = pointer.read_text(encoding="utf-8").strip().splitlines()
        if line and Path(line[0]).is_file():
            return Path(line[0]), None
    spec = _read_json(run_dir / "spec.json")
    if isinstance(spec, dict):
        library = spec.get("library") if isinstance(spec.get("library"), dict) else {}
        inputs = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
        for raw in (library.get("bam"), spec.get("bam"), inputs.get("bam")):
            if raw and Path(str(raw)).is_file():
                return Path(str(raw)), None
    prep = _read_json(run_dir / "prep" / "input.json")
    if isinstance(prep, dict) and prep.get("bam") and Path(str(prep["bam"])).is_file():
        return Path(str(prep["bam"])), None
    return None, None


def _q_table_snapshot_candidates(run_dir: Path, outdir: str | None) -> list[Path]:
    roots = [run_dir / "results_summary"]
    if outdir:
        roots.append(Path(outdir))
    names = ("q_table_snapshot.json", "intake_snapshot.json")
    return [root / name for root in roots for name in names]


def _load_confirmation(req: SummaryRequest, run_dir: Path) -> tuple[list[dict], list[dict], str]:
    path = Path(req.confirmation_json) if req.confirmation_json else run_dir / "mcp_session_record.json"
    if req.confirmation_json and not path.is_file():
        return [], [], f"The specified confirmation record does not exist: {path}"
    if not path.is_file():
        for snap in _q_table_snapshot_candidates(run_dir, req.outdir):
            if snap.is_file():
                path = snap
                break
    if not path.is_file():
        return [], [], ""
    body = _read_json(path)
    if not isinstance(body, dict):
        return [], [], f"The confirmation record is not a JSON object: {path}"
    table_a = body.get("table_a") if isinstance(body.get("table_a"), list) else []
    table_b = body.get("table_b") if isinstance(body.get("table_b"), list) else []
    table_a = [r for r in table_a if isinstance(r, dict)]
    table_b = [r for r in table_b if isinstance(r, dict)]
    return table_a, table_b, ""


def _sibling(run_dir: Path, suffix: str) -> Path:
    return run_dir.parent / f"{run_dir.name}{suffix}"


def _caller_from_spec(run_dir: Path) -> str | None:
    spec = _read_json(run_dir / "spec.json")
    if isinstance(spec, dict) and spec.get("caller"):
        return str(spec["caller"])
    summary = _read_json(run_dir / "footprints.summary.json")
    if isinstance(summary, dict) and summary.get("caller"):
        return str(summary["caller"])
    return None


def _scored_bed_near(annotations: Path, primary: Path | None) -> Path | None:
    sibling = annotations.parent / "footprints_scored.bed"
    if sibling.is_file():
        return sibling
    return primary


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

def _read_bed(path: Path, sample: str) -> list[Interval]:
    out: list[Interval] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            raw = line.strip()
            if not raw or raw.startswith(("#", "track", "browser")):
                continue
            parts = raw.split("\t") if "\t" in raw else raw.split()
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            score = _float_or_none(parts[4]) if len(parts) >= 5 else None
            name = parts[3] if len(parts) >= 4 else ""
            out.append(Interval(parts[0], start, end, score, sample, name))
    return out


def _score_map(path: Path, rank_of) -> dict[tuple[str, int, int], float]:
    found: dict[tuple[str, int, int], tuple[float, float]] = {}
    for iv in _read_bed(path, ""):
        if iv.score is None:
            continue
        key = (iv.chrom, iv.start, iv.end)
        strength = rank_of(iv.score)
        prev = found.get(key)
        if prev is None or strength > prev[0]:
            found[key] = (strength, iv.score)
    return {key: raw for key, (_strength, raw) in found.items()}


def _pooled_annotation_rows(cell_samples: list[tuple[str, Path, list[Interval]]],
                           run_dir: Path, rank_of, *,
                           motif_dir: Path | None = None,
                           caller: str | None = None) -> list[dict]:
    """Score each cell type's annotation table against that cell type's BED, then pool.

    A motif directory of per-cell tables has no single footprint_tf_annotations.tsv.
    Coordinates repeat across cell types, so scores cannot come from one pooled BED.
    Match each HINT/<slug>/footprints.bed to footprint_motif/<slug>/ (or --motif-dir/<slug>/).
    """
    rows: list[dict] = []
    for label, bed, intervals in cell_samples:
        path = motif_annotation.usable_tf_tsv(
            _annotation_for_cell(label, bed, run_dir, motif_dir=motif_dir),
            caller,
        )
        if path is None:
            continue
        rows.extend(_read_annotations(path, _score_map_from_intervals(intervals), rank_of))
    return rows


def _score_map_from_intervals(intervals: list[Interval]) -> dict[tuple[str, int, int], float]:
    out: dict[tuple[str, int, int], float] = {}
    for iv in intervals:
        if iv.score is not None:
            out[(iv.chrom, iv.start, iv.end)] = iv.score
    return out


def _read_annotations(path: Path, scores: dict[tuple[str, int, int], float],
                      rank_of) -> list[dict]:
    rows: list[dict] = []
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if not reader.fieldnames:
            return rows
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        c_chrom = fields.get("chr") or fields.get("chrom") or fields.get("chromosome")
        c_start = fields.get("start")
        c_end = fields.get("end")
        c_tf = fields.get("annotated_tfs") or fields.get("tf") or fields.get("tfs")
        if not (c_chrom and c_start and c_end and c_tf):
            return rows
        for rec in reader:
            try:
                start, end = int(rec[c_start]), int(rec[c_end])
            except (TypeError, ValueError):
                continue
            key = (rec[c_chrom], start, end)
            raw = scores.get(key)
            rows.append({
                "tfs": _split_tfs(rec.get(c_tf) or ""),
                "raw": raw,
                "strength": rank_of(raw) if raw is not None else None,
            })
    return rows


def _split_tfs(label: str) -> list[str]:
    text = label.strip()
    if text.lower() in {"", ".", "na", "nan", "none"}:
        return []
    for sep in _TF_SEPS:
        text = text.replace(sep, "\t")
    seen: list[str] = []
    for part in text.split("\t"):
        name = part.strip()
        if name and name not in seen:
            seen.append(name)
    return seen


def _tf_tables(rows: list[dict]) -> tuple[list[tuple], list[tuple]]:
    bucket: dict[str, list[dict]] = {}
    for row in rows:
        for tf in row["tfs"]:
            bucket.setdefault(tf, []).append(row)
    count_ranked = sorted(bucket.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    count_table = [_tf_row(i, tf, items) for i, (tf, items) in enumerate(count_ranked, start=1)]
    scored = [(tf, items) for tf, items in bucket.items()
              if any(r["strength"] is not None for r in items)]
    scored.sort(key=lambda kv: (
        -_mean([r["strength"] for r in kv[1] if r["strength"] is not None]),
        -len(kv[1]),
        kv[0],
    ))
    score_table = [_tf_row(i, tf, items) for i, (tf, items) in enumerate(scored, start=1)]
    return count_table, score_table


def _tf_row(rank: int, tf: str, items: list[dict]) -> tuple:
    raws = [r["raw"] for r in items if r["raw"] is not None]
    strengths = [r["strength"] for r in items if r["strength"] is not None]
    return (
        rank,
        tf,
        len(items),
        _fmt_num(_mean(strengths)) if strengths else "",
        _fmt_num(_median(strengths)) if strengths else "",
        _fmt_num(_mean(raws)) if raws else "",
        _fmt_num(_median(raws)) if raws else "",
    )


def _length_block(intervals: list[Interval], label: str) -> tuple[list[dict], list[dict], dict]:
    stats = _length_stats(label, intervals)
    return [stats], _length_counts([iv.width for iv in intervals]), stats


def _length_counts(widths: list[int], grid: list[int] | None = None) -> list[dict]:
    """Count at every integer length. The figure then groups these into 10 bp bins."""
    counts = Counter(int(w) for w in widths)
    if grid is None:
        if not counts:
            return []
        grid = list(range(min(counts), max(counts) + 1))
    return [{"length_bp": length, "n": counts.get(length, 0)} for length in grid]


_LENGTH_BIN_EDGES = (0, 10, 20, 30, 40, 50, 60)


def _sample_length_counts(counts: list[tuple[int, int]], cap: int, seed: int) -> list[int]:
    """Draw up to ``cap`` lengths with probability proportional to the histogram."""
    pairs = [(int(length), int(n)) for length, n in counts if int(n) > 0]
    total = sum(n for _length, n in pairs)
    if total <= 0:
        return []
    if total <= cap:
        out: list[int] = []
        for length, n in pairs:
            out.extend([length] * n)
        return out
    lengths: list[int] = []
    cum: list[int] = []
    running = 0
    for length, n in pairs:
        running += n
        lengths.append(length)
        cum.append(running)
    rng = random.Random(seed)
    return [lengths[bisect.bisect_right(cum, rng.randrange(total))] for _ in range(cap)]


def _stable_seed(label: str) -> int:
    return zlib.adler32(label.encode("utf-8")) & 0xFFFFFFFF


def _celltype_slug(label: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("._")
    return slug or "celltype"


def _count_rank_key(row: dict) -> tuple:
    return (-int(row["n"]), str(row["cell_type"]))


def _cell_count_rank_key(row: dict) -> tuple:
    return (-int(row["n_cells"]), str(row["cell_type"]))


def _length_rank_key(row: dict) -> tuple:
    """Longest median first. Mean breaks ties, then the cell-type name."""
    return (-float(row.get("median") or 0), -float(row.get("mean") or 0), str(row["cell_type"]))


def _celltype_rank_ends(rows: list[dict], n: int, key=None) -> tuple[list[dict], list[dict]]:
    """Both ends of a ranking. Short lists are returned once, with an empty bottom."""
    ordered = sorted(rows, key=key or _count_rank_key)
    if len(ordered) <= 2 * n:
        return ordered, []
    return ordered[:n], ordered[-n:]


def _length_bin_rows(counts: list[dict]) -> list[dict]:
    """10 bp bins through 60 bp, then one bar for everything longer. Matches the ITL23_3 length-bin chart."""
    edges = _LENGTH_BIN_EDGES
    labels = [f"{edges[i]}–{edges[i + 1]}" for i in range(len(edges) - 1)]
    labels.append(f">{edges[-1]}")
    totals = [0] * len(labels)
    for row in counts:
        length = int(row["length_bp"])
        n = int(row["n"])
        if length >= edges[-1]:
            totals[-1] += n
            continue
        for i in range(len(edges) - 1):
            if edges[i] <= length < edges[i + 1]:
                totals[i] += n
                break
    return [{"label": label, "n": n} for label, n in zip(labels, totals)]


def _length_stats(label: str, intervals: list[Interval]) -> dict:
    widths = sorted(iv.width for iv in intervals)
    return {
        "label": label,
        "n": len(widths),
        "median": _fmt_num(_median(widths)),
        "mean": _fmt_num(_mean(widths)),
        "min": widths[0] if widths else "",
        "max": widths[-1] if widths else "",
        "q25": _fmt_num(_quantile(widths, 0.25)),
        "q75": _fmt_num(_quantile(widths, 0.75)),
        "total_bp": sum(widths),
    }


def _merged_by_chrom(intervals: list[Interval]) -> tuple[dict[str, list[tuple[int, int]]], int]:
    """Merge overlapping footprints on each chromosome. Returns merged spans and covered bp."""
    grouped: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for iv in intervals:
        grouped[iv.chrom].append((iv.start, iv.end))
    merged: dict[str, list[tuple[int, int]]] = {}
    covered = 0
    for chrom, spans in grouped.items():
        spans.sort()
        start, end = spans[0]
        blocks: list[tuple[int, int]] = []
        for nxt, stop in spans[1:]:
            if nxt <= end:
                if stop > end:
                    end = stop
            else:
                blocks.append((start, end))
                start, end = nxt, stop
        blocks.append((start, end))
        merged[chrom] = blocks
        covered += sum(stop - begin for begin, stop in blocks)
    return merged, covered


def _intersection_bp(left: dict[str, list[tuple[int, int]]],
                     right: dict[str, list[tuple[int, int]]]) -> int:
    total = 0
    for chrom in left.keys() & right.keys():
        aa, bb = left[chrom], right[chrom]
        i = j = 0
        while i < len(aa) and j < len(bb):
            a0, a1 = aa[i]
            b0, b1 = bb[j]
            if a1 <= b0:
                i += 1
            elif b1 <= a0:
                j += 1
            else:
                total += (a1 if a1 < b1 else b1) - (a0 if a0 > b0 else b0)
                if a1 <= b1:
                    i += 1
                else:
                    j += 1
    return total


def _jaccard_matrix(samples: list[tuple[str, dict[str, list[tuple[int, int]]], int]]) -> list[list[float]]:
    n = len(samples)
    matrix = [[0.0] * n for _ in range(n)]
    for i in range(n):
        matrix[i][i] = 1.0
        for j in range(i + 1, n):
            inter = _intersection_bp(samples[i][1], samples[j][1])
            union = samples[i][2] + samples[j][2] - inter
            value = inter / union if union else 0.0
            matrix[i][j] = matrix[j][i] = value
    return matrix


def _average_linkage_order(distance: list[list[float]]) -> list[int]:
    """Leaf order from average-linkage clustering of a symmetric distance matrix."""
    n = len(distance)
    if n <= 1:
        return list(range(n))
    members: list[list[int]] = [[i] for i in range(n)]
    active = list(range(n))
    dist = [row[:] for row in distance]
    while len(active) > 1:
        best_i, best_j = active[0], active[1]
        best = dist[best_i][best_j]
        for a in range(len(active)):
            for b in range(a + 1, len(active)):
                left, right = active[a], active[b]
                if dist[left][right] < best:
                    best = dist[left][right]
                    best_i, best_j = left, right
        size_i, size_j = len(members[best_i]), len(members[best_j])
        members[best_i] = members[best_i] + members[best_j]
        for other in active:
            if other in (best_i, best_j):
                continue
            merged = (size_i * dist[best_i][other] + size_j * dist[best_j][other]) / (size_i + size_j)
            dist[best_i][other] = dist[other][best_i] = merged
        active.remove(best_j)
    return members[active[0]]


def _offdiag_vmax(matrix: list[list[float]]) -> float:
    off = sorted(matrix[i][j] for i in range(len(matrix)) for j in range(len(matrix)) if i != j)
    if not off:
        return 1.0
    idx = 0.98 * (len(off) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        value = off[lo]
    else:
        frac = idx - lo
        value = off[lo] * (1 - frac) + off[hi] * frac
    return max(0.05, float(value))


def _jaccard_sentence(labels: list[str], matrix: list[list[float]]) -> str:
    best = (labels[0], labels[1] if len(labels) > 1 else labels[0], 0.0)
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            if matrix[i][j] > best[2]:
                best = (labels[i], labels[j], matrix[i][j])
    return (f"Compared footprints from {len(labels)} cell types. "
            "Overlapping intervals on the same chromosome are merged first, then base-pair Jaccard is "
            "intersection length over union length, and average-linkage clustering uses 1 − Jaccard. "
            f"The closest pair is {best[0]} and {best[1]} (J={_fmt_num(best[2])}).")


def _plot_jaccard(path: Path, labels: list[str], matrix: list[list[float]]) -> list[str]:
    plt, ink, _muted, _grid = _style()
    n = len(labels)
    fig_w = min(22.0, max(6.2, 0.28 * n + 2.4))
    fig_h = max(5.2, 0.28 * n + 1.8)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    vmax = _offdiag_vmax(matrix)
    image = ax.imshow(matrix, cmap="viridis", vmin=0.0, vmax=vmax, aspect="equal", interpolation="nearest")
    tick = 5 if n > 24 else 8
    ax.set_xticks(range(n), labels, rotation=55, ha="right", fontsize=tick)
    ax.set_yticks(range(n), labels, fontsize=tick)
    ax.set_title("Footprint Jaccard")
    bar = fig.colorbar(image, ax=ax, fraction=0.046, pad=0.04)
    bar.set_label("Base-pair Jaccard")
    for spine in ax.spines.values():
        spine.set_color(ink)
        spine.set_linewidth(0.6)
    fig.tight_layout()
    return _save(fig, path)


def _classical_mds(distance: list[list[float]]) -> list[tuple[float, float]]:
    """Two coordinates from classical MDS of a symmetric distance matrix."""
    import numpy as np
    n = len(distance)
    d2 = np.asarray(distance, dtype=float) ** 2
    row_mean = d2.mean(axis=1, keepdims=True)
    col_mean = d2.mean(axis=0, keepdims=True)
    gram = -0.5 * (d2 - row_mean - col_mean + d2.mean())
    values, vectors = np.linalg.eigh(gram)
    order = np.argsort(values)[::-1]
    axes = []
    for rank in range(2):
        lam = float(values[order[rank]]) if n > rank else 0.0
        scale = math.sqrt(lam) if lam > 0 else 0.0
        column = vectors[:, order[rank]] if n > rank else np.zeros(n)
        axes.append((column * scale).tolist())
    return [(float(axes[0][i]), float(axes[1][i])) for i in range(n)]


def _mds_labels(labels: list[str], matrix: list[list[float]],
                coords: list[tuple[float, float]]) -> set[str]:
    """Name the closest pair and the points farthest from the cloud, not every cell type."""
    named: set[str] = set()
    best_i, best_j, best = 0, 1, matrix[0][1]
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            if matrix[i][j] > best:
                best_i, best_j, best = i, j, matrix[i][j]
    named.add(labels[best_i])
    named.add(labels[best_j])
    cx = sum(x for x, _y in coords) / len(coords)
    cy = sum(y for _x, y in coords) / len(coords)
    farthest = sorted(
        range(len(labels)),
        key=lambda i: -((coords[i][0] - cx) ** 2 + (coords[i][1] - cy) ** 2),
    )
    for i in farthest[:8]:
        named.add(labels[i])
    return named


def _plot_jaccard_mds(path: Path, labels: list[str], coords: list[tuple[float, float]],
                      highlight: set[str]) -> list[str]:
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.4, 5.6))
    ax.scatter([x for x, _y in coords], [y for _x, y in coords],
               s=28, color=_BAR, alpha=0.85, linewidths=0, zorder=2)
    for label, (x, y) in zip(labels, coords):
        if label not in highlight:
            continue
        ax.annotate(label, (x, y), textcoords="offset points", xytext=(4, 4),
                    fontsize=7, color=_ACCENT)
    ax.set_xlabel("MDS 1")
    ax.set_ylabel("MDS 2")
    ax.set_title("Footprint Jaccard (each point is a cell type)")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _cells_for_figure(cells: list[str], score: dict[str, float]) -> list[str]:
    """Keep every cell type until the heatmap would be too wide, then the top scores."""
    if len(cells) <= _CELLTYPE_FIGURE_CAP:
        return list(cells)
    return sorted(cells, key=lambda name: (-score.get(name, 0.0), name))[:_CELLTYPE_FIGURE_CAP]


def _peak_cell_types(rows: list[dict], tfs: list[str]) -> list[str]:
    """Cell type where each shown TF reaches its own maximum L. Ties take the name."""
    wanted = set(tfs)
    best: dict[str, tuple[float, str]] = {}
    for row in rows:
        tf = row["tf"]
        if tf not in wanted:
            continue
        value = float(row["log2_fc_vs_other"])
        cell = row["cell_type"]
        prev = best.get(tf)
        if prev is None or value > prev[0] or (value == prev[0] and cell < prev[1]):
            best[tf] = (value, cell)
    peaks: list[str] = []
    for tf in tfs:
        cell = best[tf][1]
        if cell not in peaks:
            peaks.append(cell)
    return peaks


def _specificity_cells(cells: list[str], score: dict[str, float], peaks: list[str]) -> list[str]:
    """Peak cell type of each shown TF, then the highest scores, capped at 20.

    The displayed order is still highest maximum L first. With fewer cell types
    than the cap, every cell type is kept in the input order.
    """
    if len(cells) <= _CELLTYPE_FIGURE_CAP:
        return list(cells)
    chosen: list[str] = []
    seen: set[str] = set()
    for cell in peaks:
        if cell not in seen:
            chosen.append(cell)
            seen.add(cell)
    if len(chosen) < _CELLTYPE_FIGURE_CAP:
        for cell in sorted(cells, key=lambda name: (-score.get(name, float("-inf")), name)):
            if cell in seen:
                continue
            chosen.append(cell)
            seen.add(cell)
            if len(chosen) >= _CELLTYPE_FIGURE_CAP:
                break
    return sorted(chosen, key=lambda name: (-score.get(name, float("-inf")), name))


def _add_footprint_jaccard(
    cell_samples: list[tuple[str, Path, list[Interval]]],
    tab_dir: Path,
    fig_dir: Path,
    doc: "_Doc",
    tables: list[str],
    figures: list[str],
    panels: dict[str, dict],
    conclusions: list[str],
    req: SummaryRequest | None = None,
    skipped: list[dict] | None = None,
    questions: list[dict] | None = None,
) -> None:
    packed: list[tuple[str, dict[str, list[tuple[int, int]]], int]] = []
    for label, _path, intervals in cell_samples:
        merged, covered = _merged_by_chrom(intervals)
        packed.append((label, merged, covered))
    labels = [item[0] for item in packed]
    matrix = _jaccard_matrix(packed)
    raw_path = tab_dir / "jaccard_matrix.tsv"
    _write_square(raw_path, labels, matrix)
    tables.append(str(raw_path))
    distance = [[0.0 if i == j else 1.0 - matrix[i][j] for j in range(len(labels))] for i in range(len(labels))]
    order = _average_linkage_order(distance)
    ordered_labels = [labels[i] for i in order]
    ordered = [[matrix[i][j] for j in order] for i in order]
    clustered_path = tab_dir / "jaccard_matrix_clustered.tsv"
    order_path = tab_dir / "jaccard_cluster_order.tsv"
    _write_square(clustered_path, ordered_labels, ordered)
    _write_tsv(order_path, ["order", "cell_type"], [
        {"order": rank, "cell_type": name} for rank, name in enumerate(ordered_labels, start=1)
    ])
    tables += [str(clustered_path), str(order_path)]
    # The scatter is always drawn. The clustered heatmap is readable only while
    # the number of cell types stays within the figure cap.
    show_heatmap = len(labels) <= _CELLTYPE_FIGURE_CAP
    coords = _classical_mds(distance)
    embed_path = tab_dir / "jaccard_mds.tsv"
    _write_tsv(embed_path, ["cell_type", "mds_1", "mds_2"], [
        {"cell_type": label, "mds_1": f"{x:.6f}", "mds_2": f"{y:.6f}"}
        for label, (x, y) in zip(labels, coords)
    ])
    tables.append(str(embed_path))
    highlight = _mds_labels(labels, matrix, coords)
    fig = _plot_jaccard_mds(fig_dir / "footprint_jaccard.png", labels, coords, highlight)
    figures += fig
    heat_fig: list[str] = []
    if show_heatmap:
        heat_fig = _plot_jaccard(fig_dir / "footprint_jaccard_heatmap.png", ordered_labels, ordered)
        figures += heat_fig
    if show_heatmap:
        embed_note = (f"The scatter is classical MDS of 1 − Jaccard, one point per cell type. "
                      f"With {len(labels)} cell types (at most {_CELLTYPE_FIGURE_CAP}), "
                      "the clustered heatmap is drawn as well. "
                      f"Coordinates: `{_rel(embed_path, fig_dir.parent)}`.")
    else:
        embed_note = (f"There are {len(labels)} cell types, more than {_CELLTYPE_FIGURE_CAP}, "
                      "so the clustered heatmap is not drawn. "
                      "The scatter is classical MDS of 1 − Jaccard, one point per cell type. "
                      f"Coordinates: `{_rel(embed_path, fig_dir.parent)}`. The full matrix is still in the tables.")
    pair = _jaccard_sentence(labels, matrix)
    best_i, best_j, best_value = 0, 1, matrix[0][1]
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            if matrix[i][j] > best_value:
                best_i, best_j, best_value = i, j, matrix[i][j]
    conclusions.append(pair)
    panels["footprint_jaccard"] = {
        "n_celltypes": len(labels),
        "closest_a": labels[best_i],
        "closest_b": labels[best_j],
        "closest_jaccard": best_value,
        "definition": "merged_base_pair_jaccard",
        "presentation": "mds+heatmap" if show_heatmap else "mds",
        "heatmap": show_heatmap,
    }
    doc.h2("Footprint Jaccard clustering")
    doc.p(pair)
    doc.p(embed_note)
    conclusions.append(embed_note)
    if fig:
        doc.image(_rel(Path(fig[0]), fig_dir.parent),
                  "Each point is one cell type; distance is 1 − Jaccard")
    if heat_fig:
        doc.image(_rel(Path(heat_fig[0]), fig_dir.parent),
                  "Jaccard clustering of cell-type footprints")
    doc.p(f"Raw matrix: `{_rel(raw_path, fig_dir.parent)}`. "
          f"Clustered matrix: `{_rel(clustered_path, fig_dir.parent)}`. "
          f"Order: `{_rel(order_path, fig_dir.parent)}`.")
    if req is not None and len(labels) >= 3:
        _append_jaccard_by_class(
            req, labels, distance, tab_dir, fig_dir, doc, tables, figures, panels,
            conclusions, skipped if skipped is not None else [],
            questions if questions is not None else [],
        )


_CLASS_TABLE_NAMES = (
    "cell_class.tsv",
    "celltype_class.tsv",
    "cell_type_class.tsv",
    "major_class.tsv",
    "cell_classes.tsv",
)
_CELL_CLASS_COLUMNS = ("cell_type", "celltype", "cell type", "label", "name")
_CLASS_COLUMNS = ("class", "cell_class", "cell class", "major_class", "group")
_CLASS_COLOR_COLUMNS = ("cell class color", "class_color", "class color")
_CLASS_TYPE_NAME_COLUMNS = ("cell type name", "cell_type_name", "type_name")
_SUBCLASS_COLUMNS = ("cell subclass", "subclass", "cell_subclass")
_XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_MARKERS = ("o", "D", "s", "^", "P")
_CLASS_ORDER = (
    "IT excitatory",
    "Deep excitatory",
    "Inhibitory",
    "Striatal MSN",
    "Glia",
    "Cerebellum",
    "Vascular",
    "Other",
)
_NAMED_CLASS_COLOR = {
    "IT excitatory": "#0072B2",
    "Deep excitatory": "#56B4E9",
    "Inhibitory": "#E69F00",
    "Striatal MSN": "#D55E00",
    "Glia": "#009E73",
    "Cerebellum": "#CC79A7",
    "Vascular": "#882255",
    "Other": "#7A7A7A",
    "Unassigned": "#BBBBBB",
}
_CLASS_PALETTE = (
    "#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7",
    "#56B4E9", "#882255", "#332288", "#44AA99", "#999933",
)


def _class_search_roots(req: SummaryRequest) -> list[Path]:
    roots = [Path(req.run_dir), Path(req.run_dir).parent]
    if req.footprint_dir is not None:
        roots.append(Path(req.footprint_dir))
    outdir = Path(req.outdir) if req.outdir else Path(req.run_dir) / "results_summary"
    roots.append(outdir / "tables")
    roots.append(Path(req.run_dir) / "results_summary" / "tables")
    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = os.path.normpath(str(root))
        if key in seen:
            continue
        seen.add(key)
        found.append(root)
    return found


@dataclass
class _ClassRecord:
    cell_id: str
    class_name: str
    type_name: str = ""
    subclass: str = ""


@dataclass
class _ClassTable:
    records: list[_ClassRecord]
    colors: dict[str, str]
    order: list[str]
    path: Path


@dataclass
class _ClassAssignment:
    by_label: dict[str, str] | None
    source: str
    colors: dict[str, str] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)


def _xlsx_col(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch.upper()) - 64)
    return idx - 1


def _xlsx_grid(path: Path) -> list[list[str]] | None:
    """First worksheet of an xlsx, using shared strings. None when it is not a workbook."""
    import zipfile
    from xml.etree import ElementTree as ET

    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in root.findall("m:si", _XLSX_NS):
                    texts = [
                        node.text or ""
                        for node in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                    ]
                    shared.append("".join(texts))
            sheet_name = next((name for name in names if name.startswith("xl/worksheets/sheet")), None)
            if sheet_name is None:
                return None
            root = ET.fromstring(zf.read(sheet_name))
    except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError):
        return None
    grid: list[list[str]] = []
    for row in root.findall("m:sheetData/m:row", _XLSX_NS):
        values: list[str] = []
        for cell in row.findall("m:c", _XLSX_NS):
            idx = _xlsx_col(cell.get("r") or "")
            if idx < 0:
                continue
            while len(values) <= idx:
                values.append("")
            node = cell.find("m:v", _XLSX_NS)
            text = "" if node is None or node.text is None else node.text
            if cell.get("t") == "s":
                try:
                    text = shared[int(text)]
                except (ValueError, IndexError):
                    text = ""
            elif cell.get("t") == "inlineStr":
                bits = cell.findall(".//m:t", _XLSX_NS)
                text = "".join(bit.text or "" for bit in bits)
            values[idx] = text
        if any(value.strip() for value in values):
            grid.append(values)
    return grid or None


def _class_table_from_rows(rows: list[dict[str, str]], path: Path) -> _ClassTable | None:
    """cell type + class rows. CATLAS Table S4 uses ``Cell type`` and ``Cell class``."""
    if not rows:
        return None
    fields = {name.strip().casefold(): name for name in rows[0] if name}
    cell_key = next((fields[name] for name in _CELL_CLASS_COLUMNS if name in fields), None)
    class_key = next((fields[name] for name in _CLASS_COLUMNS if name in fields), None)
    if cell_key is None or class_key is None or cell_key == class_key:
        return None
    color_key = next((fields[name] for name in _CLASS_COLOR_COLUMNS if name in fields), None)
    type_key = next((fields[name] for name in _CLASS_TYPE_NAME_COLUMNS if name in fields), None)
    subclass_key = next((fields[name] for name in _SUBCLASS_COLUMNS if name in fields), None)
    records: list[_ClassRecord] = []
    colors: dict[str, str] = {}
    order: list[str] = []
    for row in rows:
        cell = (row.get(cell_key) or "").strip()
        label = (row.get(class_key) or "").strip()
        if not cell or not label:
            continue
        type_name = (row.get(type_key) or "").strip() if type_key else ""
        subclass = (row.get(subclass_key) or "").strip() if subclass_key else ""
        records.append(_ClassRecord(cell, label, type_name, subclass))
        if label not in order:
            order.append(label)
        if color_key and label not in colors:
            color = (row.get(color_key) or "").strip()
            if color:
                colors[label] = color if color.startswith("#") else f"#{color}"
    if not records:
        return None
    return _ClassTable(records, colors, order, path)


def _read_delimited_rows(path: Path) -> list[dict[str, str]] | None:
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            sample = fh.read(4096)
            fh.seek(0)
            if not sample.strip():
                return None
            header = sample.splitlines()[0]
            comma = path.suffix.lower() == ".csv" or header.count(",") > header.count("\t")
            reader = csv.DictReader(fh, delimiter="," if comma else "\t")
            if not reader.fieldnames:
                return None
            return [{key: value or "" for key, value in row.items() if key} for row in reader]
    except OSError:
        return None


def _read_class_table(path: Path) -> _ClassTable | None:
    """A class table from TSV, CSV, or an xlsx such as CATLAS Table S4."""
    if path.suffix.lower() == ".xlsx":
        grid = _xlsx_grid(path)
        if not grid:
            return None
        width = max(len(row) for row in grid)
        header = [cell.strip() for cell in grid[0]]
        while len(header) < width:
            header.append("")
        rows = []
        for raw in grid[1:]:
            padded = list(raw) + [""] * (width - len(raw))
            rows.append({header[i]: padded[i].strip() for i in range(width) if header[i]})
        return _class_table_from_rows(rows, path) if rows else None
    delimited = _read_delimited_rows(path)
    if not delimited:
        return None
    return _class_table_from_rows(delimited, path)


def _resolve_cell_class(req: SummaryRequest) -> tuple[_ClassTable | None, str | None, list[str]]:
    """Return the table, a question when the user must answer, and candidate paths."""
    if req.cell_class_tsv is not None:
        path = Path(req.cell_class_tsv)
        table = _read_class_table(path) if path.is_file() else None
        if table is None:
            ask = (
                f"Could not read the specified class table: {path}. "
                "The header needs cell_type (or Cell type) and class (or Cell class). "
                "TSV, CSV, and xlsx all work, for example CATLAS Table S4. "
                "Please supply a different table."
            )
            return None, ask, [str(path)]
        return table, None, [str(path)]
    candidates: list[_ClassTable] = []
    for root in _class_search_roots(req):
        if not root.is_dir():
            continue
        for name in _CLASS_TABLE_NAMES:
            path = root / name
            if not path.is_file():
                continue
            table = _read_class_table(path)
            if table is not None:
                candidates.append(table)
    if len(candidates) == 1:
        return candidates[0], None, [str(candidates[0].path)]
    roots = ", ".join(str(root) for root in _class_search_roots(req))
    names = ", ".join(_CLASS_TABLE_NAMES)
    if not candidates:
        ask = (
            "Coloring the footprint Jaccard plot by class needs a table from cell type to class, "
            "with columns cell_type and class. An xlsx works too (for example Cell type and Cell class "
            "in CATLAS Table S4), passed as cell_class_tsv. "
            f"Looked in {roots} for {names}, and found none. Please provide the path to that table."
        )
        return None, ask, []
    listed = ", ".join(str(table.path) for table in candidates)
    ask = f"Found more than one class table. Please specify which one to use: {listed}."
    return None, ask, [str(table.path) for table in candidates]


def _alnum_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", name).upper()


def _match_class_record(label: str, table: _ClassTable, by_key: dict[str, _ClassRecord]) -> _ClassRecord | None:
    """Match a run slug to a table id.

    Separators are ignored, so ``ITL23_3`` matches ``IT-L2/3-3``. A slug that
    drops a trailing ``-1`` matches that id (``LAMP5`` → ``LAMP5-1``). Two or
    more tokens can match the cell-type name (``LAMP5_LHX6`` → ``LAMP5-2``).
    """
    key = _alnum_key(label)
    if key in by_key:
        return by_key[key]
    trimmed = by_key.get(key + "1")
    if trimmed is not None:
        return trimmed
    tokens = [tok for tok in re.split(r"[^A-Za-z0-9]+", label) if len(tok) >= 3]
    if len(tokens) < 2:
        return None
    hits = [
        rec for rec in table.records
        if all(tok.casefold() in f"{rec.cell_id} {rec.type_name}".casefold() for tok in tokens)
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def _classes_for_labels(table: _ClassTable, labels: list[str]) -> dict[str, str]:
    by_key: dict[str, _ClassRecord] = {}
    for rec in table.records:
        by_key.setdefault(_alnum_key(rec.cell_id), rec)
    found: dict[str, str] = {}
    for label in labels:
        rec = _match_class_record(label, table, by_key)
        found[label] = rec.class_name if rec is not None else "Unassigned"
    return found


def _ordered_class_names(names: list[str], preferred: list[str] | None = None) -> list[str]:
    present: list[str] = []
    for name in names:
        if name not in present:
            present.append(name)
    if preferred:
        ordered = [name for name in preferred if name in present]
        rest = [name for name in present if name not in ordered and name != "Unassigned"]
    else:
        ordered = [name for name in _CLASS_ORDER if name in present]
        rest = sorted(name for name in present if name not in ordered and name != "Unassigned")
    ordered += rest
    if "Unassigned" in present:
        ordered.append("Unassigned")
    return ordered


def _prefix_cell_class(name: str) -> str:
    """Brain cell-type prefix classes used when no class table is supplied.

    Vascular is split out of glia. Names that match none of the prefixes are Other.
    """
    if name.startswith(("SMC", "EC", "CHO")):
        return "Vascular"
    if name.startswith(("ITL", "ITV")):
        return "IT excitatory"
    if name.startswith(("PVALB", "PV_", "SST", "VIP", "LAMP5", "SNCG")):
        return "Inhibitory"
    if name.startswith(("OGC", "OPC", "COP", "ASC", "MGC")):
        return "Glia"
    if name.startswith(("MSN", "D1", "D2")):
        return "Striatal MSN"
    if name.startswith(("PKJ", "CB")):
        return "Cerebellum"
    if name.startswith(("CT_", "L6", "NP_", "ET", "FOXP2")):
        return "Deep excitatory"
    return "Other"


def _cells_vs_footprints_classes(req: SummaryRequest, rows: list[dict]) -> _ClassAssignment:
    """Class of each cell type, from a class table or from name prefixes.

    A single class table wins, including an xlsx such as CATLAS Table S4.
    Several candidate tables are left unresolved, the same as the Jaccard
    coloring. Prefixes are used only when they split the points into at least
    two named classes.
    """
    table, _ask, candidates = _resolve_cell_class(req)
    labels = [str(row["cell_type"]) for row in rows]
    if table is not None:
        return _ClassAssignment(
            _classes_for_labels(table, labels), str(table.path), table.colors, table.order,
        )
    if candidates:
        return _ClassAssignment(None, "")
    guessed = {label: _prefix_cell_class(label) for label in labels}
    if len({name for name in guessed.values() if name != "Other"}) < 2:
        return _ClassAssignment(None, "")
    return _ClassAssignment(guessed, "name_prefix")


def _class_colors(classes: list[str], preferred: dict[str, str] | None = None) -> dict[str, str]:
    assigned: dict[str, str] = {}
    used: set[str] = set()
    for name in classes:
        if preferred and preferred.get(name):
            assigned[name] = preferred[name]
            used.add(preferred[name])
        elif name in _NAMED_CLASS_COLOR:
            assigned[name] = _NAMED_CLASS_COLOR[name]
            used.add(_NAMED_CLASS_COLOR[name])
    spare = [color for color in _CLASS_PALETTE if color not in used]
    spare_i = 0
    for name in classes:
        if name in assigned:
            continue
        if spare_i < len(spare):
            assigned[name] = spare[spare_i]
            spare_i += 1
        else:
            assigned[name] = _CLASS_PALETTE[spare_i % len(_CLASS_PALETTE)]
            spare_i += 1
    return assigned


def _class_markers(classes: list[str], colors: dict[str, str]) -> dict[str, str]:
    """Circle unless two classes share a hex, in which case the later one changes shape.

    CATLAS Table S4 gives GABA and GABA+Dopa the same blue.
    """
    seen: dict[str, int] = {}
    markers: dict[str, str] = {}
    for name in classes:
        n = seen.get(colors.get(name, ""), 0)
        markers[name] = _MARKERS[min(n, len(_MARKERS) - 1)]
        seen[colors.get(name, "")] = n + 1
    return markers


def _class_legend(ax, n_groups: int, title: str) -> None:
    """Place the class/subclass legend; use two columns when there are many groups."""
    many = n_groups > 16
    ax.legend(
        frameon=False,
        loc="center left",
        bbox_to_anchor=(1.02, 0.5),
        handletextpad=0.35,
        borderaxespad=0,
        title=title,
        fontsize=6 if many else 8,
        title_fontsize=7 if many else 9,
        labelspacing=0.25 if many else 0.4,
        ncol=2 if n_groups > 24 else 1,
        columnspacing=0.8,
        markerscale=0.85 if many else 1.0,
    )


def _plot_jaccard_by_class(path: Path, labels: list[str], coords: list[tuple[float, float]],
                           class_of: dict[str, str], colors: dict[str, str] | None = None,
                           order: list[str] | None = None, *,
                           title: str = "Footprint Jaccard, colored by cell class",
                           legend_title: str = "Cell class") -> list[str]:
    """MDS scatter colored by a supplied cell-class table. Same geometry as the exploratory figure."""
    plt, ink, _muted, grid = _style()
    ordered = _ordered_class_names(
        [class_of.get(label) or "Unassigned" for label in labels], order,
    )
    many = len(ordered) > 16
    fig_w = 11.2 if many else 8.6
    fig_h = 8.4 if many else 6.4
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    counts = Counter(class_of.get(label) or "Unassigned" for label in labels)
    palette = _class_colors(ordered, colors)
    markers = _class_markers(ordered, palette)
    for group in ordered:
        subset = [
            (x, y) for label, (x, y) in zip(labels, coords)
            if (class_of.get(label) or "Unassigned") == group
        ]
        if not subset:
            continue
        ax.scatter(
            [x for x, _y in subset],
            [y for _x, y in subset],
            s=42 if not many else 36,
            color=palette[group],
            marker=markers[group],
            alpha=0.92,
            linewidths=0.45,
            edgecolors="white",
            zorder=3,
            label=f"{group} ({counts[group]})",
        )
        if group != "Unassigned" and len(ordered) <= 12:
            cx = _median([x for x, _y in subset])
            cy = _median([y for _x, y in subset])
            ax.annotate(
                group, (cx, cy), textcoords="offset points", xytext=(0, 8),
                fontsize=8, color=ink, ha="center", va="bottom", zorder=4,
                bbox={"boxstyle": "round,pad=0.15", "fc": "white", "ec": "none", "alpha": 0.85},
            )
    ax.set_xlabel("MDS 1")
    ax.set_ylabel("MDS 2")
    ax.set_title(title)
    _class_legend(ax, len(ordered), legend_title)
    _finish_axes(ax, ink, grid)
    ax.grid(True, axis="both", color=grid, linewidth=0.6)
    fig.tight_layout()
    return _save(fig, path)


def _append_jaccard_by_class(
    req: SummaryRequest,
    labels: list[str],
    distance: list[list[float]],
    tab_dir: Path,
    fig_dir: Path,
    doc: "_Doc",
    tables: list[str],
    figures: list[str],
    panels: dict[str, dict],
    conclusions: list[str],
    skipped: list[dict],
    questions: list[dict],
) -> None:
    table, ask, candidates = _resolve_cell_class(req)
    if ask or table is None:
        skipped.append({"panel": "footprint_jaccard_by_class", "reason": ask or "no_cell_class"})
        questions.append({
            "id": "cell_class",
            "panel": "footprint_jaccard_by_class",
            "ask": ask or "Please provide a table from cell type to class (columns cell_type and class).",
            "candidates": candidates,
        })
        return
    coords = _classical_mds(distance)
    class_of = _classes_for_labels(table, labels)
    unassigned = [label for label, name in class_of.items() if name == "Unassigned"]
    embed_path = tab_dir / "cell_class_mds.tsv"
    _write_tsv(embed_path, ["cell_type", "class", "mds_1", "mds_2"], [
        {
            "cell_type": label,
            "class": class_of[label],
            "mds_1": f"{x:.6f}",
            "mds_2": f"{y:.6f}",
        }
        for label, (x, y) in zip(labels, coords)
    ])
    tables.append(str(embed_path))
    fig = _plot_jaccard_by_class(
        fig_dir / "footprint_jaccard_by_class.png", labels, coords, class_of,
        table.colors, table.order,
    )
    figures += fig
    named = [name for name in _ordered_class_names(list(class_of.values()), table.order)
             if name != "Unassigned"]
    n_classes = len(named)
    panels["footprint_jaccard_by_class"] = {
        "table": str(table.path),
        "n_celltypes": len(labels),
        "n_classes": n_classes,
        "n_unassigned": len(unassigned),
        "classes": named,
    }
    sentence = (
        f"The Jaccard scatter is colored by class, using `{_rel(table.path, fig_dir.parent)}`, "
        f"{n_classes} classes: {', '.join(named)}."
    )
    if unassigned:
        sentence += f" {len(unassigned)} cell types are not in this table and are shown as Unassigned."
    sentence += " To use a different table, pass its path as cell_class_tsv."
    conclusions.append(sentence)
    doc.p(sentence)
    if fig:
        doc.image(_rel(Path(fig[0]), fig_dir.parent), "Each point is one cell type, colored by class")
    doc.p(f"Classes and coordinates: `{_rel(embed_path, fig_dir.parent)}`.")


def _write_square(path: Path, labels: list[str], matrix: list[list[float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(["cell_type", *labels])
        for label, row in zip(labels, matrix):
            writer.writerow([label, *[f"{value:.6f}" for value in row]])


def _celltype_tables(samples: list[tuple[str, Path, list[Interval]]]) -> tuple[list[dict], list[dict]]:
    summary = [_length_stats(label, ivs) | {"cell_type": label}
               for label, _path, ivs in samples]
    # _length_stats uses "label"; keep cell_type and drop the duplicate key name in a stable order
    ordered = []
    for row in summary:
        ordered.append({
            "cell_type": row["cell_type"],
            "n": row["n"],
            "median": row["median"],
            "mean": row["mean"],
            "min": row["min"],
            "max": row["max"],
            "q25": row["q25"],
            "q75": row["q75"],
            "total_bp": row["total_bp"],
        })
    ordered.sort(key=lambda r: (-int(r["n"]), r["cell_type"]))
    by_name = {label: [iv.width for iv in ivs] for label, _p, ivs in samples}
    pooled = [w for widths in by_name.values() for w in widths]
    grid = list(range(min(pooled), max(pooled) + 1)) if pooled else []
    curve = []
    for label, _path, _ivs in samples:
        for row in _length_counts(by_name[label], grid):
            curve.append({"cell_type": label, **row})
    return ordered, curve


def _read_enrichment(path: Path) -> tuple[list[dict], list[dict], str, str | None]:
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if not reader.fieldnames:
            return [], [], "", "no_enrichment"
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        c_cell = fields.get("cell_type") or fields.get("celltype") or fields.get("cell")
        c_trait = fields.get("trait_id") or fields.get("trait") or fields.get("phenotype")
        c_score = next((fields[name] for name in _SCORE_COLUMNS if name in fields), None)
        if not c_cell or not c_score:
            return [], [], "", "no_enrichment"
        parsed = []
        for rec in reader:
            label = (rec.get(c_cell) or "").strip()
            score = _float_or_none(rec.get(c_score))
            if not label or score is None:
                continue
            trait = (rec.get(c_trait) or "").strip() if c_trait else ""
            extra = {fields[name]: rec.get(fields[name], "")
                     for name in _SCORE_COLUMNS if name in fields}
            parsed.append((label, trait, score, extra))
    parsed.sort(key=lambda item: (-item[2], item[0], item[1]))
    pairs = [_enrichment_row(i, label, trait, score, extra, c_score, fields)
             for i, (label, trait, score, extra) in enumerate(parsed, start=1)]
    if c_trait:
        best: dict[str, tuple] = {}
        for label, trait, score, extra in parsed:
            prev = best.get(label)
            if prev is None or score > prev[1]:
                best[label] = (trait, score, extra)
        ordered = sorted(best.items(), key=lambda kv: (-kv[1][1], kv[0]))
        rows = [
            _enrichment_row(i, label, trait, score, extra, c_score, fields, with_trait=True)
            for i, (label, (trait, score, extra)) in enumerate(ordered, start=1)
        ]
        return rows, pairs, c_score, None
    return pairs, [], c_score, None


def _enrichment_row(rank: int, label: str, trait: str, score: float, extra: dict,
                    score_col: str, fields: dict, with_trait: bool = False) -> dict:
    shown = f"{label} · {trait}" if with_trait and trait else label
    row = {
        "rank": rank,
        "cell_type": shown,
        "score": _fmt_num(score),
        "score_column": score_col,
    }
    if trait:
        row["trait"] = trait
    for name in _SCORE_COLUMNS:
        if name in fields:
            row[name] = extra.get(fields[name], "")
    return row


def _top_footprints(intervals: list[Interval], rank_of, n: int) -> list[Interval]:
    """Strongest footprints first. Ties keep the narrower interval, then genomic order."""
    scored = [iv for iv in intervals if iv.score is not None]
    scored.sort(key=lambda iv: (-rank_of(iv.score), iv.width, iv.chrom, iv.start))
    return scored[: max(0, n)]


def _motifs_for(path: Path | None, keys: set[tuple[str, int, int]]) -> dict[tuple[str, int, int], list[str]]:
    """TF names on the requested footprint coordinates. Missing keys are unlabeled."""
    found: dict[tuple[str, int, int], list[str]] = {}
    if path is None or not path.is_file() or not keys:
        return found
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if not reader.fieldnames:
            return found
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        c_chrom = fields.get("chr") or fields.get("chrom") or fields.get("chromosome")
        c_start = fields.get("start")
        c_end = fields.get("end")
        c_tf = fields.get("annotated_tfs") or fields.get("tf") or fields.get("tfs")
        if not (c_chrom and c_start and c_end and c_tf):
            return found
        for rec in reader:
            try:
                key = (rec[c_chrom], int(rec[c_start]), int(rec[c_end]))
            except (TypeError, ValueError):
                continue
            if key not in keys:
                continue
            names = _split_tfs(rec.get(c_tf) or "")
            if names:
                found[key] = names
            if len(found) == len(keys):
                break
    return found


def _profile_window(iv: Interval, flank: int) -> tuple[tuple[int, int], bool]:
    start0 = max(0, iv.start - flank)
    end0 = iv.end + flank
    if end0 - start0 <= MAX_PROFILE_BP:
        return (start0, end0), False
    if iv.width >= MAX_PROFILE_BP:
        mid = (iv.start + iv.end) // 2
        start0 = max(0, mid - MAX_PROFILE_BP // 2)
        return (start0, start0 + MAX_PROFILE_BP), True
    extra = MAX_PROFILE_BP - iv.width
    start0 = max(0, iv.start - extra // 2)
    return (start0, start0 + MAX_PROFILE_BP), True


def _depth_for(chrom: str, window: tuple[int, int], bam: Path | None,
               injected: list[tuple[str, int, int]] | None,
               bam_err: str | None) -> tuple[list[tuple[int, int]], str | None]:
    start0, end0 = window
    if injected is not None:
        by_pos = {pos: depth for c, pos, depth in injected if c == chrom and start0 <= pos < end0}
        return [(pos, by_pos.get(pos, 0)) for pos in range(start0, end0)], None
    if bam_err or bam is None:
        return [], bam_err
    return _samtools_depth(bam, chrom, start0, end0)


def _samtools_depth(bam: Path, chrom: str, start0: int, end0: int) -> tuple[list[tuple[int, int]], str | None]:
    start1 = start0 + 1
    end1 = max(start1, end0)
    region = f"{chrom}:{start1}-{end1}"
    last_err = "samtools depth failed"
    for extra in (["-a"], []):
        try:
            proc = subprocess.run(
                ["samtools", "depth", *extra, "-r", region, str(bam)],
                capture_output=True, text=True, timeout=180, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [], str(exc)
        if proc.returncode != 0:
            last_err = (proc.stderr or proc.stdout or last_err)
            continue
        by_pos: dict[int, int] = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            pos0 = int(parts[1]) - 1
            if start0 <= pos0 < end0:
                by_pos[pos0] = int(float(parts[2]))
        return [(pos, by_pos.get(pos, 0)) for pos in range(start0, end0)], None
    return [], last_err


def _write_confirmation(tab_dir: Path, table_a: list[dict], table_b: list[dict]) -> list[str]:
    paths = []
    if table_a:
        path = tab_dir / "confirmation_table_a.tsv"
        _write_tsv(path, _columns(table_a), _rows(table_a))
        paths.append(str(path))
    if table_b:
        path = tab_dir / "confirmation_table_b.tsv"
        _write_tsv(path, _columns(table_b), _rows(table_b))
        paths.append(str(path))
    return paths


def _columns(rows: list[dict]) -> list[str]:
    present: list[str] = []
    for row in rows:
        for key in row:
            if key not in present:
                present.append(key)
    head = [key for key in _CONFIRM_COLUMNS if key in present]
    tail = [key for key in present if key not in head]
    return head + tail


def _rows(records: list[dict]) -> list[list]:
    cols = _columns(records)
    out = []
    for rec in records:
        out.append([_cell(rec.get(col, "")) for col in cols])
    return out


def _cell(value: object) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    elif value is None:
        text = ""
    else:
        text = str(value)
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------

def _style():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ink, muted, grid = "#1D3557", "#6C757D", "#DEE2E6"
    try:
        import plot_theme as theme
        theme.apply_style()
        ink = theme.UI_COLORS.ink
        muted = theme.UI_COLORS.text_muted
        grid = theme.UI_COLORS.grid
    except Exception:
        plt.rcParams.update({"axes.unicode_minus": False, "font.size": 11})
    return plt, ink, muted, grid


def _finish_axes(ax, ink: str, grid: str) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", color=grid, linewidth=0.6)
    ax.tick_params(colors=ink)


def _save(fig, path: Path) -> list[str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Rewrite default "cell type" titles/labels when --group-label is not cell type.
    for text in getattr(fig, "texts", []) or []:
        try:
            text.set_text(_uw(text.get_text()))
        except Exception:
            pass
    for ax in getattr(fig, "axes", []) or []:
        try:
            title = ax.get_title()
            if title:
                ax.set_title(_uw(title))
            xlabel = ax.get_xlabel()
            if xlabel:
                ax.set_xlabel(_uw(xlabel))
            ylabel = ax.get_ylabel()
            if ylabel:
                ax.set_ylabel(_uw(ylabel))
            for text in getattr(ax, "texts", []) or []:
                text.set_text(_uw(text.get_text()))
        except Exception:
            pass
    fig.savefig(path, dpi=200, bbox_inches="tight")
    pdf = path.with_suffix(".pdf")
    fig.savefig(pdf, bbox_inches="tight")
    fig.clf()
    import matplotlib.pyplot as plt
    plt.close(fig)
    return [str(path), str(pdf)]


def _record_figure(doc: _Doc, figure_id: str, *, status: str, sources: list[str],
                   rel: str | None = None) -> dict:
    """Write the shared explanation under a figure, and keep one metadata record."""
    meta = figure_catalog.explain(figure_id, status=status, source_artifacts=sources)
    doc.records.append(meta)
    doc.h3(meta["title"])
    doc.p(meta["description"])
    doc.p(meta["interpretation"])
    doc.p(
        f"Stage: {meta['analysis_stage']}. Method: {meta['generation_method']} "
        f"Sources: {', '.join(meta['source_artifacts'])}."
    )
    if meta["limitations"]:
        doc.p(f"Limitations: {meta['limitations']}")
    if rel and status == "generated":
        doc.image(rel, meta["description"])
    return meta


def _note_unavailable(doc: _Doc, skipped: list[dict], figure_id: str, reason: str,
                      sources: list[str]) -> None:
    meta = figure_catalog.explain(figure_id, status="unavailable", source_artifacts=sources)
    meta["limitations"] = reason
    doc.records.append(meta)
    skipped.append({"panel": figure_id, "reason": reason})


def _gaussian_smooth(values: list[float], sigma: float = 1.0) -> list[float]:
    if sigma <= 0 or not values:
        return list(values)
    radius = max(1, int(round(3 * sigma)))
    kernel = [math.exp(-0.5 * (offset / sigma) ** 2) for offset in range(-radius, radius + 1)]
    total = sum(kernel)
    kernel = [weight / total for weight in kernel]
    smoothed: list[float] = []
    for index in range(len(values)):
        acc = 0.0
        for offset, weight in enumerate(kernel):
            source = index + offset - radius
            if 0 <= source < len(values):
                acc += values[source] * weight
        smoothed.append(acc)
    return smoothed


def _plot_length(path: Path, curve: list[dict], stats: dict, title: str,
                 color: str | None = None) -> list[str]:
    """Filled per-base histogram, 1 bp Gaussian, black tick at the median."""
    plt, ink, _muted, grid = _style()
    pairs = [(int(row["length_bp"]), int(row["n"])) for row in curve]
    fig, ax = plt.subplots(figsize=(7.2, 3.4))
    if pairs:
        xs = [length for length, _count in pairs]
        raw = [count for _length, count in pairs]
        ys = _gaussian_smooth([float(count) for count in raw])
        ax.fill_between(xs, ys, color=color or _BAR, alpha=0.9, linewidth=0)
        right = 80 if max(xs) <= 80 else max(xs)
        ax.set_xlim(0, right)
        median = stats.get("median")
        if median is not None and str(median) not in {"", "NA"}:
            ax.axvline(float(median), color="black", linewidth=1.1)
    ax.set_xlabel("Footprint length (bp)")
    ax.set_ylabel("Footprints")
    ax.set_title(f"{title}  ·  n = {stats['n']}")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _bindetect_table(run_dir: Path) -> tuple[Path | None, list[dict]]:
    """Read a BINDetect overview table. A directory without this file is not a result."""
    path = motif_annotation.find_bindetect_table(run_dir)
    if path is None:
        return None, []
    parsed = motif_annotation.parse_bindetect_results(path)
    if parsed["status"] != "ok":
        return path, []
    return path, parsed["motifs"]


def _logo_png(run_dir: Path, output_prefix: str, tf_name: str, motif_id: str) -> Path | None:
    """Logo directories use the BINDetect output prefix, not the TF display name."""
    roots = (run_dir / "TFBS",)
    keys = [item for item in (output_prefix, f"{tf_name}_{motif_id}", motif_id) if item]
    for root in roots:
        if not root.is_dir():
            continue
        for key in keys:
            folder = root / key
            if not folder.is_dir():
                continue
            pngs = sorted(path for path in folder.glob("*.png") if path.is_file())
            if pngs:
                return pngs[0]
    return None


def _append_bindetect_figures(doc: _Doc, run_dir: Path, intervals: list[Interval],
                              fig_dir: Path, tab_dir: Path, outdir: Path,
                              tables: list[str], figures: list[str], panels: dict,
                              skipped: list[dict], top_n: int) -> None:
    """Motif figures that do not read footprint_tf_annotations.tsv."""
    path, rows = _bindetect_table(run_dir)
    if path is None:
        skipped.append({"panel": "motif_bound_rank", "reason": "no_bindetect"})
        return
    if not rows:
        _note_unavailable(
            doc, skipped, "motif_bound_rank",
            f"{path.name} is present but has no usable bound counts. "
            "The motif ranking was not drawn from that file, and footprint_tf_annotations.tsv was not used as a substitute.",
            ["overview/bindetect_results.txt"],
        )
        return
    ranked = sorted(rows, key=lambda row: (-row["n_bound"], row["tf_name"], row["motif_id"], row["output_prefix"]))
    table_path = tab_dir / "motif_bound_rank.tsv"
    _write_tsv(
        table_path,
        ["rank", "output_prefix", "tf_name", "motif_id", "n_bound",
         "mean_footprint_score", "bound_column", "mean_score_column"],
        [{"rank": index, **row} for index, row in enumerate(ranked, start=1)],
    )
    tables.append(str(table_path))
    shown = ranked[: max(1, top_n)]
    plot_rows = [
        (index, _motif_bar_label(row), row["n_bound"])
        for index, row in enumerate(shown, start=1)
    ]
    fig = _plot_rank(fig_dir / "motif_bound_rank.png", plot_rows, 2,
                     "Motifs with the most bound footprints", "bound footprints")
    figures += fig
    panels["motif_bound_rank"] = {
        "n_motifs": len(ranked),
        "shown": [row["output_prefix"] for row in shown],
        "source": str(path),
    }
    if fig:
        _record_figure(
            doc, "motif_bound_rank", status="generated",
            sources=[str(path.name), _rel(table_path, outdir)],
            rel=_rel(Path(fig[0]), outdir),
        )
    if len(ranked) > len(shown):
        dist = _plot_bound_distribution(fig_dir / "motif_bound_distribution.png", ranked)
        figures += dist
        panels["motif_bound_distribution"] = {"n_motifs": len(ranked)}
        if dist:
            _record_figure(
                doc, "motif_bound_distribution", status="generated",
                sources=[path.name],
                rel=_rel(Path(dist[0]), outdir),
            )
    else:
        _note_unavailable(
            doc, skipped, "motif_bound_distribution",
            "The bound-count histogram was not drawn because it would repeat the rank chart.",
            [path.name],
        )
    top = ranked[0]
    logo = _logo_png(run_dir, top["output_prefix"], top["tf_name"], top["motif_id"])
    if logo is None:
        _note_unavailable(
            doc, skipped, "motif_sequence_logo",
            f"No sequence-logo PNG for {top['output_prefix'] or top['motif_id']} was found under TFBS/. "
            "Bound counts do not depend on that file.",
            ["TFBS/<motif>/*.png"],
        )
    else:
        panels["motif_sequence_logo"] = {"motif": top["output_prefix"], "path": str(logo)}
        _record_figure(
            doc, "motif_sequence_logo", status="generated",
            sources=[_rel(logo, run_dir)],
            rel=_rel(logo, outdir),
        )
    _append_motif_score_distribution(
        doc, intervals, top, fig_dir, outdir, figures, panels, skipped,
    )


def _plot_bound_distribution(path: Path, rows: list[dict]) -> list[str]:
    plt, ink, _muted, grid = _style()
    values = [int(row["n_bound"]) for row in rows]
    fig, ax = plt.subplots(figsize=(7.2, 3.4))
    ax.hist(values, bins=min(40, max(5, len(values) // 5)), color=_BAR)
    ax.set_xlabel("Bound footprints per motif")
    ax.set_ylabel("Motifs")
    ax.set_title(f"Bound-count distribution  ·  {len(values)} motifs")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _motif_bar_label(row: dict) -> str:
    tf_name = row.get("tf_name") or ""
    motif_id = row.get("motif_id") or ""
    if tf_name and motif_id:
        return f"{tf_name} ({motif_id})"
    return row.get("output_prefix") or motif_id or tf_name


def _append_motif_score_distribution(doc: _Doc, intervals: list[Interval], motif: dict,
                                     fig_dir: Path, outdir: Path, figures: list[str],
                                     panels: dict, skipped: list[dict]) -> None:
    label = motif.get("output_prefix") or motif.get("motif_id") or ""
    scores = [
        float(iv.score) for iv in intervals
        if iv.score is not None and iv.name == label and label
    ]
    if not scores:
        _note_unavailable(
            doc, skipped, "motif_score_distribution",
            "footprints.bed has no rows whose name column equals this motif's output prefix, "
            "so a per-motif score distribution was not drawn. "
            "The global score histogram is a separate figure.",
            ["footprints.bed name", "footprints.bed score"],
        )
        return
    fig = _plot_motif_score_hist(fig_dir / "motif_score_distribution.png", scores, _motif_bar_label(motif))
    figures += fig
    panels["motif_score_distribution"] = {
        "motif": label,
        "n": len(scores),
        "score_source": "footprints.bed:column5",
    }
    if fig:
        _record_figure(
            doc, "motif_score_distribution", status="generated",
            sources=["footprints.bed name", "footprints.bed score"],
            rel=_rel(Path(fig[0]), outdir),
        )


def _plot_motif_score_hist(path: Path, scores: list[float], label: str) -> list[str]:
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.2, 3.4))
    ax.hist(scores, bins=min(30, max(5, len(scores))), color=_BAR)
    ax.set_xlabel("Footprint score")
    ax.set_ylabel("Intervals")
    ax.set_title(f"{label} footprint scores  ·  n = {len(scores)}")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _append_representative_tn5(doc: _Doc, intervals: list[Interval],
                               drawn: tuple, fig_dir: Path, tab_dir: Path, outdir: Path,
                               figures: list[str], panels: dict, skipped: list[dict],
                               ylabel: str) -> None:
    """One highest-scoring locus, 50 bp on each side, with other intervals marked."""
    iv, depth, motifs = drawn
    lo, hi = iv.start - 50, iv.end + 50
    clipped = [(pos, value) for pos, value in depth if lo <= pos < hi]
    if not clipped:
        _note_unavailable(
            doc, skipped, "representative_tn5",
            "The highest-scoring interval has no depth inside a 50 bp flank, so that panel was not drawn.",
            ["footprints.bed", "top footprint depth"],
        )
        return
    others: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for other in intervals:
        if other.chrom != iv.chrom or (other.start == iv.start and other.end == iv.end):
            continue
        if other.end <= lo or other.start >= hi:
            continue
        key = (other.start, other.end)
        if key in seen:
            continue
        seen.add(key)
        others.append(key)
    fig = _plot_representative_tn5(
        fig_dir / "representative_tn5.png", iv, clipped, others, motifs, ylabel,
    )
    figures += fig
    panels["representative_tn5"] = {
        "locus": f"{iv.chrom}:{iv.start}-{iv.end}",
        "flank_bp": 50,
        "n_other_intervals": len(others),
    }
    if fig:
        _record_figure(
            doc, "representative_tn5", status="generated",
            sources=["footprints.bed", "top footprint depth"],
            rel=_rel(Path(fig[0]), outdir),
        )


def _plot_representative_tn5(path: Path, iv: Interval, depth: list[tuple[int, int]],
                             others: list[tuple[int, int]], motifs: list[str],
                             ylabel: str) -> list[str]:
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.4, 3.6))
    xs = [pos for pos, _value in depth]
    ys = [value for _pos, value in depth]
    ax.axvspan(iv.start, iv.end, color="#1D3557", alpha=0.18, zorder=0)
    ax.step(xs, ys, where="post", color=_BAR, linewidth=1.1)
    ymax = max(ys) if ys else 1
    for index, (start, end) in enumerate(others):
        lane = index % 6
        y = -0.08 * (lane + 1) * max(ymax, 1)
        ax.plot([start, end], [y, y], color=_ACCENT, linewidth=2, solid_capstyle="butt")
    lo, hi = iv.start - 50, iv.end + 50
    ax.set_xlim(lo, hi)
    ax.set_xlabel("Genomic position")
    ax.set_ylabel(ylabel)
    caption = _motif_caption(motifs)
    title = f"{iv.chrom}:{iv.start}-{iv.end}"
    if caption:
        title = f"{title}  ·  {caption}"
    ax.set_title(title, color=ink, fontsize=11)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _plot_rank(path: Path, rows: list[tuple], value_index: int, title: str, xlabel: str) -> list[str]:
    if not rows:
        return []
    plt, ink, _muted, grid = _style()
    fig_h = max(3.2, 0.38 * max(1, len(rows)) + 1.2)
    fig, ax = plt.subplots(figsize=(7.2, fig_h))
    ordered = list(reversed(rows))
    labels = [r[1] for r in ordered]
    values = [float(r[value_index]) if r[value_index] != "" else 0.0 for r in ordered]
    ax.barh(labels, values, color=_BAR)
    ax.set_xlabel(xlabel)
    ax.set_title(title)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _label_width_pt(fig, text: str, fontsize: float) -> float:
    artist = fig.text(0, 0, text, fontsize=fontsize, alpha=0)
    fig.canvas.draw()
    box = artist.get_window_extent(renderer=fig.canvas.get_renderer())
    artist.remove()
    return box.width * 72.0 / fig.dpi


def _expand_xlim_to_text(ax) -> None:
    fig = ax.figure
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    right = ax.get_xlim()[1]
    for text in ax.texts:
        box = text.get_window_extent(renderer=renderer)
        x1, _y = ax.transData.inverted().transform((box.x1, box.y0))
        right = max(right, x1)
    ax.set_xlim(0, right * 1.03)


def _plot_celltype_counts(path: Path, top: list[dict], bottom: list[dict],
                          cell_counts: dict[str, int] | None = None) -> list[str]:
    """Horizontal bars for the most and, when the list is long enough, the fewest cell types.

    When ``cell_counts`` has a value for a bar, that nucleus count is written
    after the footprint count.
    """
    if not top and not bottom:
        return []
    plt, ink, muted, grid = _style()
    groups: list[tuple[str, list[dict], str]] = []
    if top:
        title = "Footprints by cell type" if not bottom else f"Top {len(top)} by count"
        groups.append((title, top, _BAR))
    if bottom:
        groups.append((f"Bottom {len(bottom)} by count", bottom, _ACCENT))
    annotate = bool(cell_counts) and any(
        str(row["cell_type"]) in cell_counts for _title, rows, _color in groups for row in rows
    )
    height = max(3.4, 0.38 * max(len(rows) for _title, rows, _color in groups) + 1.4)
    width = 7.6 if annotate else 6.2
    fig, axes = plt.subplots(1, len(groups), figsize=(width * len(groups), height), squeeze=False)
    for ax, (title, rows, color) in zip(axes[0], groups):
        ordered = list(reversed(rows))
        values = [int(row["n"]) for row in ordered]
        ax.barh([row["cell_type"] for row in ordered], values, color=color)
        hi = max(values) if values else 1
        ax.set_xlim(0, hi * (1.08 if annotate else 1.42))
        for y, (row, n) in enumerate(zip(ordered, values)):
            n_cells = None if not cell_counts else cell_counts.get(str(row["cell_type"]))
            if n_cells is None:
                ax.text(n, y, f" {n:,}", va="center", ha="left", fontsize=8, color=ink)
                continue
            count = f"{n:,}"
            ax.annotate(
                count, xy=(n, y), xytext=(4, 0), textcoords="offset points",
                va="center", ha="left", fontsize=8, color=ink,
            )
            gap = 4 + _label_width_pt(fig, count, 8) + 5
            ax.annotate(
                f"· {n_cells:,} cells",
                xy=(n, y), xytext=(gap, 0), textcoords="offset points",
                va="center", ha="left", fontsize=8, color=muted,
            )
        ax.set_xlabel("Footprints")
        ax.set_title(title)
        _finish_axes(ax, ink, grid)
    fig.tight_layout()
    if annotate:
        for ax in axes[0]:
            _expand_xlim_to_text(ax)
        fig.tight_layout()
    return _save(fig, path)


def _plot_celltype_n_cells(path: Path, top: list[dict], bottom: list[dict]) -> list[str]:
    """Horizontal bars for the cell types that use the most and the fewest nuclei."""
    if not top and not bottom:
        return []
    plt, ink, _muted, grid = _style()
    groups: list[tuple[str, list[dict], str]] = []
    if top:
        title = "Cells by cell type" if not bottom else f"Top {len(top)} by cells"
        groups.append((title, top, _BAR))
    if bottom:
        groups.append((f"Bottom {len(bottom)} by cells", bottom, _ACCENT))
    height = max(3.4, 0.38 * max(len(rows) for _title, rows, _color in groups) + 1.4)
    fig, axes = plt.subplots(1, len(groups), figsize=(6.2 * len(groups), height), squeeze=False)
    for ax, (title, rows, color) in zip(axes[0], groups):
        ordered = list(reversed(rows))
        values = [int(row["n_cells"]) for row in ordered]
        ax.barh([row["cell_type"] for row in ordered], values, color=color)
        hi = max(values) if values else 1
        ax.set_xlim(0, hi * 1.42)
        for y, n in enumerate(values):
            ax.text(n, y, f" {n:,}", va="center", ha="left", fontsize=8, color=ink)
        ax.set_xlabel("Cells")
        ax.set_title(title)
        _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _cells_vs_footprints_labels(rows: list[dict], rank_n: int) -> list[str]:
    """Names at each end of the cell-count and footprint-count rankings.

    The scatter draws every cell type. Only these names are written on the
    points, and at most five from each end, so the cloud stays readable.
    """
    show = min(5, max(1, rank_n))
    by_cells = sorted(rows, key=_cell_count_rank_key)
    by_fp = sorted(rows, key=_count_rank_key)
    names: list[str] = []
    for row in [*by_cells[:show], *by_cells[-show:], *by_fp[:show], *by_fp[-show:]]:
        name = str(row["cell_type"])
        if name not in names:
            names.append(name)
    return names


def _plot_cells_vs_footprints(path: Path, rows: list[dict], labels: list[str],
                              class_of: dict[str, str] | None = None,
                              colors: dict[str, str] | None = None,
                              order: list[str] | None = None, *,
                              title: str = "Cells versus footprints",
                              legend_title: str = "Cell class") -> list[str]:
    """One point per cell type: nuclei used versus footprints called."""
    if len(rows) < 2:
        return []
    plt, ink, _muted, grid = _style()
    wide = class_of is not None
    n_groups = 0
    if class_of:
        n_groups = len({class_of.get(str(row["cell_type"]), "Unassigned") for row in rows})
    many = n_groups > 16
    if many:
        fig_w, fig_h = 11.4, 7.8
    elif wide:
        fig_w, fig_h = 9.4, 5.6
    else:
        fig_w, fig_h = 7.2, 5.4
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    xs = [int(row["n_cells"]) for row in rows]
    ys = [int(row["n"]) for row in rows]
    if class_of:
        ordered = _ordered_class_names([
            class_of.get(str(row["cell_type"]), "Unassigned") for row in rows
        ], order)
        palette = _class_colors(ordered, colors)
        markers = _class_markers(ordered, palette)
        counts = Counter(class_of.get(str(row["cell_type"]), "Unassigned") for row in rows)
        for group in ordered:
            subset = [row for row in rows if class_of.get(str(row["cell_type"]), "Unassigned") == group]
            if not subset:
                continue
            ax.scatter(
                [int(row["n_cells"]) for row in subset],
                [int(row["n"]) for row in subset],
                s=36 if not many else 30, color=palette[group], marker=markers[group],
                alpha=0.92, linewidths=0.4, edgecolors="white", zorder=3,
                label=f"{group} ({counts[group]})",
            )
        _class_legend(ax, len(ordered), legend_title)
    else:
        ax.scatter(xs, ys, s=28, color=_BAR, alpha=0.85, linewidths=0, zorder=3)
    log_x = max(xs) > 20 * max(min(xs), 1)
    log_y = max(ys) > 20 * max(min(ys), 1)
    if log_x:
        ax.set_xscale("log")
    if log_y:
        ax.set_yscale("log")
    lookup = {str(row["cell_type"]): row for row in rows}
    named = [lookup[name] for name in labels if name in lookup]
    # Rightmost points label to the left so they stay inside the axes.
    x_cut = sorted(xs)[max(0, int(len(xs) * 0.85) - 1)] if xs else 0
    placed: list = []
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    for i, row in enumerate(named):
        x, y = int(row["n_cells"]), int(row["n"])
        to_left = x >= x_cut
        dx = -6 if to_left else 5
        dy = 8 if i % 2 == 0 else -12
        ann = ax.annotate(
            str(row["cell_type"]), (x, y),
            textcoords="offset points", xytext=(dx, dy),
            ha="right" if to_left else "left", va="center",
            fontsize=7, color=ink if class_of else _ACCENT,
        )
        for _step in range(8):
            fig.canvas.draw()
            box = ann.get_window_extent(renderer=renderer)
            if not any(box.overlaps(prev) for prev in placed):
                break
            dy = dy + 11 if dy >= 0 else dy - 11
            ann.xyann = (dx, dy)
        fig.canvas.draw()
        placed.append(ann.get_window_extent(renderer=renderer))
    ax.set_xlabel("Cells")
    ax.set_ylabel("Footprints")
    ax.set_title(title)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _violin_ylim(samples: list[list[int]]) -> tuple[float, float]:
    """Shared axis through each distribution's 95th percentile, so the body stays readable."""
    tips = []
    for sample in samples:
        if not sample:
            continue
        tips.append(_quantile(sorted(sample), 0.95))
    hi = max(tips) if tips else 60.0
    return 0.0, max(40.0, float(hi) * 1.35)


def _cumulative_share_rows(rows: list[dict]) -> list[dict]:
    """Cell types ordered by footprint count, with the running share of the total."""
    ordered = sorted(rows, key=lambda row: (-int(row["n"]), str(row["cell_type"])))
    total = sum(int(row["n"]) for row in ordered)
    out = []
    running = 0
    for rank, row in enumerate(ordered, start=1):
        n = int(row["n"])
        running += n
        share = 100.0 * running / total if total else 0.0
        out.append({
            "rank": rank,
            "cell_type": row["cell_type"],
            "n": n,
            "cumulative_n": running,
            "share_pct": f"{share:.4f}",
        })
    return out


def _half_share_rank(rows: list[dict]) -> int:
    """Smallest rank whose cumulative share reaches half of all footprints."""
    for row in rows:
        if float(row["share_pct"]) >= 50.0:
            return int(row["rank"])
    return int(rows[-1]["rank"]) if rows else 0


def _cumulative_share_sentence(rows: list[dict], half: int) -> str:
    text = f"Adding cell types from most footprints to fewest, the first {half} cell types hold half of all footprints."
    if len(rows) >= 10:
        text += f" The top 10 account for {float(rows[9]['share_pct']):.1f}%."
    return text


def _plot_cumulative_share(path: Path, rows: list[dict]) -> list[str]:
    """Cumulative share of footprints as cell types are added from largest to smallest."""
    if len(rows) < 2 or int(rows[-1]["cumulative_n"]) <= 0:
        return []
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    ax.plot([int(row["rank"]) for row in rows],
            [float(row["share_pct"]) for row in rows],
            color=_BAR, linewidth=1.6)
    ax.axhline(50, color=_ACCENT, linewidth=0.8, linestyle="--", label="50%")
    ax.set_xlabel("Top cell types included")
    ax.set_ylabel("Share of all footprints (%)")
    ax.set_title("A minority of cell types hold most footprints")
    ax.set_ylim(0, 105)
    ax.legend(frameon=False)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _plot_celltype_length_violin(path: Path, series: list[tuple[str, list[int], str, float | None]],
                                 rank_n: int) -> list[str]:
    """One violin per cell type.

    ``series`` is ``(label, sampled lengths, 'top'|'bottom', full-data median)``.
    The horizontal line is that full-data median, the same number as the summary table.
    """
    if not series:
        return []
    plt, ink, _muted, grid = _style()
    fig_w = max(7.6, 0.48 * len(series) + 1.8)
    fig, ax = plt.subplots(figsize=(fig_w, 5.4))
    ready: list[list[int]] = []
    ready_pos: list[int] = []
    for i, (_label, sample, group, _median) in enumerate(series, start=1):
        if len(sample) >= 2 and min(sample) != max(sample):
            ready.append(sample)
            ready_pos.append(i)
        elif sample:
            ax.scatter([i], [sample[0]], s=28, color=_BAR if group == "top" else _ACCENT, zorder=3)
    if ready:
        parts = ax.violinplot(
            ready, positions=ready_pos, widths=0.72, showmedians=False, showextrema=False,
        )
        for body, pos in zip(parts["bodies"], ready_pos):
            group = series[pos - 1][2]
            body.set_facecolor(_BAR if group == "top" else _ACCENT)
            body.set_edgecolor(ink)
            body.set_alpha(0.8)
            body.set_linewidth(0.6)
    for i, (_label, _sample, _group, median) in enumerate(series, start=1):
        if median is None:
            continue
        ax.plot([i - 0.22, i + 0.22], [median, median], color=ink, linewidth=1.4,
                solid_capstyle="butt", zorder=4)
    ax.set_ylim(*_violin_ylim([sample for _label, sample, _group, _median in series]))
    ax.set_xticks(range(1, len(series) + 1))
    ax.set_xticklabels([label for label, _sample, _group, _median in series], rotation=55, ha="right", fontsize=8)
    for tick, (_label, _sample, group, _median) in zip(ax.get_xticklabels(), series):
        tick.set_color(_BAR if group == "top" else _ACCENT)
    has_top = any(group == "top" for _label, _sample, group, _median in series)
    has_bottom = any(group == "bottom" for _label, _sample, group, _median in series)
    if has_top and has_bottom:
        split = sum(1 for _label, _sample, group, _median in series if group == "top") + 0.5
        ax.axvline(split, color=grid, linewidth=0.8)
        ax.set_title(f"Longest {rank_n} by median  |  shortest {rank_n} by median")
    else:
        ax.set_title("Length distribution by cell type")
    ax.set_ylabel("Footprint length (bp)")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _one_sided_normal_p(z: float) -> float:
    """Upper-tail probability of a standard normal, P(Z > z)."""
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def _bh_q(pvals: list[float]) -> list[float]:
    """Benjamini–Hochberg q values, in the input order."""
    n = len(pvals)
    order = sorted(range(n), key=lambda i: (pvals[i], i))
    q = [1.0] * n
    running = 1.0
    for rank in range(n, 0, -1):
        idx = order[rank - 1]
        running = min(running, pvals[idx] * n / rank)
        q[idx] = min(max(running, 0.0), 1.0)
    return q


def _enrichment_matrix(rows: list[dict], score_col: str) -> list[dict]:
    """Cell × trait Z with a BH star for a positive association.

    The star rule matches the region–trait heatmaps: Z > 0 and q < 0.05,
    with q computed across every test drawn in the figure.
    """
    if score_col not in {"z", "coefficient_z"}:
        return []
    parsed: list[tuple[str, str, float]] = []
    for row in rows:
        cell = str(row.get("cell_type") or "").strip()
        if not cell:
            continue
        try:
            z = float(row["score"])
        except (TypeError, ValueError):
            continue
        parsed.append((cell, str(row.get("trait") or score_col), z))
    if len({cell for cell, _trait, _z in parsed}) < 2:
        return []
    qs = _bh_q([_one_sided_normal_p(z) for _cell, _trait, z in parsed])
    out = []
    for (cell, trait, z), q in zip(parsed, qs):
        out.append({
            "cell_type": cell,
            "trait": trait,
            "z": _fmt_num(z),
            "p": f"{_one_sided_normal_p(z):.6g}",
            "q": f"{q:.6g}",
            "star": "1" if z > 0 and q < 0.05 else "0",
        })
    return out


def _plot_enrichment_heatmap(path: Path, rows: list[dict], score_col: str) -> list[str]:
    """Diverging Z heatmap. Stars mark positive tests with BH q < 0.05."""
    plt, ink, _muted, _grid = _style()
    cells = sorted({r["cell_type"] for r in rows})
    traits = sorted({r["trait"] for r in rows})
    zmat = [[math.nan for _ in traits] for _ in cells]
    cell_at = {name: i for i, name in enumerate(cells)}
    trait_at = {name: i for i, name in enumerate(traits)}
    marks: list[tuple[int, int]] = []
    for row in rows:
        i, j = cell_at[row["cell_type"]], trait_at[row["trait"]]
        zmat[i][j] = float(row["z"])
        if row["star"] == "1":
            marks.append((j, i))
    fig, ax = plt.subplots(figsize=(max(8.0, 0.8 * len(traits) + 2.0),
                                    max(4.5, 0.25 * len(cells) + 1.4)))
    image = ax.imshow(zmat, aspect="auto", cmap="RdBu_r", vmin=-5, vmax=5)
    ax.set_xticks(range(len(traits)), traits, rotation=60, ha="right")
    ax.set_yticks(range(len(cells)), cells, fontsize=8)
    for j, i in marks:
        ax.text(j, i, "*", ha="center", va="center", color="black", fontsize=12)
    kind = "Coefficient Z" if score_col == "coefficient_z" else "Z"
    ax.set_title("Cell type × trait | enrichment Z")
    fig.colorbar(image, ax=ax, label=f"{kind}; * positive and BH q < 0.05")
    ax.tick_params(colors=ink)
    fig.tight_layout()
    return _save(fig, path)


def _plot_phenotype(path: Path, rows: list[dict], score_col: str) -> list[str]:
    plt, ink, _muted, grid = _style()
    fig_h = max(3.0, 0.46 * max(1, len(rows)) + 1.2)
    fig, ax = plt.subplots(figsize=(7.2, fig_h))
    ordered = list(reversed(rows))
    ax.barh([r["cell_type"] for r in ordered], [float(r["score"]) for r in ordered], color=_ACCENT)
    ax.set_xlabel(score_col)
    ax.set_title("Cell types most associated with the phenotype")
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _celltype_from_bam(bam: Path | None) -> str:
    if bam is None:
        return ""
    parts = Path(bam).parts
    if "by_celltype" not in parts:
        return ""
    index = parts.index("by_celltype")
    if index + 1 >= len(parts):
        return ""
    return parts[index + 1]


def _cell_slug_names(label: str, bed: Path) -> list[str]:
    """Slug names that pair HINT/<slug>, footprint_motif/<slug>, by_celltype/<slug>."""
    names: list[str] = []
    skip = {"HINT", "footprints", "tmp", "footprint_motif", "by_celltype", "normalized"}
    for name in (label, bed.parent.name, bed.stem):
        if name and name not in names and name not in skip:
            names.append(name)
    return names


def _bam_for_celltype(label: str, bed: Path, run_dir: Path) -> Path | None:
    """BAM whose Tn5 cuts belong to this cell type, not the run-level default.

    Region pipeline layout: by_celltype/<slug>/pseudo_bulk.paired.bam paired with
    HINT/<slug>/footprints.bed.
    """
    names = _cell_slug_names(label, bed)
    candidates = [bed.parent / "pseudo_bulk.paired.bam"]
    for name in names:
        candidates.append(run_dir / "by_celltype" / name / "pseudo_bulk.paired.bam")
        # HINT/<slug>/footprints.bed -> <run>/by_celltype/<slug>/
        candidates.append(bed.parent.parent / "by_celltype" / name / "pseudo_bulk.paired.bam")
        if bed.parent.parent.name == "HINT":
            candidates.append(bed.parent.parent.parent / "by_celltype" / name / "pseudo_bulk.paired.bam")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _tn5_windows(bam: Path, windows: list[tuple[str, int, int]],
                 ) -> tuple[list[list[tuple[int, int]]], str | None]:
    """5' ends inside each window. Tn5 insertions, DNase cuts, or pseudo-cutsite events.

    One fetch per chromosome, so overlapping windows are not double-counted.
    """
    if not windows:
        return [], None
    grouped: dict[str, list[int]] = defaultdict(list)
    for index, (chrom, _start, _end) in enumerate(windows):
        grouped[chrom].append(index)
    buckets: list[dict[int, int]] = [{} for _ in windows]
    try:
        import pysam
    except ImportError:
        pysam = None
    try:
        if pysam is not None:
            handle = pysam.AlignmentFile(str(bam), "rb")
            try:
                for chrom, indexes in grouped.items():
                    start0 = min(windows[i][1] for i in indexes)
                    end0 = max(windows[i][2] for i in indexes)
                    for rec in handle.fetch(chrom, max(0, start0), end0):
                        if rec.is_unmapped or rec.is_secondary or rec.is_supplementary or rec.is_qcfail:
                            continue
                        if rec.reference_start is None or rec.reference_end is None:
                            continue
                        cut = (rec.reference_end - 1) if rec.is_reverse else rec.reference_start
                        for index in indexes:
                            w_start, w_end = windows[index][1], windows[index][2]
                            if w_start <= cut < w_end:
                                buckets[index][cut] = buckets[index].get(cut, 0) + 1
            finally:
                handle.close()
        else:
            regions = []
            for chrom, indexes in grouped.items():
                start0 = min(windows[i][1] for i in indexes)
                end0 = max(windows[i][2] for i in indexes)
                regions.append(f"{chrom}:{start0 + 1}-{end0}")
            proc = subprocess.run(
                ["samtools", "view", "-F", "2820", str(bam), *regions],
                capture_output=True, text=True, timeout=180, check=False,
            )
            if proc.returncode != 0:
                return [], (proc.stderr or proc.stdout or "samtools view failed")
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 6 or parts[2] not in grouped:
                    continue
                try:
                    flag = int(parts[1])
                    pos0 = int(parts[3]) - 1
                except ValueError:
                    continue
                cut = pos0 + _ref_span(parts[5]) - 1 if flag & 16 else pos0
                for index in grouped[parts[2]]:
                    w_start, w_end = windows[index][1], windows[index][2]
                    if w_start <= cut < w_end:
                        buckets[index][cut] = buckets[index].get(cut, 0) + 1
    except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
        return [], str(exc)
    series = [
        [(pos, buckets[index].get(pos, 0)) for pos in range(start0, end0)]
        for index, (_chrom, start0, end0) in enumerate(windows)
    ]
    return series, None


def _write_celltype_top_profiles(cell_samples: list[tuple[str, Path, list[Interval]]],
                                 run_dir: Path, fig_dir: Path, tab_dir: Path,
                                 rank_of, direction: str, ylabel: str, *,
                                 signal_kind: str = "atac-cuts",
                                 five_prime: bool = True,
                                 motif_dir: Path | None = None) -> dict:
    """One top-footprint profile per cell type, using that cell type's own BAM."""
    locus_rows: list[dict] = []
    profile_rows: list[dict] = []
    figures: list[str] = []
    missing_bam: list[str] = []
    failed: list[str] = []
    for label, bed, intervals in cell_samples:
        tops = _top_footprints(intervals, rank_of, _TOP_PROFILE_N)
        if not tops:
            continue
        bam = _bam_for_celltype(label, bed, run_dir)
        ann = _annotation_for_cell(label, bed, run_dir, motif_dir=motif_dir)
        motif_of = _motifs_for(ann, {(iv.chrom, iv.start, iv.end) for iv in tops})
        windows = [_profile_window(iv, _TOP_PROFILE_FLANK) for iv in tops]
        series: list[list[tuple[int, int]]] = []
        err: str | None = None
        if bam is None:
            missing_bam.append(label)
            err = "no_bam"
        else:
            windows_arg = [(iv.chrom, window[0], window[1]) for iv, (window, _clipped) in zip(tops, windows)]
            if signal_kind == "deaminase-edits" and not five_prime:
                series, err = _edit_windows(bam, windows_arg)
            else:
                series, err = _tn5_windows(bam, windows_arg)
            if err:
                failed.append(f"{label}: {err}")
        drawn: list[tuple[Interval, list[tuple[int, int]], list[str]]] = []
        for rank, (iv, (window, clipped)) in enumerate(zip(tops, windows), start=1):
            motifs = motif_of.get((iv.chrom, iv.start, iv.end), [])
            depth = series[rank - 1] if series and err is None else []
            locus_rows.append({
                "cell_type": label,
                "rank": rank,
                "chrom": iv.chrom,
                "start": iv.start,
                "end": iv.end,
                "width": iv.width,
                "raw_score": _fmt_num(iv.score),
                "strength": _fmt_num(rank_of(iv.score)),
                "direction": direction,
                "motifs": ",".join(motifs),
                "bam": str(bam) if bam else "",
                "window_start": window[0],
                "window_end": window[1],
                "window_capped": "yes" if clipped else "no",
                "flank_bp": _TOP_PROFILE_FLANK,
            })
            if not depth:
                continue
            shown = Interval(iv.chrom, iv.start, iv.end, iv.score, label)
            drawn.append((shown, depth, motifs))
            for pos, value in depth:
                profile_rows.append({
                    "cell_type": label,
                    "rank": rank,
                    "chrom": iv.chrom,
                    "pos0": pos,
                    "pos1": pos + 1,
                    "depth": value,
                    "in_footprint": 1 if iv.start <= pos < iv.end else 0,
                })
        if drawn:
            figures += _plot_profiles(
                fig_dir / "top_footprint_profile" / f"{label}.png", drawn, ylabel=ylabel,
            )
    tables: list[str] = []
    if locus_rows:
        locus_path = tab_dir / "top_footprint_by_celltype.tsv"
        _write_tsv(locus_path, list(locus_rows[0].keys()), locus_rows)
        tables.append(str(locus_path))
    if profile_rows:
        profile_path = tab_dir / "top_footprint_profile_by_celltype.tsv"
        _write_tsv(profile_path, list(profile_rows[0].keys()), profile_rows)
        tables.append(str(profile_path))
    n_drawn = len({Path(path).stem for path in figures if path.endswith(".png")})
    sentence = (
        "The figure above covers the BAM of one cell type. "
        f"The top {_TOP_PROFILE_N} footprints were also drawn for each cell type, "
        f"each using its own BAM, still with {_TOP_PROFILE_FLANK} bp on each side of the footprint. "
        f"Drew {n_drawn}/{len(cell_samples)} cell types."
    )
    if missing_bam:
        shown = ", ".join(missing_bam[:8])
        extra = f" and {len(missing_bam)} cell types in total" if len(missing_bam) > 8 else ""
        sentence += f" No BAM was found for {shown}{extra}."
    if failed:
        sentence += f" Signal could not be read for {len(failed)} cell types."
    where = ""
    if n_drawn:
        where = ("One figure per cell type: `figures/top_footprint_profile/<cell_type>.png`. "
                 "Locus table: `tables/top_footprint_by_celltype.tsv`.")
    return {
        "tables": tables,
        "figures": figures,
        "n_drawn": n_drawn,
        "n_missing_bam": len(missing_bam),
        "sentence": sentence,
        "where": where,
    }


def _motif_caption(motifs: list[str]) -> str:
    if not motifs:
        return ""
    if len(motifs) <= 6:
        return ", ".join(motifs)
    shown = motifs[:4]
    return ", ".join(shown) + f" +{len(motifs) - 4}"


def _plot_profiles(path: Path, rows: list[tuple[Interval, list[tuple[int, int]], list[str]]],
                   ylabel: str = "Depth") -> list[str]:
    """One panel per footprint. The x-axis is that footprint plus 100 bp on each side.

    Motif names go in the title. A label centered on the called interval is only
    a few bases wide and was drawing the fallback word "footprint" whenever the
    name list was empty.
    """
    plt, ink, _muted, grid = _style()
    n = max(1, len(rows))
    fig, axes = plt.subplots(n, 1, figsize=(8.2, 3.15 * n), squeeze=False)
    for ax, (iv, depth, motifs) in zip(axes[:, 0], rows):
        xs = [pos for pos, _d in depth]
        ys = [d for _pos, d in depth]
        ax.axvspan(iv.start, iv.end, color=_ACCENT, alpha=0.28, label="called footprint", zorder=0)
        ax.plot(xs, ys, color=_BAR, linewidth=1.15, label=ylabel, zorder=2)
        ax.axvline(iv.start, color=_ACCENT, linewidth=0.8)
        ax.axvline(iv.end, color=_ACCENT, linewidth=0.8)
        if xs:
            ax.set_xlim(xs[0], xs[-1] + 1)
        ymax = max(ys) if ys else 1
        ax.set_ylim(0, max(ymax * 1.28, 1))
        sample = f"  {iv.sample}" if iv.sample else ""
        locus = f"{iv.chrom}:{iv.start}-{iv.end}{sample}  ·  score {_fmt_num(iv.score)}"
        caption = _motif_caption(motifs)
        ax.set_title(locus, color=ink, fontsize=11, pad=16 if caption else 6)
        if caption:
            ax.annotate(
                caption, xy=(0.5, 1.01), xycoords="axes fraction",
                ha="center", va="bottom", color=_ACCENT, fontsize=9,
                annotation_clip=False,
            )
        ax.set_xlabel("Genomic position")
        ax.set_ylabel(ylabel)
        ax.legend(frameon=False, loc="upper right")
        _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


_EVENT_SIGNALS = frozenset({"atac-cuts", "dnase-cuts", "deaminase-edits"})
_SIGNAL_ALIASES = {
    "atac-cuts": "atac-cuts",
    "tn5": "atac-cuts",
    "atac": "atac-cuts",
    "dnase-cuts": "dnase-cuts",
    "dnase": "dnase-cuts",
    "deaminase-edits": "deaminase-edits",
    "deaminase": "deaminase-edits",
    "conversions": "deaminase-edits",
    "depth": "depth",
}


def _normalize_signal_assay(assay: str | None) -> str:
    """Return ATAC, SCATAC, DNASE, DEAMINASE, PSEUDOCUTSITE, or an empty string.

    Empty stays empty. An unknown label must not be treated as DNase, or every
    run without an assay would draw cut sites.
    """
    key = (assay or "").upper().replace(" ", "").replace("_", "").replace("-", "")
    if not key or key in {"PENDING", "NOTASKED", "AUTO"}:
        return ""
    if "PSEUDO" in key:
        return "PSEUDOCUTSITE"
    if any(marker in key for marker in ("DEAMINASE", "ACCESS", "DDDA")):
        return "DEAMINASE"
    if "SCATAC" in key or "SINGLECELLATAC" in key:
        return "SCATAC"
    if "ATAC" in key:
        return "ATAC"
    if "DNASE" in key:
        return "DNASE"
    return ""


def _resolve_assay(req: SummaryRequest, run_dir: Path,
                   table_a: list[dict] | None = None) -> str | None:
    """Explicit ``--assay``, then the run record, then confirmation Q2."""
    if req.assay and str(req.assay).strip():
        return str(req.assay).strip()
    for path in (
        run_dir / "spec.json",
        run_dir / "library.json",
        run_dir / "footprints.summary.json",
        run_dir / "prep" / "input.json",
    ):
        body = _read_json(path)
        if not isinstance(body, dict):
            continue
        library = body.get("library") if isinstance(body.get("library"), dict) else {}
        for raw in (body.get("assay"), library.get("assay"), body.get("declared_assay")):
            if raw not in (None, ""):
                return str(raw)
    for row in table_a or []:
        topic = str(row.get("topic") or "").strip().lower()
        qid = str(row.get("q") or "").strip().upper()
        if topic != "assay" and qid != "Q2":
            continue
        value = str(row.get("value") or "").strip()
        if value and value.lower() not in {"pending", "not asked"}:
            return value
    return None


def _signal_kind(requested: str, caller: str | None, assay: str | None = None) -> str:
    """Which event the strongest-footprint profile counts.

    ``auto`` follows the assay: ATAC/scATAC are Tn5 insertions, DNase is the
    DNase cut, deaminase is the C→T/G→A conversion. A HINT run on DNase is
    still DNase. With no assay, HINT/ATAC stay on Tn5 and everything else
    stays on coverage depth.
    """
    choice = (requested or "auto").strip().lower().replace("_", "-")
    if choice not in {"", "auto"}:
        mapped = _SIGNAL_ALIASES.get(choice)
        if mapped is None:
            raise ValueError(
                "signal must be auto, atac-cuts, dnase-cuts, deaminase-edits, or depth"
            )
        return mapped
    norm = _normalize_signal_assay(assay)
    if norm in {"ATAC", "SCATAC"}:
        return "atac-cuts"
    if norm == "DNASE":
        return "dnase-cuts"
    if norm in {"DEAMINASE", "PSEUDOCUTSITE"}:
        return "deaminase-edits"
    name = (caller or "").upper()
    if "ACCESS" in name or "DEAMINASE" in name:
        return "deaminase-edits"
    if "HINT" in name or name in {"ATAC", "SCATAC"}:
        return "atac-cuts"
    return "depth"


def _signal_ylabel(kind: str) -> str:
    return {
        "atac-cuts": "Tn5 insertions",
        "dnase-cuts": "DNase cuts",
        "deaminase-edits": "Deaminase conversions",
        "depth": "Depth",
    }.get(kind, "Depth")


def _signal_prose(kind: str) -> str:
    return {
        "atac-cuts": "Tn5 insertions",
        "dnase-cuts": "DNase cuts",
        "deaminase-edits": "deaminase C→T/G→A conversions",
        "depth": "coverage",
    }.get(kind, "coverage")


def _event_uses_five_prime(kind: str, assay_norm: str) -> bool:
    """5' ends are the event for Tn5, DNase, and a pseudo-cutsite BAM.

    A raw deaminase BAM has no cut. The conversion is the C→T or G→A base.
    """
    if kind in {"atac-cuts", "dnase-cuts"}:
        return True
    return kind == "deaminase-edits" and assay_norm == "PSEUDOCUTSITE"


def _threshold_from_summary(path: Path | None) -> tuple[float | None, str]:
    if path is None:
        return None, ""
    body = _read_json(path)
    if not isinstance(body, dict):
        return None, ""
    for key in ("calling_threshold", "score_threshold", "fp_threshold", "fdr"):
        raw = body.get(key)
        if raw in (None, ""):
            continue
        try:
            return float(raw), key
        except (TypeError, ValueError):
            continue
    return None, ""


def _calling_threshold(req: SummaryRequest, intervals: list[Interval],
                       bed: Path | None, run_dir: Path) -> tuple[float | None, str]:
    if req.calling_threshold is not None:
        return float(req.calling_threshold), "cli"
    for path in (
        (bed.parent / "footprints.summary.json") if bed else None,
        run_dir / "footprints.summary.json",
        run_dir / "footprints" / "footprints.summary.json",
    ):
        value, source = _threshold_from_summary(path)
        if value is not None:
            return value, source
    scores = [iv.score for iv in intervals if iv.score is not None]
    if not scores:
        return None, ""
    return min(scores), "min_retained_score"


def _cell_calling_threshold(intervals: list[Interval], bed: Path, *,
                            higher_is_stronger: bool) -> tuple[float | None, str]:
    """Cutoff for one cell type. Not the run-level line.

    A CLI value or the run's ``footprints.summary.json`` is one number for the
    whole run. Cell types keep the summary written beside their own BED, and
    otherwise the edge of the scores that BED still contains.
    """
    for path in (
        bed.parent / "footprints.summary.json",
        bed.parent / "footprints" / "footprints.summary.json",
    ):
        value, source = _threshold_from_summary(path)
        if value is not None:
            return value, source
    scores = [iv.score for iv in intervals if iv.score is not None]
    if not scores:
        return None, ""
    if higher_is_stronger:
        return min(scores), "min_retained_score"
    return max(scores), "max_retained_score"


def _write_celltype_position_scores(cell_samples: list[tuple[str, Path, list[Interval]]],
                                    fig_dir: Path, tab_dir: Path, outdir: Path,
                                    higher_is_stronger: bool) -> dict:
    """One position-score histogram per cell type, with that cell type's cutoff."""
    hist_rows: list[dict] = []
    thr_rows: list[dict] = []
    figures: list[str] = []
    images: list[tuple[str, str]] = []
    thresholds: list[dict] = []
    missing: list[str] = []
    used_slugs: dict[str, int] = {}
    for label, bed, intervals in cell_samples:
        scores = [float(iv.score) for iv in intervals if iv.score is not None]
        threshold, source = _cell_calling_threshold(
            intervals, bed, higher_is_stronger=higher_is_stronger,
        )
        view = _position_score_view(scores, threshold, higher_is_stronger=higher_is_stronger)
        if view is None:
            missing.append(label)
            continue
        slug = _celltype_slug(label)
        n_used = used_slugs.get(slug, 0) + 1
        used_slugs[slug] = n_used
        if n_used > 1:
            slug = f"{slug}_{n_used}"
        for row in view["bins"]:
            hist_rows.append({
                "cell_type": label,
                "bin_start": row["bin_start"],
                "bin_end": row["bin_end"],
                "n": row["n"],
                "side": row["side"],
            })
        thr_rows.append({
            "cell_type": label,
            "threshold": _fmt_num(threshold) if threshold is not None else "",
            "source": source,
            "score_min": _fmt_num(view["score_min"]),
            "score_max": _fmt_num(view["score_max"]),
            "n": view["n"],
            "n_below": view["n_below"],
            "n_above": view["n_above"],
            "n_omitted_high": view["n_omitted"],
            "display_max": _fmt_num(view["display_max"]),
        })
        drawn = _plot_score_hist(
            fig_dir / "position_score" / f"{slug}.png",
            view, threshold, source, higher_is_stronger,
            title=f"{label} position-score distribution",
        )
        figures += drawn
        if drawn:
            images.append((label, _rel(Path(drawn[0]), outdir)))
        thresholds.append({
            "cell_type": label,
            "threshold": threshold,
            "source": source,
        })
    tables: list[str] = []
    if hist_rows:
        hist_path = tab_dir / "position_score_hist_by_celltype.tsv"
        _write_tsv(hist_path, list(hist_rows[0].keys()), hist_rows)
        tables.append(str(hist_path))
    if thr_rows:
        thr_path = tab_dir / "calling_threshold_by_celltype.tsv"
        _write_tsv(thr_path, list(thr_rows[0].keys()), thr_rows)
        tables.append(str(thr_path))
    n_drawn = len(images)
    sentence = (
        f"Each of the {n_drawn} cell types has its own position-score histogram. "
        "The filter line is that cell type's cutoff, recorded beside its BED, "
        "or the edge of the scores that BED still contains when no cutoff was written. "
        "Cell types do not have to share one threshold."
    )
    recorded = [row for row in thr_rows if row["threshold"] != ""]
    unique = {row["threshold"] for row in recorded}
    if len(unique) > 1:
        shown = ", ".join(f"{row['cell_type']} {_fmt_num(float(row['threshold']))}" for row in recorded[:6])
        extra = f", and {len(recorded) - 6} more in the table" if len(recorded) > 6 else ""
        sentence += f" The cutoffs here are not the same: {shown}{extra}."
    if missing:
        shown_missing = ", ".join(missing[:8])
        extra_missing = f" ({len(missing)} cell types)" if len(missing) > 8 else ""
        sentence += f" No score column for {shown_missing}{extra_missing}."
    where = ""
    if n_drawn:
        where = ("One figure per cell type: `figures/position_score/<cell_type>.png`. "
                 "Bins: `tables/position_score_hist_by_celltype.tsv`. "
                 "Thresholds: `tables/calling_threshold_by_celltype.tsv`.")
    return {
        "tables": tables,
        "figures": figures,
        "images": images,
        "n_drawn": n_drawn,
        "thresholds": thresholds,
        "sentence": sentence,
        "where": where,
    }


def _below_filter(score: float, threshold: float | None, higher_is_stronger: bool) -> bool:
    """Scores on the low side of the line. The line itself stays with the retained side."""
    if threshold is None:
        return False
    if higher_is_stronger:
        return score < threshold
    return score <= threshold


def _high_outlier_cap(scores: list[float]) -> float | None:
    """Upper display limit when a few scores are far above the bulk. None means plot everything."""
    if len(scores) < 8:
        return None
    ordered = sorted(scores)
    q1 = _quantile(ordered, 0.25)
    q3 = _quantile(ordered, 0.75)
    fence = q3 + 3.0 * (q3 - q1)
    p99 = _quantile(ordered, 0.99)
    cap = max(fence, p99)
    if ordered[-1] <= cap:
        return None
    return cap


def _position_score_view(scores: list[float], threshold: float | None,
                         *, higher_is_stronger: bool) -> dict | None:
    """All site scores, split by the filter, with an upper cap so one outlier cannot hide the line."""
    if not scores:
        return None
    cap = _high_outlier_cap(scores)
    display_max = max(scores) if cap is None else cap
    if threshold is not None and threshold > display_max:
        display_max = threshold
    shown = [score for score in scores if score <= display_max]
    omitted = [score for score in scores if score > display_max]
    n_below = sum(1 for score in scores if _below_filter(score, threshold, higher_is_stronger))
    n_above = len(scores) - n_below
    lo = min(shown) if shown else min(scores)
    hi = max(shown) if shown else display_max
    if threshold is not None:
        lo = min(lo, threshold)
        hi = max(hi, min(threshold, display_max))
    bins = _split_score_bins(shown, lo, hi, threshold, higher_is_stronger)
    return {
        "n": len(scores),
        "n_below": n_below,
        "n_above": n_above,
        "n_omitted": len(omitted),
        "score_min": min(scores),
        "score_max": max(scores),
        "display_max": display_max,
        "bins": bins,
    }


def _split_score_bins(scores: list[float], lo: float, hi: float, threshold: float | None,
                      higher_is_stronger: bool) -> list[dict]:
    if not scores:
        return []
    if lo == hi:
        side = "below" if _below_filter(lo, threshold, higher_is_stronger) else "above"
        return [{"bin_start": lo, "bin_end": hi, "n": len(scores), "side": side}]
    span = hi - lo
    if span <= 80 and all(float(score).is_integer() for score in scores):
        width = 1.0
    else:
        width = span / 40.0
    n_bins = max(1, int(math.ceil(span / width)))
    below = [0] * n_bins
    above = [0] * n_bins
    for score in scores:
        idx = min(n_bins - 1, int((score - lo) / width))
        if _below_filter(score, threshold, higher_is_stronger):
            below[idx] += 1
        else:
            above[idx] += 1
    rows = []
    for i in range(n_bins):
        start = lo + i * width
        end = hi if i == n_bins - 1 else lo + (i + 1) * width
        if below[i]:
            rows.append({"bin_start": start, "bin_end": end, "n": below[i], "side": "below"})
        if above[i]:
            rows.append({"bin_start": start, "bin_end": end, "n": above[i], "side": "above"})
    return rows


def _plot_score_hist(path: Path, view: dict, threshold: float | None,
                     source: str, higher_is_stronger: bool,
                     title: str = "MPBS position-score distribution") -> list[str]:
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.6, 4.3))
    bins = view["bins"]
    for side, color in (("below", "#B0B7C3"), ("above", _BAR)):
        rows = [row for row in bins if row["side"] == side]
        if not rows:
            continue
        widths = [max(row["bin_end"] - row["bin_start"], 1e-6) for row in rows]
        label = "Below filter" if side == "below" else "Above filter"
        if threshold is None:
            label = "Sites"
        ax.bar([row["bin_start"] for row in rows], [row["n"] for row in rows],
               width=widths, align="edge", color=color, label=label)
    n = view["n"] or 1
    pct_below = 100.0 * view["n_below"] / n
    pct_above = 100.0 * view["n_above"] / n
    if threshold is not None:
        kept = "higher scores kept" if higher_is_stronger else "lower scores kept"
        label = f"filter {threshold:g}"
        if source and source != "min_retained_score":
            label = f"filter {threshold:g} ({source})"
        elif source == "min_retained_score":
            label = f"filter {threshold:g} (min retained)"
        elif source == "max_retained_score":
            label = f"filter {threshold:g} (max retained)"
        ax.axvline(threshold, color=_ACCENT, linewidth=1.4, label=f"{label}, {kept}")
        note = (f"Below: {view['n_below']} ({pct_below:.1f}%)\n"
                f"Above: {view['n_above']} ({pct_above:.1f}%)")
    else:
        note = f"Sites: {view['n']}"
    if view["n_omitted"]:
        note += f"\n{view['n_omitted']} scores > {view['display_max']:.4g} not shown"
    ax.text(0.98, 0.95, note, transform=ax.transAxes, ha="right", va="top", color=ink,
            fontsize=9, bbox={"boxstyle": "round", "facecolor": "#F8F9FA", "edgecolor": grid})
    edges = [row["bin_start"] for row in bins] + [row["bin_end"] for row in bins]
    if edges:
        left, right = min(edges), max(edges)
        span = max(right - left, 1.0)
        if threshold is not None and view["n_below"] == 0:
            left = min(left, threshold - 0.08 * span)
        if threshold is not None and view["n_above"] == 0:
            right = max(right, threshold + 0.08 * span)
        ax.set_xlim(left - 0.02 * span, right + 0.04 * span)
    ax.legend(frameon=False, loc="upper left")
    ax.set_xlabel("Position score")
    ax.set_ylabel("Sites")
    ax.set_title(title)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _resolve_chrom_sizes(req: SummaryRequest, run_dir: Path) -> dict[str, int]:
    path = Path(req.chrom_sizes) if req.chrom_sizes else None
    if path is None:
        for candidate in (run_dir / "chrom.sizes", run_dir / "hg38.chrom.sizes"):
            if candidate.is_file():
                path = candidate
                break
    if path is None or not path.is_file():
        return {}
    sizes: dict[str, int] = {}
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) < 2 or parts[0].startswith("#"):
                continue
            try:
                sizes[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return sizes


def _chrom_sort_key(chrom: str) -> tuple:
    body = chrom[3:] if chrom.lower().startswith("chr") else chrom
    if body.isdigit():
        return (0, int(body), chrom)
    return (1, body, chrom)


def _stream_chrom_counts(beds: list[tuple[str, Path]]) -> Counter:
    """Count footprint rows per chromosome without keeping the intervals."""
    counts: Counter = Counter()
    for _label, path in beds:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw or raw.startswith(("#", "track", "browser")):
                    continue
                parts = raw.split("\t") if "\t" in raw else raw.split()
                if len(parts) < 3:
                    continue
                try:
                    start, end = int(parts[1]), int(parts[2])
                except ValueError:
                    continue
                if end <= start:
                    continue
                counts[parts[0]] += 1
    return counts


def _chromosome_rows_from_counts(counts: Counter, sizes: dict[str, int]) -> tuple[list[dict], str]:
    rows = []
    for chrom, n in sorted(counts.items(), key=lambda item: _chrom_sort_key(item[0])):
        length = sizes.get(chrom)
        per_mb = (n / length * 1_000_000) if length else None
        rows.append({
            "chrom": chrom,
            "n_footprints": n,
            "chrom_length": length if length else "",
            "per_base": (n / length) if length else "",
            "per_mb": per_mb if per_mb is not None else "",
        })
    note = ""
    if rows and not sizes:
        note = "No chromosome length table was found, so only the footprint count per chromosome was recorded, without a count-to-length ratio."
    elif rows and any(row["chrom_length"] == "" for row in rows):
        note = "Chromosomes missing from the length table were counted only."
    return rows, note


_CHROM_SENTENCE_RE = re.compile(
    r"(?:Footprints from all cell types|Footprints from [\w.+\-]+|Footprints) "
    r"are spread across \d+ chromosomes?\. "
    r"The most footprints are on \S+ \([\d,]+\)\."
    r"(?: Per megabase, the densest chromosome is \S+ \([\d.eE+\-]+ per Mb\)\.)?"
)
_CHROM_CAPTION_RE = re.compile(
    r"(?:[\w.+\-]+: |All cell types: )?Footprints per chromosome, and counts relative to chromosome length"
)


_CHROM_BY_CELL_MARK = "figures/chromosome_counts/<cell_type>.png"


def _patch_chromosome_prose(outdir: Path, sentence: str, caption: str,
                            extra_md: str = "", extra_html: str = "") -> None:
    """Refresh the total chromosome sentence without rewriting each cell type's own.

    Text after the per-cell marker is left in place. A summary that has no
    per-cell section yet gets that section appended.
    """
    specs = (
        ("SUMMARY.md", extra_md),
        ("summary.html", extra_html),
    )
    for name, extra in specs:
        path = outdir / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        head, sep, tail = text.partition(_CHROM_BY_CELL_MARK)
        head = _CHROM_SENTENCE_RE.sub(sentence, head)
        head = _CHROM_CAPTION_RE.sub(caption, head)
        if sep:
            text = head + sep + tail
        else:
            text = head.rstrip()
            if extra:
                text = text + "\n\n" + extra.rstrip() + "\n"
            else:
                text = text + "\n"
        path.write_text(text, encoding="utf-8")


def refresh_chromosome_overview(req: SummaryRequest) -> dict:
    """Rewrite only the cohort chromosome count and density figure."""
    token = _GROUP.set(_group_lexicon(getattr(req, "group_label", None) or "cell type"))
    try:
        return _refresh_chromosome_overview(req)
    finally:
        _GROUP.reset(token)


def _refresh_chromosome_overview(req: SummaryRequest) -> dict:
    run_dir = Path(req.run_dir)
    outdir = Path(req.outdir) if req.outdir else run_dir / "results_summary"
    fig_dir = outdir / "figures"
    tab_dir = outdir / "tables"
    fig_dir.mkdir(parents=True, exist_ok=True)
    tab_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    beds: list[tuple[str, Path]] = []
    if req.footprint_dir:
        beds.extend(_beds_under(Path(req.footprint_dir)))
    for src in req.celltype_dirs:
        beds.extend(_beds_under(Path(src)))
    seen: set[Path] = set()
    unique: list[tuple[str, Path]] = []
    for label, path in beds:
        key = path.resolve()
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        unique.append((label, path))
    if len(unique) < 2 and req.bed and Path(req.bed).is_file():
        unique = [(Path(req.bed).parent.name, Path(req.bed))]
    if not unique:
        errors.append("no footprint BED found for the chromosome overview")
        manifest = _empty_manifest(outdir, errors)
        _write_json(outdir / "manifest.json", manifest)
        return manifest
    if len(unique) >= 2:
        label = "All cell types"
    else:
        only_label, only_path = unique[0]
        label = _recorded_cell_type(req, run_dir, [(only_label, only_path, [])])
    chrom_sizes = _resolve_chrom_sizes(req, run_dir)
    counts = _stream_chrom_counts(unique)
    rows, note = _chromosome_rows_from_counts(counts, chrom_sizes)
    chrom_path = tab_dir / "chromosome_counts.tsv"
    _write_tsv(chrom_path, list(rows[0].keys()), rows)
    figures = _plot_chromosomes(fig_dir / "chromosome_counts.png", rows, label)
    sentence = _chrom_sentence(rows, label)
    caption = _chrom_caption(label)
    extra_md = ""
    extra_html = ""
    per_tables: list[str] = []
    if len(unique) >= 2:
        labeled_chroms: list[tuple[str, list[dict]]] = []
        for cell_label, path in unique:
            cell_counts = _stream_chrom_counts([(cell_label, path)])
            cell_rows, _cell_note = _chromosome_rows_from_counts(cell_counts, chrom_sizes)
            if cell_rows:
                labeled_chroms.append((cell_label, cell_rows))
        per_chrom = _write_chromosome_by_celltype(labeled_chroms, fig_dir, tab_dir, outdir)
        figures.extend(per_chrom["figures"])
        per_tables.extend(per_chrom["tables"])
        extra_md, extra_html = per_chrom["markdown"], per_chrom["html"]
        panels_extra = {
            "n_celltypes": per_chrom["n_drawn"],
            "n_requested": len(unique),
        }
    else:
        panels_extra = None
    _patch_chromosome_prose(outdir, sentence, caption, extra_md, extra_html)
    manifest_path = outdir / "manifest.json"
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, dict):
        manifest = {}
    panels = manifest.get("panels") if isinstance(manifest.get("panels"), dict) else {}
    panels["chromosome_counts"] = {
        "n_chroms": len(rows),
        "n_celltypes": len(unique),
        "n_footprints": int(sum(counts.values())),
        "with_length": any(row.get("per_mb") not in ("", None) for row in rows),
        "label": label,
    }
    if panels_extra is not None:
        panels["chromosome_counts_by_celltype"] = panels_extra
    manifest["panels"] = panels
    manifest["ok"] = True
    if note:
        manifest.setdefault("notes", [])
        if isinstance(manifest["notes"], list) and note not in manifest["notes"]:
            manifest["notes"].append(note)
    _write_json(manifest_path, manifest)
    return {
        "ok": True,
        "outdir": str(outdir),
        "label": label,
        "n_celltypes": len(unique),
        "n_footprints": int(sum(counts.values())),
        "sentence": sentence,
        "figures": figures,
        "tables": [str(chrom_path), *per_tables],
        "errors": errors,
    }


def _chromosome_overview_source(
    primary: list[Interval],
    cell_samples: list[tuple[str, Path, list[Interval]]],
    recorded_cell: str,
) -> tuple[list[Interval], str]:
    """Cohort overview counts every cell-type footprint.

    A single library keeps an explicitly recorded cell type. The run-directory
    name is not used as that label.
    """
    if len(cell_samples) >= 2:
        pooled = [iv for _label, _path, ivs in cell_samples for iv in ivs]
        return pooled, "All cell types"
    return primary, recorded_cell


def _semantic_cell_type(value: str, run_dir: Path) -> str:
    """Accept a recorded cell type. Reject a path, a task id, or the run directory name."""
    text = " ".join(str(value or "").split())
    if not text or len(text) > 80:
        return ""
    if any(mark in text for mark in ("/", "\\", "\x00")) or text.startswith("."):
        return ""
    if text == run_dir.name:
        return ""
    lowered = text.lower()
    if lowered.startswith("task-") or lowered.startswith("ctx-"):
        return ""
    if lowered in {"all cell types", "all_cell_types"}:
        return ""
    return text


def _cell_type_from_summary(run_dir: Path) -> str:
    path = run_dir / "footprints.summary.json"
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("cell_type", "cell_line", "celltype"):
        found = _semantic_cell_type(str(payload.get(key) or ""), run_dir)
        if found:
            return found
    return ""


def _recorded_cell_type(req: SummaryRequest, run_dir: Path,
                        cell_samples: list[tuple[str, Path, list[Interval]]]) -> str:
    named = _semantic_cell_type(getattr(req, "cell_type", None) or "", run_dir)
    if named:
        return named
    from_file = _cell_type_from_summary(run_dir)
    if from_file:
        return from_file
    if len(cell_samples) == 1:
        label, path, _intervals = cell_samples[0]
        try:
            own_bed = path.resolve().parent == run_dir.resolve()
        except OSError:
            own_bed = False
        if not own_bed:
            return _semantic_cell_type(label, run_dir)
    return ""


def _chromosome_table(intervals: list[Interval], sizes: dict[str, int]) -> tuple[list[dict], str]:
    counts = Counter(iv.chrom for iv in intervals)
    rows = []
    for chrom, n in sorted(counts.items(), key=lambda item: _chrom_sort_key(item[0])):
        length = sizes.get(chrom)
        per_mb = (n / length * 1_000_000) if length else None
        rows.append({
            "chrom": chrom,
            "n_footprints": n,
            "chrom_length": length if length else "",
            "per_base": (n / length) if length else "",
            "per_mb": per_mb if per_mb is not None else "",
        })
    note = ""
    if rows and not sizes:
        note = "No chromosome length table was found, so only the footprint count per chromosome was recorded, without a count-to-length ratio."
    elif rows and any(row["chrom_length"] == "" for row in rows):
        note = "Chromosomes missing from the length table were counted only."
    return rows, note


def _write_chromosome_by_celltype(labeled_rows: list[tuple[str, list[dict]]],
                                  fig_dir: Path, tab_dir: Path, outdir: Path) -> dict:
    """One count-and-density figure per cell type. The total figure stays separate."""
    table_rows: list[dict] = []
    figures: list[str] = []
    images: list[tuple[str, str, str]] = []
    used_slugs: dict[str, int] = {}
    md: list[str] = []
    html_parts: list[str] = []
    for label, rows in labeled_rows:
        slug = _celltype_slug(label)
        n_used = used_slugs.get(slug, 0) + 1
        used_slugs[slug] = n_used
        if n_used > 1:
            slug = f"{slug}_{n_used}"
        for row in rows:
            table_rows.append({"cell_type": label, **row})
        drawn = _plot_chromosomes(
            fig_dir / "chromosome_counts" / f"{slug}.png", rows, label,
        )
        figures += drawn
        if not drawn:
            continue
        rel = _rel(Path(drawn[0]), outdir)
        cell_sentence = _chrom_sentence(rows, label)
        caption = _chrom_caption(label)
        images.append((label, rel, cell_sentence))
        md.append(f"\n### {label}\n")
        md.append(cell_sentence + "\n")
        md.append(f"![{caption}]({rel})\n\n*{caption}*\n")
        html_parts.append(f"<h3>{html.escape(label)}</h3>")
        html_parts.append(f"<p>{html.escape(cell_sentence)}</p>")
        html_parts.append(
            f"<figure><img src=\"{html.escape(rel)}\" alt=\"{html.escape(caption)}\">"
            f"<figcaption>{html.escape(caption)}</figcaption></figure>"
        )
    tables: list[str] = []
    if table_rows:
        path = tab_dir / "chromosome_counts_by_celltype.tsv"
        _write_tsv(path, list(table_rows[0].keys()), table_rows)
        tables.append(str(path))
    n_drawn = len(images)
    sentence = (
        "The chromosome figure above is the total across cell types. "
        f"Each of the {n_drawn} cell types is also drawn separately, "
        "with its own footprint count and per-megabase density."
    )
    where = ""
    if n_drawn:
        where = ("One figure per cell type: `figures/chromosome_counts/<cell_type>.png`. "
                 "Per-cell table: `tables/chromosome_counts_by_celltype.tsv`.")
    markdown = ""
    html_block = ""
    if n_drawn:
        markdown = sentence + "\n\n" + where + "\n" + "".join(md)
        html_block = (
            f"<p>{html.escape(sentence)}</p><p>{html.escape(where)}</p>"
            + "".join(html_parts)
        )
    return {
        "tables": tables,
        "figures": figures,
        "images": images,
        "n_drawn": n_drawn,
        "sentence": sentence,
        "where": where,
        "markdown": markdown,
        "html": html_block,
    }


def _chromosome_count_order(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda row: (-int(row["n_footprints"]), _chrom_sort_key(str(row["chrom"]))))


def _chromosome_density_order(rows: list[dict]) -> list[dict]:
    return sorted(
        rows,
        key=lambda row: (
            -(float(row["per_mb"]) if row["per_mb"] != "" else -1.0),
            _chrom_sort_key(str(row["chrom"])),
        ),
    )


def _chromosome_heading(label: str) -> str:
    text = label.strip()
    if text == "All cell types":
        return "All cell types"
    if not text:
        return "Footprint counts by chromosome"
    return f"Cell type: {text}"


def _plot_chromosomes(path: Path, rows: list[dict], label: str = "") -> list[str]:
    plt, ink, _muted, grid = _style()
    rows = [row for row in rows if row.get("chrom") != "chrY"]
    by_count = _chromosome_count_order(rows)
    has_ratio = any(row["per_mb"] != "" for row in rows)
    fig, axes = plt.subplots(1, 2 if has_ratio else 1, figsize=(11.0 if has_ratio else 7.2, 4.6),
                             squeeze=False)
    count_labels = [row["chrom"] for row in by_count]
    axes[0][0].bar(count_labels, [int(row["n_footprints"]) for row in by_count], color=_BAR)
    axes[0][0].set_title("Footprints per chromosome")
    axes[0][0].set_ylabel("Footprints")
    axes[0][0].tick_params(axis="x", rotation=90, labelsize=7)
    _finish_axes(axes[0][0], ink, grid)
    if has_ratio:
        by_density = _chromosome_density_order(rows)
        density_labels = [row["chrom"] for row in by_density]
        ratios = [float(row["per_mb"]) if row["per_mb"] != "" else 0 for row in by_density]
        axes[0][1].bar(density_labels, ratios, color=_ACCENT)
        axes[0][1].set_title("Footprints per Mb")
        axes[0][1].set_ylabel("Footprints / Mb")
        axes[0][1].tick_params(axis="x", rotation=90, labelsize=7)
        _finish_axes(axes[0][1], ink, grid)
    fig.suptitle(_chromosome_heading(label), fontsize=13, color=ink)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    return _save(fig, path)


_OCC_PSEUDO = 1e-4


def _annotation_for_cell(label: str, bed: Path, run_dir: Path, *,
                         motif_dir: Path | None = None) -> Path | None:
    """Find the motif table that belongs to one cell-type footprint BED.

    Region pipeline writes footprint_motif/<slug>/footprint_tf_annotations.tsv for
    HINT/<slug>/footprints.bed. When --motif-dir is set, that directory is tried
    first so plotting follows the generation path instead of only rediscovering a
    folder named footprint_motif under the run directory.
    """
    names = _cell_slug_names(label, bed)
    direct = bed.parent / "footprint_tf_annotations.tsv"
    if direct.is_file():
        return direct
    motif_roots: list[Path] = []
    if motif_dir is not None:
        motif_roots.append(Path(motif_dir))
    for root in (run_dir, bed.parent, *list(bed.parents)[:8]):
        motif_roots.append(root / "footprint_motif")
        # HINT/<slug>/ -> <run>/footprint_motif/<slug>/
        if root.name == "HINT":
            motif_roots.append(root.parent / "footprint_motif")
    seen: set[Path] = set()
    for motif in motif_roots:
        key = motif.resolve() if motif.exists() else motif
        if key in seen:
            continue
        seen.add(key)
        if not motif.is_dir():
            continue
        for name in names:
            path = motif / name / "footprint_tf_annotations.tsv"
            if path.is_file():
                return path
    return None


def _cell_annotation_paths(
    cell_samples: list[tuple[str, Path, list[Interval]]],
    primary_ann: Path | None,
    run_dir: Path,
    *,
    motif_dir: Path | None = None,
    caller: str | None = None,
) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for label, bed, _intervals in cell_samples:
        path = motif_annotation.usable_tf_tsv(
            _annotation_for_cell(label, bed, run_dir, motif_dir=motif_dir),
            caller,
        )
        if path is None:
            continue
        key = path.resolve()
        if key in seen:
            continue
        seen.add(key)
        found.append((label, path))
    allowed_primary = motif_annotation.usable_tf_tsv(primary_ann, caller)
    if not found and allowed_primary is not None:
        found.append((allowed_primary.parent.name, allowed_primary))
    return found


def _count_annotated_tfs(path: Path) -> tuple[int, Counter]:
    """Footprint rows and how many carry each TF. One row is one footprint."""
    counts: Counter = Counter()
    n = 0
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if not reader.fieldnames:
            return 0, counts
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        c_tf = fields.get("annotated_tfs") or fields.get("tf") or fields.get("tfs")
        if not c_tf:
            return 0, counts
        for rec in reader:
            n += 1
            for tf in _split_tfs(rec.get(c_tf) or ""):
                counts[tf] += 1
    return n, counts


def _log2_vs_other(rate: float, other_mean: float) -> float:
    """log2 of this occupancy over the mean of the other groups where occupancy is defined."""
    return math.log2((rate + _OCC_PSEUDO) / (other_mean + _OCC_PSEUDO))


def _specificity_table(rates: dict[str, dict[str, float]], cells: list[str]) -> list[dict]:
    """L and share from groups where occupancy is defined. A missing group is omitted, not zero."""
    rows: list[dict] = []
    for tf in sorted(rates):
        defined = [(cell, float(rates[tf][cell])) for cell in cells if cell in rates[tf]]
        if len(defined) < 2:
            continue
        total = sum(rate for _cell, rate in defined)
        for cell, rate in defined:
            others = [other for other_cell, other in defined if other_cell != cell]
            other_mean = sum(others) / len(others)
            rows.append({
                "cell_type": cell,
                "tf": tf,
                "occupancy": rate,
                "mean_other": other_mean,
                "specificity_share": (rate / total) if total > 0 else None,
                "log2_fc_vs_other": _log2_vs_other(rate, other_mean),
            })
    return rows


def _occupancy_sentence(rows: list[dict], n_cells: int = 0, n_shown_cells: int = 0) -> str:
    best = max(rows, key=lambda row: (float(row["occupancy"]), row["tf"]))
    text = (f"Occupancy is bound motif sites divided by candidate motif sites (B/N). "
            f"A group with no candidate sites is omitted. "
            f"The highest is {best['cell_type']} · {best['tf']} ({_fmt_num(float(best['occupancy']))}).")
    if n_cells > _CELLTYPE_FIGURE_CAP:
        text += (f" There are {n_cells} cell types; the figure shows the {n_shown_cells} cell types "
                 "with the most footprints, and the rest are in the table.")
    return text


def _specificity_sentence(rows: list[dict], n_shown: int, n_cells: int = 0, n_shown_cells: int = 0) -> str:
    best = max(rows, key=lambda row: (float(row["log2_fc_vs_other"]), row["tf"]))
    text = (f"Cell-type specificity is log2[(this occupancy + 1e-4) / (mean occupancy of the other groups where occupancy is defined + 1e-4)]. "
            f"A missing group is not entered as zero. The strongest enrichment is {best['cell_type']} · {best['tf']} "
            f"(L={_fmt_num(float(best['log2_fc_vs_other']))}). The figure shows the {n_shown} TFs with the highest maximum L, "
            "and the color scale is clipped from −3 to 3.")
    if n_cells > _CELLTYPE_FIGURE_CAP:
        text += (f" There are {n_cells} cell types. The figure shows {n_shown_cells}: the peak cell type "
                 "of each displayed TF is kept, and the remaining places go to the cell types with the "
                 "highest maximum L. The rest are in the table.")
    return text


def _specificity_cmap():
    """Purple–white–green. Low L is purple, zero is white, high L is green."""
    from matplotlib.colors import LinearSegmentedColormap
    return LinearSegmentedColormap.from_list(
        "specificity_pu_wh_gn",
        [
            (0.0, "#542788"),
            (0.5, "#F7F7F7"),
            (1.0, "#1B7837"),
        ],
    )


def _plot_rate_heatmap(path: Path, tfs: list[str], cells: list[str], matrix: list[list[float]],
                       *, title: str, cbar: str, cmap, vmin: float, vmax: float) -> list[str]:
    """Square-cell heatmap. Every label is 5 pt; the colorbar matches the matrix height."""
    plt, ink, _muted, _grid = _style()
    pt = 5.0
    mm = 25.4
    n_tf, n_cell = len(tfs), len(cells)
    cell = 4.0
    heat_w = cell * n_cell
    heat_h = cell * n_tf

    def text_mm(label: str) -> float:
        return max(len(label), 1) * pt * 0.52 * mm / 72.0

    y_lab = max((text_mm(name) for name in tfs), default=8.0)
    x_lab = max((text_mm(name) for name in cells), default=8.0)
    angle = math.radians(55.0)
    x_drop = x_lab * math.sin(angle) + (pt * mm / 72.0) * math.cos(angle)
    left = y_lab + 6.5
    bottom = x_drop + 5.5
    top = 6.0
    gap = 2.4
    cbar_w = 2.6
    right = 9.0
    fig_w = (left + heat_w + gap + cbar_w + right) / mm
    fig_h = (bottom + heat_h + top) / mm
    fig = plt.figure(figsize=(fig_w, fig_h), facecolor="white")

    def place(x: float, y: float, w: float, h: float) -> list[float]:
        return [x / mm / fig_w, y / mm / fig_h, w / mm / fig_w, h / mm / fig_h]

    import numpy as np
    values = np.asarray(matrix, dtype=float)
    masked = np.ma.masked_invalid(values)
    ax = fig.add_axes(place(left, bottom, heat_w, heat_h))
    if np.ma.is_masked(masked):
        ax.set_facecolor("#E6E6E6")
    image = ax.imshow(masked, cmap=cmap, vmin=vmin, vmax=vmax, aspect="equal", interpolation="nearest")
    ax.set_xlim(-0.5, n_cell - 0.5)
    ax.set_ylim(n_tf - 0.5, -0.5)
    ax.set_xticks(range(n_cell))
    ax.set_xticklabels(cells, rotation=55, ha="right", rotation_mode="anchor", fontsize=pt, color=ink)
    ax.set_yticks(range(n_tf))
    ax.set_yticklabels(tfs, fontsize=pt, color=ink)
    ax.tick_params(axis="x", length=0, pad=1, colors=ink, labelsize=pt)
    ax.tick_params(axis="y", length=0, pad=1, colors=ink, labelsize=pt)
    for spine in ax.spines.values():
        spine.set_color(ink)
        spine.set_linewidth(0.4)

    cax = fig.add_axes(place(left + heat_w + gap, bottom, cbar_w, heat_h))
    bar = fig.colorbar(image, cax=cax)
    if vmin < 0 < vmax:
        ticks = [vmin, 0.0, vmax]
    else:
        ticks = [vmin, (vmin + vmax) / 2.0, vmax]
    bar.set_ticks(ticks)
    bar.set_ticklabels([str(int(tick)) if float(tick).is_integer() else f"{tick:g}" for tick in ticks])
    bar.ax.tick_params(labelsize=pt, length=1.2, width=0.35, pad=1, colors=ink)
    bar.set_label(cbar, fontsize=pt, color=ink, labelpad=2)
    bar.outline.set_linewidth(0.4)
    bar.outline.set_edgecolor(ink)

    fig.text(
        (left + heat_w / 2) / mm / fig_w,
        (bottom + heat_h + 1.4) / mm / fig_h,
        title, ha="center", va="bottom", fontsize=pt, color=ink,
    )
    fig.text(
        (left + heat_w / 2) / mm / fig_w,
        1.0 / mm / fig_h,
        "Cell type", ha="center", va="bottom", fontsize=pt, color=ink,
    )
    fig.text(
        1.2 / mm / fig_w,
        (bottom + heat_h / 2) / mm / fig_h,
        "TF", ha="left", va="center", rotation=90, fontsize=pt, color=ink,
    )
    return _save(fig, path)


_BN_FILE_NAMES = (
    "occupancy_bn.tsv",
    "celltype_occupancy.tsv",
    "region_peak_occupancy.tsv",
    "cd34_fig5_paired.csv",
)


def _parse_count(value: object) -> int | None:
    text = str(value or "").strip()
    if text in {"", "NA", "nan", "NaN", "None"}:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _bn_rows_from_table(path: Path, caller: str | None) -> list[dict]:
    """Occupancy rows O = B/N. N = 0 is omitted, not stored as zero."""
    delim = "," if path.suffix.lower() == ".csv" else "\t"
    with path.open(encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=delim)
        if not reader.fieldnames:
            return []
        lower = {name.strip().lower(): name for name in reader.fieldnames}
        tf_col = lower.get("tf") or lower.get("tf_name")
        cell_col = lower.get("cell_type") or lower.get("group")
        n_col = lower.get("n_candidates")
        if not tf_col or not cell_col or not n_col:
            return []
        bound_col = lower.get("n_bound")
        if bound_col is None and caller:
            bound_col = lower.get(f"n_bound_{caller}".lower())
        if bound_col is None:
            bound_cols = [name for key, name in lower.items() if key.startswith("n_bound_")]
            if len(bound_cols) == 1:
                bound_col = bound_cols[0]
        if bound_col is None:
            return []
        rows: list[dict] = []
        for record in reader:
            n_candidates = _parse_count(record.get(n_col))
            n_bound = _parse_count(record.get(bound_col))
            tf = str(record.get(tf_col) or "").strip()
            cell = str(record.get(cell_col) or "").strip()
            if n_candidates is None or n_bound is None or n_candidates <= 0 or not tf or not cell:
                continue
            rows.append({
                "cell_type": cell,
                "tf": tf,
                "n_bound": n_bound,
                "n_candidates": n_candidates,
                "occupancy": n_bound / n_candidates,
            })
        return rows


def _find_bn_occupancy(
    pairs: list[tuple[str, Path]],
    run_dir: Path,
    caller: str | None,
) -> list[dict]:
    """Read a motif-site occupancy table. Footprint-label tables are not a substitute."""
    roots: list[Path] = [run_dir, run_dir / "tables"]
    files: list[Path] = []
    for _label, path in pairs:
        files.append(path)
        roots.append(path.parent)
    seen: set[Path] = set()
    for root in roots:
        if root.is_dir():
            files.extend(root / name for name in _BN_FILE_NAMES)
    for path in files:
        if not path.is_file():
            continue
        try:
            key = path.resolve()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        rows = _bn_rows_from_table(path, caller)
        if rows:
            return rows
    return []


def _add_occupancy_specificity(
    req: SummaryRequest,
    run_dir: Path,
    cell_samples: list[tuple[str, Path, list[Interval]]],
    primary_ann: Path | None,
    tab_dir: Path,
    fig_dir: Path,
    doc: "_Doc",
    tables: list[str],
    figures: list[str],
    panels: dict[str, dict],
    conclusions: list[str],
    skipped: list[dict[str, str]],
    *,
    motif_dir: Path | None = None,
) -> None:
    """Motif-site occupancy B/N, then specificity over groups where that ratio is defined."""
    pairs = _cell_annotation_paths(
        cell_samples, primary_ann, run_dir, motif_dir=motif_dir, caller=req.caller,
    )
    occ_rows = _find_bn_occupancy(pairs, run_dir, req.caller)
    if not occ_rows:
        skipped.append({"panel": "occupancy_rate", "reason": "no_motif_candidates"})
        skipped.append({"panel": "celltype_specificity", "reason": "no_motif_candidates"})
        return

    cells: list[str] = []
    rates: dict[str, dict[str, float]] = {}
    n_by_cell: dict[str, float] = {}
    for row in occ_rows:
        cell = row["cell_type"]
        if cell not in n_by_cell:
            cells.append(cell)
            n_by_cell[cell] = 0.0
        n_by_cell[cell] += float(row["n_candidates"])
        rates.setdefault(row["tf"], {})[cell] = float(row["occupancy"])
    occ_path = tab_dir / "occupancy_rate.tsv"
    _write_tsv(occ_path, ["cell_type", "tf", "n_bound", "n_candidates", "occupancy"], [
        {**row, "occupancy": _fmt_num(float(row["occupancy"]))} for row in occ_rows
    ])
    tables.append(str(occ_path))
    shown_occ_cells = _cells_for_figure(cells, n_by_cell)
    occ_sentence = _occupancy_sentence(occ_rows, len(cells), len(shown_occ_cells))
    conclusions.append(occ_sentence)
    panels["occupancy_rate"] = {
        "n_celltypes": len(cells),
        "n_tfs": len(rates),
        "shown_celltypes": shown_occ_cells,
        "definition": "n_bound / n_candidates",
    }

    spec_rows = _specificity_table(rates, cells)
    shown_tfs: list[str]
    if len(cells) < 2 or not spec_rows:
        skipped.append({"panel": "celltype_specificity", "reason": "single_celltype"})
        shown_tfs = [row[0] for row in sorted(
            ((tf, max(cell_rates.values())) for tf, cell_rates in rates.items()),
            key=lambda item: (-item[1], item[0]),
        )[: req.top_tfs]]
    else:
        spec_path = tab_dir / "celltype_specificity.tsv"
        _write_tsv(spec_path, ["cell_type", "tf", "occupancy", "mean_other", "specificity_share", "log2_fc_vs_other"], [
            {**row,
             "occupancy": _fmt_num(float(row["occupancy"])),
             "mean_other": _fmt_num(float(row["mean_other"])),
             "specificity_share": "" if row["specificity_share"] is None else _fmt_num(float(row["specificity_share"])),
             "log2_fc_vs_other": _fmt_num(float(row["log2_fc_vs_other"]))}
            for row in spec_rows
        ])
        tables.append(str(spec_path))
        by_tf_max = {}
        for row in spec_rows:
            by_tf_max[row["tf"]] = max(by_tf_max.get(row["tf"], float("-inf")), float(row["log2_fc_vs_other"]))
        shown_tfs = [tf for tf, _score in sorted(by_tf_max.items(), key=lambda item: (-item[1], item[0]))[: req.top_tfs]]
        max_l = {}
        for row in spec_rows:
            max_l[row["cell_type"]] = max(
                max_l.get(row["cell_type"], float("-inf")), float(row["log2_fc_vs_other"]),
            )
        shown_spec_cells = _specificity_cells(cells, max_l, _peak_cell_types(spec_rows, shown_tfs))
        spec_lookup = {(row["tf"], row["cell_type"]): float(row["log2_fc_vs_other"]) for row in spec_rows}
        matrix = [[spec_lookup.get((tf, cell), float("nan")) for cell in shown_spec_cells] for tf in shown_tfs]
        fig_spec = _plot_rate_heatmap(
            fig_dir / "celltype_specificity.png", shown_tfs, shown_spec_cells, matrix,
            title="Cell-type specificity",
            cbar="log2 occupancy vs other cell types",
            cmap=_specificity_cmap(), vmin=-3.0, vmax=3.0,
        )
        figures += fig_spec
        panels["celltype_specificity"] = {
            "shown": shown_tfs,
            "shown_celltypes": shown_spec_cells,
            "n_celltypes": len(cells),
            "n_tfs": len(by_tf_max),
            "top": req.top_tfs,
            "scale": [-3, 3],
        }
        spec_sentence = _specificity_sentence(
            spec_rows, len(shown_tfs), len(cells), len(shown_spec_cells),
        )
        conclusions.append(spec_sentence)
        doc.h2("Cell-type specificity")
        doc.p(spec_sentence)
        if fig_spec:
            doc.image(_rel(Path(fig_spec[0]), fig_dir.parent), "TF specificity of each cell type")
        doc.p(f"Full table: `{_rel(spec_path, fig_dir.parent)}`. The color scale saturates from −3 to 3; L in the table is not clipped.")

    occ_matrix = [
        [float(rates[tf][cell]) if cell in rates.get(tf, {}) else float("nan") for cell in shown_occ_cells]
        for tf in shown_tfs
    ]
    fig_occ = _plot_rate_heatmap(
        fig_dir / "occupancy_rate.png", shown_tfs, shown_occ_cells, occ_matrix,
        title="Occupancy rate",
        cbar="Bound sites / candidate sites",
        cmap="viridis", vmin=0.0, vmax=1.0,
    )
    figures += fig_occ
    doc.h2("Occupancy rate")
    doc.p(occ_sentence)
    if fig_occ:
        doc.image(_rel(Path(fig_occ[0]), fig_dir.parent), "TF occupancy rate")
    doc.p(f"Every TF and group with candidate sites: `{_rel(occ_path, fig_dir.parent)}`. "
          "Occupancy is B/N. A group with N = 0 is omitted, and the leave-one-out mean uses only groups where occupancy is defined.")


_COMP_ORDER = ("no_tf", "one_tf", "two_or_more_tfs")


def _composition_rows(counts: Counter) -> list[dict]:
    total = sum(counts.values()) or 1
    return [
        {"class": key, "n": counts[key], "fraction": counts[key] / total}
        for key in _COMP_ORDER
    ]


def _annotation_composition(rows: list[dict]) -> list[dict]:
    counts = Counter()
    for row in rows:
        n = len(row.get("tfs") or [])
        if n <= 0:
            counts["no_tf"] += 1
        elif n == 1:
            counts["one_tf"] += 1
        else:
            counts["two_or_more_tfs"] += 1
    return _composition_rows(counts)


def _composition_of_annotation(path: Path) -> list[dict] | None:
    """0 / 1 / ≥2 TF counts from one annotation table. None when the table is empty."""
    counts: Counter = Counter()
    n = 0
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if not reader.fieldnames:
            return None
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        c_tf = fields.get("annotated_tfs") or fields.get("tf") or fields.get("tfs")
        if not c_tf:
            return None
        for rec in reader:
            n += 1
            k = len(_split_tfs(rec.get(c_tf) or ""))
            if k <= 0:
                counts["no_tf"] += 1
            elif k == 1:
                counts["one_tf"] += 1
            else:
                counts["two_or_more_tfs"] += 1
    if n == 0:
        return None
    return _composition_rows(counts)


def _load_cell_compositions(cell_samples: list[tuple[str, Path, list[Interval]]],
                            run_dir: Path, *,
                            motif_dir: Path | None = None) -> list[tuple[str, list[dict]]]:
    found: list[tuple[str, list[dict]]] = []
    for label, path in _cell_annotation_paths(
        cell_samples, None, run_dir, motif_dir=motif_dir,
    ):
        rows = _composition_of_annotation(path)
        if rows:
            found.append((label, rows))
    return found


def _sum_compositions(groups: list[list[dict]]) -> list[dict]:
    counts: Counter = Counter()
    for rows in groups:
        for row in rows:
            counts[row["class"]] += int(row["n"])
    return _composition_rows(counts)


def _add_annotation_composition(doc: "_Doc", tab_dir: Path, fig_dir: Path, outdir: Path,
                                tables: list[str], figures: list[str], panels: dict,
                                conclusions: list[str], skipped: list[dict], *,
                                run_rows: list[dict] | None,
                                cell_pairs: list[tuple[str, list[dict]]],
                                n_cell_samples: int,
                                cell_labels: list[str]) -> None:
    """Total composition, plus one figure per cell type when those tables exist.

    With two or more cell-type annotation tables the total is their sum, the
    same way the chromosome overview sums every cell type.
    """
    if cell_pairs:
        total = _sum_compositions([rows for _label, rows in cell_pairs])
        title = "All cell types: how many TFs annotate each footprint"
    elif run_rows is not None:
        total = run_rows
        title = "How many TFs annotate each footprint"
    else:
        if n_cell_samples >= 2:
            skipped.append({"panel": "annotation_composition_by_celltype", "reason": "no_annotation"})
        else:
            skipped.append({"panel": "annotation_composition_by_celltype", "reason": "no_celltypes"})
        return
    comp_path = tab_dir / "annotation_composition.tsv"
    _write_tsv(comp_path, ["class", "n", "fraction"], total)
    tables.append(str(comp_path))
    fig_comp = _plot_composition(fig_dir / "annotation_composition.png", total, title=title)
    figures.extend(fig_comp)
    panels["annotation_composition"] = {row["class"]: row["n"] for row in total}
    conclusions.append(_composition_sentence(total))
    doc.h2("Annotation composition")
    doc.p(_composition_sentence(total))
    if fig_comp:
        doc.image(_rel(Path(fig_comp[0]), outdir), "Footprints with no TF, one TF, or two or more TFs")
    doc.p(f"Composition table: `{_rel(comp_path, outdir)}`.")
    if n_cell_samples < 2:
        skipped.append({"panel": "annotation_composition_by_celltype", "reason": "no_celltypes"})
        return
    if not cell_pairs:
        skipped.append({"panel": "annotation_composition_by_celltype", "reason": "no_annotation"})
        return
    per = _write_composition_by_celltype(cell_pairs, fig_dir, tab_dir, outdir)
    tables.extend(per["tables"])
    figures.extend(per["figures"])
    panels["annotation_composition_by_celltype"] = {
        "n_celltypes": per["n_drawn"],
        "n_requested": n_cell_samples,
    }
    drawn = {label for label, _rel, _sentence in per["images"]}
    missing = [label for label in cell_labels if label not in drawn]
    sentence = per["sentence"]
    if missing:
        shown = ", ".join(missing[:8])
        extra = f" ({len(missing)} cell types)" if len(missing) > 8 else ""
        sentence += f" No annotation table for {shown}{extra}."
    conclusions.append(sentence)
    doc.p(sentence)
    if per["where"]:
        doc.p(per["where"])
    for label, rel, cell_sentence in per["images"]:
        doc.h3(label)
        doc.p(cell_sentence)
        doc.image(rel, f"{label}: footprints with no TF, one TF, or two or more TFs")


def _write_composition_by_celltype(labeled_rows: list[tuple[str, list[dict]]],
                                   fig_dir: Path, tab_dir: Path, outdir: Path) -> dict:
    table_rows: list[dict] = []
    figures: list[str] = []
    images: list[tuple[str, str, str]] = []
    used_slugs: dict[str, int] = {}
    for label, rows in labeled_rows:
        slug = _celltype_slug(label)
        n_used = used_slugs.get(slug, 0) + 1
        used_slugs[slug] = n_used
        if n_used > 1:
            slug = f"{slug}_{n_used}"
        for row in rows:
            table_rows.append({"cell_type": label, **row})
        drawn = _plot_composition(
            fig_dir / "annotation_composition" / f"{slug}.png", rows,
            title=f"{label}: how many TFs annotate each footprint",
        )
        figures += drawn
        if drawn:
            images.append((label, _rel(Path(drawn[0]), outdir), _composition_sentence(rows)))
    tables: list[str] = []
    if table_rows:
        path = tab_dir / "annotation_composition_by_celltype.tsv"
        _write_tsv(path, list(table_rows[0].keys()), table_rows)
        tables.append(str(path))
    n_drawn = len(images)
    sentence = (
        "The composition figure above is the total across cell types. "
        f"Each of the {n_drawn} cell types is also drawn separately "
        "(footprints with no TF, one TF, or two or more)."
    )
    where = ""
    if n_drawn:
        where = ("One figure per cell type: `figures/annotation_composition/<cell_type>.png`. "
                 "Per-cell table: `tables/annotation_composition_by_celltype.tsv`.")
    return {
        "tables": tables,
        "figures": figures,
        "images": images,
        "n_drawn": n_drawn,
        "sentence": sentence,
        "where": where,
    }


def _plot_composition(path: Path, rows: list[dict],
                      title: str = "How many TFs annotate each footprint") -> list[str]:
    plt, ink, _muted, grid = _style()
    labels = {"no_tf": "no TF", "one_tf": "1 TF", "two_or_more_tfs": "2+ TFs"}
    fig, ax = plt.subplots(figsize=(6.2, 3.8))
    names = [labels[row["class"]] for row in rows]
    vals = [row["n"] for row in rows]
    bars = ax.bar(names, vals, color=[_BAR, _ACCENT, "#009E73"])
    total = sum(vals) or 1
    for bar, n in zip(bars, vals):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height(),
                f"{n}\n{100.0 * n / total:.1f}%", ha="center", va="bottom", fontsize=9, color=ink)
    ax.set_ylabel("Footprints")
    ax.set_title(title)
    ax.set_ylim(0, max(vals + [1]) * 1.25)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _span_wants_log(values: list[float]) -> bool:
    """True when every value is positive and the largest is more than 20× the smallest."""
    if len(values) < 2 or any(value <= 0 for value in values):
        return False
    return max(values) / min(values) > 20


def _apply_scatter_scale(ax, axis: str, values: list[float], log: bool) -> None:
    """Log ticks when the span is wide. Linear ticks stay in plain numbers, without a shared offset."""
    from matplotlib.ticker import LogFormatterMathtext, LogLocator, NullFormatter, ScalarFormatter

    artist = ax.xaxis if axis == "x" else ax.yaxis
    if log:
        if axis == "x":
            ax.set_xscale("log")
        else:
            ax.set_yscale("log")
        artist.set_major_locator(LogLocator(base=10))
        artist.set_major_formatter(LogFormatterMathtext(base=10))
        artist.set_minor_formatter(NullFormatter())
        return
    fmt = ScalarFormatter(useOffset=False)
    fmt.set_scientific(max(abs(value) for value in values) >= 1e6)
    artist.set_major_formatter(fmt)


def _plot_tf_scatter(path: Path, rows: list[tuple], top_n: int) -> list[str]:
    plt, ink, _muted, grid = _style()
    plotted: list[tuple] = []
    for row in rows:
        strength = _float_or_none(row[3])
        count = _float_or_none(row[2])
        if strength is None or count is None:
            continue
        plotted.append((count, strength, row))
    fig, ax = plt.subplots(figsize=(7.2, 4.6))
    if not plotted:
        ax.set_title("TF count versus mean strength")
        _finish_axes(ax, ink, grid)
        fig.tight_layout()
        return _save(fig, path)
    xs = [count for count, _strength, _row in plotted]
    ys = [strength for _count, strength, _row in plotted]
    ax.scatter(xs, ys, s=22, color=_BAR, alpha=0.8, linewidths=0)
    log_x = _span_wants_log(xs)
    log_y = _span_wants_log(ys)
    _apply_scatter_scale(ax, "x", xs, log_x)
    _apply_scatter_scale(ax, "y", ys, log_y)
    for i, (_count, _strength, row) in enumerate(plotted[:top_n]):
        ax.annotate(
            str(row[1]), (xs[i], ys[i]),
            textcoords="offset points", xytext=(4, 6 if i % 2 == 0 else -10),
            fontsize=8, color=_ACCENT,
        )
    ax.set_xlabel("Footprints" + (" (log)" if log_x else ""))
    ax.set_ylabel("Mean strength" + (" (log)" if log_y else ""))
    ax.set_title(f"TF count versus mean strength (top {top_n} labeled)")
    _finish_axes(ax, ink, grid)
    if log_x or log_y:
        ax.grid(True, which="major", axis="both", color=grid, linewidth=0.6)
    fig.tight_layout()
    return _save(fig, path)


_BASE_COLOR = {"A": "#2E9B4A", "C": "#3B6FB6", "G": "#E3A008", "T": "#D23B3B"}


def _parse_meme_pfms(path: Path) -> list[dict]:
    """JASPAR/MEME letter-probability matrices. One record per MOTIF block."""
    records: list[dict] = []
    accession = ""
    name = ""
    nsites = 1
    rows: list[list[float]] = []
    inside = False

    def flush() -> None:
        nonlocal rows
        if accession and rows:
            records.append({
                "accession": accession,
                "name": name or accession,
                "nsites": nsites,
                "pfm": rows,
            })
        rows = []

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("MOTIF "):
            flush()
            parts = line.split()
            accession = parts[1] if len(parts) > 1 else ""
            name = parts[2] if len(parts) > 2 else accession
            nsites = 1
            inside = True
            continue
        if not inside:
            continue
        if line.startswith("letter-probability") and "nsites=" in line:
            try:
                nsites = int(line.split("nsites=", 1)[1].split()[0])
            except (IndexError, ValueError):
                nsites = 1
            continue
        if line.startswith("URL") or line.startswith("MOTIF "):
            continue
        bits = line.split()
        if len(bits) >= 4 and bits[0][:1].isdigit():
            try:
                rows.append([float(bits[0]), float(bits[1]), float(bits[2]), float(bits[3])])
            except ValueError:
                continue
    flush()
    return records


def _choose_pfm(records: list[dict], motif: str, width: float) -> dict | None:
    """Exact TF name, then the matrix whose length is closest to the plotted sites."""
    key = motif.casefold()
    exact = [rec for rec in records if str(rec["name"]).casefold() == key]
    pool = exact or [rec for rec in records if str(rec["name"]).casefold().endswith("::" + key)]
    if not pool:
        return None
    if width:
        pool.sort(key=lambda rec: (abs(len(rec["pfm"]) - float(width)), -int(rec["nsites"])))
    else:
        pool.sort(key=lambda rec: -int(rec["nsites"]))
    return pool[0]


def _motif_panels_from_profile(profile: Path, stats: Path | None, records: list[dict]) -> list[dict]:
    widths: dict[str, tuple[float, int]] = {}
    if stats is not None and stats.is_file():
        with stats.open(encoding="utf-8") as fh:
            header = fh.readline().rstrip("\n").split("\t")
            if "motif" in header:
                i_motif = header.index("motif")
                i_width = header.index("median_width") if "median_width" in header else (
                    header.index("median_motif_width") if "median_motif_width" in header else -1
                )
                i_n = header.index("n_plotted") if "n_plotted" in header else (
                    header.index("n_sites") if "n_sites" in header else -1
                )
                for line in fh:
                    parts = line.rstrip("\n").split("\t")
                    if not parts or not parts[0]:
                        continue
                    width = float(parts[i_width]) if i_width >= 0 else 0.0
                    n_sites = int(float(parts[i_n])) if i_n >= 0 else 0
                    widths[parts[i_motif]] = (width, n_sites)
    grouped: dict[str, list[tuple[int, int, float, float]]] = defaultdict(list)
    with profile.open(encoding="utf-8") as fh:
        fh.readline()
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 6:
                continue
            grouped[parts[0]].append((
                int(float(parts[1])), int(float(parts[2])), float(parts[4]), float(parts[5]),
            ))
    order = list(widths) or list(grouped)
    for motif in grouped:
        if motif not in order:
            order.append(motif)
    panels = []
    for motif in order:
        rows = sorted(grouped.get(motif, []))
        width, n_from_stats = widths.get(motif, (0.0, 0))
        n_sites = rows[0][1] if rows else n_from_stats
        chosen = _choose_pfm(records, motif, width)
        panels.append({
            "motif": motif,
            "n": n_sites,
            "offsets": [row[0] for row in rows],
            "plus": [row[2] for row in rows],
            "minus": [row[3] for row in rows],
            "median_width": width or (len(chosen["pfm"]) if chosen else 0),
            "pfm": chosen["pfm"] if chosen else [],
            "nsites": chosen["nsites"] if chosen else 0,
            "accession": chosen["accession"] if chosen else "",
        })
    return panels


def _logo_letter(ax, x: float, y: float, width: float, height: float, char: str, color: str) -> None:
    if height <= 0 or width <= 0:
        return
    from matplotlib.font_manager import FontProperties
    from matplotlib.patches import PathPatch
    from matplotlib.textpath import TextPath
    from matplotlib.transforms import Affine2D

    path = TextPath((0, 0), char, size=1, prop=FontProperties(family="DejaVu Sans", weight="bold"))
    verts = path.vertices
    x0, y0 = verts.min(axis=0)
    x1, y1 = verts.max(axis=0)
    if x1 <= x0 or y1 <= y0:
        return
    trans = (
        Affine2D()
        .translate(-x0, -y0)
        .scale(width / (x1 - x0), height / (y1 - y0))
        .translate(x, y)
        + ax.transData
    )
    ax.add_patch(PathPatch(path, facecolor=color, edgecolor="none", lw=0, transform=trans, clip_on=True))


def _logo_stack(panel: dict) -> list[list[tuple[str, float]]]:
    """Per-position letters as (base, bits), shortest first, sharing the signal x-axis."""
    pfm = panel.get("pfm") or []
    nsites = max(int(panel.get("nsites") or 1), 1)
    correction = 3 / (2 * math.log(2) * nsites)
    columns: list[list[tuple[str, float]]] = []
    for row in pfm:
        entropy = 0.0
        for prob in row:
            if prob > 0:
                entropy -= prob * math.log(prob, 2)
        information = max(0.0, 2 - (entropy + correction))
        letters = []
        for base, prob in sorted(zip("ACGT", row), key=lambda item: item[1]):
            height = prob * information
            if height >= 0.05:
                letters.append((base, height))
        columns.append(letters)
    return columns


def _draw_sequence_logo(ax, panel: dict, *, y_base: float, y_span: float) -> None:
    """Logo in the signal axes: one base per bp, stacked under the motif center."""
    columns = _logo_stack(panel)
    if not columns or y_span <= 0:
        return
    half = len(columns) / 2.0
    scale = y_span / 2.05
    for i, letters in enumerate(columns):
        y = y_base
        for base, height_bits in letters:
            height = height_bits * scale
            _logo_letter(ax, -half + i + 0.04, y, 0.92, height, base, _BASE_COLOR[base])
            y += height


def _plot_motif_strand(path: Path, panels: list[dict], *, title: str, ylabel: str) -> list[str]:
    """Motif-centered Tn5 means. The JASPAR logo sits on the same x-axis, under the motif."""
    plt, ink, _muted, _grid = _style()
    n = max(1, len(panels))
    fig, axes = plt.subplots(1, n, figsize=(6.4 * n, 4.15), squeeze=False)
    handles = None
    for ax, panel in zip(axes[0], panels):
        heading = f"{panel['motif']}  (n={panel['n']})"
        if panel.get("accession"):
            heading = f"{heading}\n{panel['accession']}"
        ax.set_title(heading, color=ink, fontsize=11)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.tick_params(colors=ink)
        ax.set_xlabel("Distance from motif center (bp)")
        if not (panel["n"] and panel["offsets"]):
            ax.text(0.5, 0.5, "no sites", transform=ax.transAxes, ha="center", va="center", color="#6C757D")
            continue
        half = float(panel["median_width"]) / 2.0 if panel.get("median_width") else (
            len(panel.get("pfm") or []) / 2.0
        )
        line_p, = ax.plot(panel["offsets"], panel["plus"], color=_BAR, lw=1.15, zorder=2)
        line_m, = ax.plot(panel["offsets"], panel["minus"], color=_ACCENT, lw=1.15, zorder=2)
        merged = [p + m for p, m in zip(panel["plus"], panel["minus"])]
        line_k, = ax.plot(panel["offsets"], merged, color=ink, lw=1.3, zorder=3)
        lo, hi = min(panel["offsets"]), max(panel["offsets"])
        ax.set_xlim(lo, hi)
        peak = max(merged + panel["plus"] + panel["minus"] + [0.0])
        logo_span = max(peak * 0.62, 1e-3)
        ax.set_ylim(-logo_span, peak * 1.08)
        y0, y1 = ax.get_ylim()
        zero = (0.0 - y0) / (y1 - y0) if y1 > y0 else 0.0
        ax.set_yticks([tick for tick in ax.get_yticks() if tick >= -1e-9])
        band = None
        if half:
            band = ax.axvspan(-half, half, ymin=zero, ymax=1, color=_ACCENT, alpha=0.14, lw=0, zorder=0)
        ax.plot([0, 0], [0, peak * 1.08], color=ink, lw=0.6, zorder=1)
        ax.axhline(0, color=ink, lw=0.8, zorder=4)
        _draw_sequence_logo(ax, panel, y_base=-logo_span, y_span=logo_span * 0.92)
        if handles is None:
            handles = (band, line_p, line_m, line_k) if band is not None else (line_p, line_m, line_k)
    axes[0, 0].set_ylabel(ylabel)
    if handles:
        if len(handles) == 4:
            legend_items = list(handles)
            legend_labels = ["motif", "+ strand cuts", "− strand cuts", "merged"]
        else:
            legend_items = list(handles)
            legend_labels = ["+ strand cuts", "− strand cuts", "merged"]
        fig.legend(
            legend_items, legend_labels,
            loc="upper center", ncol=4, frameon=False, bbox_to_anchor=(0.5, 0.98),
        )
    fig.suptitle(title, fontsize=12, color=ink, y=1.02)
    fig.tight_layout(rect=(0, 0, 1, 0.90))
    return _save(fig, path)


def _append_motif_strand(req: SummaryRequest, tab_dir: Path, fig_dir: Path,
                         tables: list[str], figures: list[str], panels: dict,
                         conclusions: list[str], skipped: list[dict], errors: list[str],
                         doc, outdir: Path, ylabel: str) -> None:
    """Motif-centered strand signal plus the JASPAR logo when a profile TSV is available."""
    if req.motif_signal_tsv is None:
        return
    run_dir = Path(req.run_dir)
    meme = _resolve_motif_db(req, run_dir)
    profile = Path(req.motif_signal_tsv)
    if not profile.is_file():
        skipped.append({"panel": "motif_strand_mean_signal", "reason": "motif_signal_missing"})
        errors.append("motif signal TSV is missing")
        return
    if meme is None:
        skipped.append({"panel": "motif_strand_mean_signal", "reason": "motif_db_missing"})
        return
    try:
        records = _parse_meme_pfms(meme)
        drawn = _motif_panels_from_profile(profile, req.motif_signal_stats, records)
    except (OSError, ValueError) as exc:
        skipped.append({"panel": "motif_strand_mean_signal", "reason": "motif_signal_missing"})
        errors.append(f"motif signal panel failed: {exc}")
        return
    if not drawn:
        skipped.append({"panel": "motif_strand_mean_signal", "reason": "motif_signal_missing"})
        return
    fig = _plot_motif_strand(
        fig_dir / "motif_strand_mean_signal.png", drawn,
        title="Motif-centered Tn5 insertions, oriented by motif strand",
        ylabel=ylabel,
    )
    figures.extend(fig)
    accessions = [panel["accession"] for panel in drawn if panel.get("accession")]
    panels["motif_strand_mean_signal"] = {
        "motifs": [panel["motif"] for panel in drawn],
        "accessions": accessions,
        "n": [panel["n"] for panel in drawn],
    }
    named = ", ".join(f"{panel['motif']} {panel['accession']}".strip() for panel in drawn)
    sentence = (
        f"Drew the strand-oriented mean signal, aligned at the motif center, for {len(drawn)} motifs ({named}). "
        "The JASPAR sequence logo shares the x-axis with the signal and is drawn in the motif interval below y=0, with 5' on the left."
    )
    conclusions.append(sentence)
    doc.h2("Motif strand-oriented mean signal")
    doc.p(sentence)
    if fig:
        doc.image(_rel(Path(fig[0]), outdir), "Tn5 insertions aligned at the motif center, with the JASPAR sequence logo below")
    doc.p(f"Profile table: `{_rel(profile, outdir)}`.")


_STRAND_PROFILE_STEMS = (
    ("footprint_annotated_motif_strand_mean", "footprint"),
    ("motif_with_footprint_strand_mean", "motif"),
)
_STRAND_PLUS = "#3C78A8"
_STRAND_MINUS = "#E07A3D"
_STRAND_BAND = "#F4D7B0"


def _plot_strand_triplet(path: Path, panels: list[dict], *, title: str, xlabel: str,
                         band_label: str) -> list[str]:
    """Three motif panels, footprint-centered, without a sequence logo."""
    plt, ink, _muted, _grid = _style()
    n = max(1, len(panels))
    fig, axes = plt.subplots(1, n, figsize=(3.6 * n, 3.75), squeeze=False)
    handles = None
    for ax, panel in zip(axes[0], panels):
        ax.set_title(f"{panel['motif']}  (n={panel['n']})", fontsize=11, color=ink)
        ax.tick_params(labelsize=8, colors=ink)
        ax.set_xlabel(xlabel)
        for spine in ax.spines.values():
            spine.set_color(ink)
        if not (panel["n"] and panel["offsets"]):
            ax.text(0.5, 0.5, "no sites", transform=ax.transAxes, ha="center", va="center", color="#6C757D")
            continue
        half = float(panel["median_width"]) / 2.0 if panel.get("median_width") else 0.0
        band = ax.axvspan(-half, half, color=_STRAND_BAND, lw=0, zorder=0) if half else None
        line_p, = ax.plot(panel["offsets"], panel["plus"], color=_STRAND_PLUS, lw=1.15, zorder=2)
        line_m, = ax.plot(panel["offsets"], panel["minus"], color=_STRAND_MINUS, lw=1.15, zorder=2)
        merged = [p + m for p, m in zip(panel["plus"], panel["minus"])]
        line_k, = ax.plot(panel["offsets"], merged, color=ink, lw=1.3, zorder=3)
        ax.axvline(0, color="0.35", lw=0.6, zorder=1)
        lo, hi = min(panel["offsets"]), max(panel["offsets"])
        ax.set_xlim(lo, hi)
        if handles is None and band is not None:
            handles = (band, line_p, line_m, line_k)
    axes[0, 0].set_ylabel("Tn5 insertions per site")
    if handles is not None:
        fig.legend(
            handles, [band_label, "+ strand cuts", "− strand cuts", "merged"],
            loc="upper center", ncol=4, frameon=False, bbox_to_anchor=(0.5, 0.98),
        )
    fig.suptitle(title, fontsize=12, color=ink, y=1.02)
    fig.tight_layout(rect=(0, 0, 1, 0.90))
    return _save(fig, path)


def _strand_profile_jobs(req: SummaryRequest, tab_dir: Path) -> list[tuple[str, Path, Path | None, str]]:
    """(kind, profile, stats, cell_type). cell_type is empty for the run-level figure."""
    jobs: list[tuple[str, Path, Path | None, str]] = []
    seen: set[str] = set()

    def add(kind: str, profile: Path, cell: str) -> None:
        key = os.path.normpath(str(profile))
        if key in seen or not profile.is_file():
            return
        seen.add(key)
        stats = profile.with_name(profile.name.replace(".tsv", ".stats.tsv"))
        jobs.append((kind, profile, stats if stats.is_file() else None, cell))

    explicit = (
        ("footprint", req.footprint_annotated_motif_tsv),
        ("motif", req.motif_with_footprint_tsv),
    )
    for kind, path in explicit:
        if path is not None:
            add(kind, Path(path), "")
    roots = [tab_dir]
    alt = Path(req.run_dir) / "results_summary" / "tables"
    if os.path.normpath(str(alt)) != os.path.normpath(str(tab_dir)):
        roots.append(alt)
    for root in roots:
        if not root.is_dir():
            continue
        for stem, kind in _STRAND_PROFILE_STEMS:
            add(kind, root / f"{stem}.tsv", "")
        by_cell = root / "by_celltype"
        if not by_cell.is_dir():
            continue
        for cell_dir in sorted(path for path in by_cell.iterdir() if path.is_dir()):
            for stem, kind in _STRAND_PROFILE_STEMS:
                add(kind, cell_dir / f"{stem}.tsv", cell_dir.name)
    return jobs


def _append_saved_strand_figures(
    req: SummaryRequest, tab_dir: Path, fig_dir: Path, tables: list[str], figures: list[str],
    panels: dict, conclusions: list[str], doc, outdir: Path,
) -> None:
    """Redraw annotated-footprint and motif-overlap strand figures from saved profiles.

    The line chart is the same plotter the standalone script calls, so a profile
    table produced earlier comes out as the same figure inside this container run.
    """
    jobs = _strand_profile_jobs(req, tab_dir)
    if not jobs:
        return
    run_dir = Path(req.run_dir)
    records: list[dict] = []
    meme = _resolve_motif_db(req, run_dir)
    if meme is not None:
        try:
            records = _parse_meme_pfms(meme)
        except (OSError, ValueError):
            records = []
    drawn_names: list[str] = []
    for kind, profile, stats, cell in jobs:
        try:
            panels_drawn = _motif_panels_from_profile(profile, stats, records if kind == "motif" else [])
        except (OSError, ValueError):
            continue
        if not panels_drawn:
            continue
        stem = profile.name[:-4] if profile.name.endswith(".tsv") else profile.stem
        dest_dir = fig_dir / "by_celltype" / cell if cell else fig_dir
        who = f"{cell} " if cell else ""
        if kind == "footprint":
            title = f"{who}footprints annotated as the motif, oriented by motif strand"
            fig = _plot_strand_triplet(
                dest_dir / f"{stem}.png", panels_drawn, title=title,
                xlabel="Distance from footprint center (bp)", band_label="footprint",
            )
        else:
            title = f"{who}motifs that overlap a footprint, oriented by motif strand"
            fig = _plot_motif_strand(
                dest_dir / f"{stem}.png", panels_drawn, title=title,
                ylabel="Tn5 insertions per site",
            )
        figures.extend(fig)
        if os.path.normpath(str(profile.parent)) == os.path.normpath(str(tab_dir)) or str(profile).startswith(str(tab_dir)):
            tables.append(str(profile))
            if stats is not None:
                tables.append(str(stats))
        drawn_names.append(f"{cell}/{stem}" if cell else stem)
    if not drawn_names:
        return
    panels["motif_strand_site_sets"] = {"figures": drawn_names}
    sentence = (
        "The two strand-oriented mean signals, annotated footprints and motifs that overlap a footprint, "
        f"were redrawn from the existing profile tables as {len(drawn_names)} figures, using the same tables as the plots."
    )
    conclusions.append(sentence)
    doc.h2("Strand signal of annotated footprints and overlapping motifs")
    doc.p(sentence)


_CONTRAST_WITH = "with_footprint"
_CONTRAST_WITHOUT = "without_footprint"


def _motif_contrast_panels_from_profile(
    profile: Path, stats: Path | None, records: list[dict],
) -> list[dict]:
    """Build one panel dict per motif: merged curves for with vs without footprint overlap."""
    meta: dict[str, dict[str, tuple[float, int]]] = defaultdict(dict)
    if stats is not None and stats.is_file():
        with stats.open(encoding="utf-8") as fh:
            header = fh.readline().rstrip("\n").split("\t")
            if "motif" in header and "group" in header:
                i_motif = header.index("motif")
                i_group = header.index("group")
                i_width = header.index("median_motif_width") if "median_motif_width" in header else (
                    header.index("median_width") if "median_width" in header else -1
                )
                i_n = header.index("n_plotted") if "n_plotted" in header else (
                    header.index("n_sites") if "n_sites" in header else -1
                )
                for line in fh:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) <= max(i_motif, i_group):
                        continue
                    width = float(parts[i_width]) if i_width >= 0 else 0.0
                    n_sites = int(float(parts[i_n])) if i_n >= 0 else 0
                    meta[parts[i_motif]][parts[i_group]] = (width, n_sites)
    curves: dict[str, dict[str, dict[int, float]]] = defaultdict(lambda: defaultdict(dict))
    motif_order: list[str] = []
    with profile.open(encoding="utf-8") as fh:
        header = fh.readline().rstrip("\n").split("\t")
        has_group = "group" in header
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if has_group and len(parts) >= 7:
                motif, group, offset, _n, merged = parts[0], parts[1], int(float(parts[2])), parts[3], float(parts[4])
            elif len(parts) >= 6:
                motif, group, offset, _n, merged = parts[0], _CONTRAST_WITH, int(float(parts[1])), parts[2], float(parts[3])
            else:
                continue
            if motif not in motif_order:
                motif_order.append(motif)
            curves[motif][group][offset] = merged
    panels: list[dict] = []
    for motif in motif_order:
        with_curve = curves[motif].get(_CONTRAST_WITH, {})
        without_curve = curves[motif].get(_CONTRAST_WITHOUT, {})
        if not with_curve and not without_curve:
            continue
        offsets = sorted(set(with_curve) | set(without_curve))
        width = meta.get(motif, {}).get(_CONTRAST_WITH, (0.0, 0))[0]
        if not width:
            width = meta.get(motif, {}).get(_CONTRAST_WITHOUT, (0.0, 0))[0]
        with_n = meta.get(motif, {}).get(_CONTRAST_WITH, (0, 0))[1]
        without_n = meta.get(motif, {}).get(_CONTRAST_WITHOUT, (0, 0))[1]
        if not with_n and with_curve:
            with_n = 1
        if not without_n and without_curve:
            without_n = 1
        chosen = _choose_pfm(records, motif, width)
        panels.append({
            "motif": motif,
            "offsets": offsets,
            "with_merged": [with_curve.get(off, 0.0) for off in offsets],
            "without_merged": [without_curve.get(off, 0.0) for off in offsets],
            "with_n": with_n,
            "without_n": without_n,
            "median_width": width or (len(chosen["pfm"]) if chosen else 0),
            "pfm": chosen["pfm"] if chosen else [],
            "nsites": chosen["nsites"] if chosen else 0,
            "accession": chosen["accession"] if chosen else "",
        })
    return panels


def _plot_motif_footprint_contrast(
    path: Path, panels: list[dict], *, title: str, xlabel: str = "Distance from motif center (bp)",
) -> list[str]:
    """Motif-centered merged Tn5: FIMO hits with vs without any footprint overlap."""
    plt, ink, _muted, _grid = _style()
    n = max(1, len(panels))
    fig, axes = plt.subplots(1, n, figsize=(6.4 * n, 4.15), squeeze=False)
    for ax, panel in zip(axes[0], panels):
        heading = panel["motif"]
        if panel.get("accession"):
            heading = f"{heading}\n{panel['accession']}"
        ax.set_title(heading, color=ink, fontsize=11)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        xs = panel["offsets"]
        y_with = panel["with_merged"]
        y_without = panel["without_merged"]
        if not xs:
            ax.text(0.5, 0.5, "no sites", transform=ax.transAxes, ha="center", va="center", color="#6C757D")
            continue
        half = float(panel["median_width"]) / 2.0 if panel.get("median_width") else 0.0
        peak = max(y_with + y_without + [0.0])
        logo_span = max(peak * 0.62, 1e-3)
        lo, hi = min(xs), max(xs)
        ax.set_xlim(lo, hi)
        ax.set_ylim(-logo_span, peak * 1.08)
        y0, y1 = ax.get_ylim()
        zero = (0.0 - y0) / (y1 - y0) if y1 > y0 else 0.0
        if half:
            ax.axvspan(-half, half, ymin=zero, ymax=1, color=_ACCENT, alpha=0.14, lw=0, zorder=0)
        line_w, = ax.plot(xs, y_with, color=_BAR, lw=1.35, zorder=3,
                            label=f"with footprint (n={panel['with_n']})")
        line_o, = ax.plot(xs, y_without, color=_ACCENT, lw=1.35, zorder=3,
                          label=f"without footprint (n={panel['without_n']})")
        ax.axhline(0, color=ink, lw=0.8, zorder=4)
        ax.plot([0, 0], [0, peak * 1.08], color=ink, lw=0.6, zorder=1)
        logo_panel = {
            "pfm": panel.get("pfm") or [],
            "nsites": panel.get("nsites") or 0,
        }
        _draw_sequence_logo(ax, logo_panel, y_base=-logo_span, y_span=logo_span * 0.92)
        ax.set_xlabel(xlabel)
        ax.legend(handles=[line_w, line_o], frameon=False, fontsize=8, loc="upper right")
    axes[0, 0].set_ylabel("Tn5 insertions per site (merged)")
    fig.suptitle(title, fontsize=12, color=ink, y=1.02)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    return _save(fig, path)


def _contrast_profile_jobs(req: SummaryRequest, tab_dir: Path) -> list[tuple[Path, Path | None, str]]:
    """(profile, stats, cell_label). cell_label is parsed from the filename when present."""
    jobs: list[tuple[Path, Path | None, str]] = []
    seen: set[str] = set()

    def add(profile: Path) -> None:
        key = os.path.normpath(str(profile))
        if key in seen or not profile.is_file():
            return
        seen.add(key)
        stats_path: Path | None = None
        if (
            req.motif_footprint_contrast_stats is not None
            and req.motif_footprint_contrast_tsv is not None
            and os.path.normpath(str(profile)) == os.path.normpath(str(req.motif_footprint_contrast_tsv))
        ):
            candidate = Path(req.motif_footprint_contrast_stats)
            if candidate.is_file():
                stats_path = candidate
        if stats_path is None:
            auto = profile.with_name(profile.name.replace(".tsv", ".stats.tsv"))
            if auto.is_file():
                stats_path = auto
        stem = profile.stem
        prefix = "motif_footprint_contrast_"
        cell = stem[len(prefix):] if stem.startswith(prefix) and stem != prefix.rstrip("_") else ""
        if stem == "motif_footprint_contrast":
            cell = ""
        jobs.append((profile, stats_path, cell))

    if req.motif_footprint_contrast_tsv is not None:
        add(Path(req.motif_footprint_contrast_tsv))
    roots = [tab_dir]
    alt = Path(req.run_dir) / "results_summary" / "tables"
    if os.path.normpath(str(alt)) != os.path.normpath(str(tab_dir)):
        roots.append(alt)
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("motif_footprint_contrast*.tsv")):
            if ".stats." in path.name:
                continue
            add(path)
    return jobs


def _append_motif_footprint_contrast(
    req: SummaryRequest, tab_dir: Path, fig_dir: Path, tables: list[str], figures: list[str],
    panels: dict, conclusions: list[str], skipped: list[dict], errors: list[str],
    doc, outdir: Path,
) -> None:
    jobs = _contrast_profile_jobs(req, tab_dir)
    if not jobs:
        return
    run_dir = Path(req.run_dir)
    meme = _resolve_motif_db(req, run_dir)
    if meme is None:
        skipped.append({"panel": "motif_footprint_contrast", "reason": "motif_db_missing"})
        return
    try:
        records = _parse_meme_pfms(meme)
    except (OSError, ValueError) as exc:
        skipped.append({"panel": "motif_footprint_contrast", "reason": "motif_db_missing"})
        errors.append(f"motif footprint contrast failed: {exc}")
        return
    drawn: list[str] = []
    for profile, stats, cell in jobs:
        try:
            contrast_panels = _motif_contrast_panels_from_profile(profile, stats, records)
        except (OSError, ValueError):
            continue
        if not contrast_panels:
            continue
        stem = profile.stem
        out_png = fig_dir / f"{stem}.png"
        who = f"{cell} " if cell else ""
        title = (
            f"{who}motif-centered Tn5: FIMO hit with vs without footprint overlap"
        )
        fig = _plot_motif_footprint_contrast(out_png, contrast_panels, title=title)
        figures.extend(fig)
        if str(profile.parent) == str(tab_dir) or str(profile).startswith(str(tab_dir)):
            tables.append(str(profile))
            if stats is not None:
                tables.append(str(stats))
        drawn.append(stem)
    if not drawn:
        skipped.append({"panel": "motif_footprint_contrast", "reason": "contrast_profile_missing"})
        return
    panels["motif_footprint_contrast"] = {"figures": drawn}
    sentence = (
        "Compared motif-centered merged Tn5 signal for FIMO hits that overlap at least one footprint "
        f"against hits with no footprint overlap ({', '.join(drawn)})."
    )
    conclusions.append(sentence)
    doc.h2("Motif signal with vs without footprint overlap")
    doc.p(sentence)
    if figures:
        last = fig_dir / f"{drawn[-1]}.png"
        if last.is_file():
            doc.image(_rel(last, outdir), "FIMO motif hits with and without footprint overlap")


def _plot_aggregate(path: Path, rows: list[tuple[int, float]], median_width, ylabel: str,
                    title: str = "Mean signal across footprints") -> list[str]:
    plt, ink, _muted, grid = _style()
    fig, ax = plt.subplots(figsize=(7.6, 3.8))
    xs = [off for off, _val in rows]
    ys = [val for _off, val in rows]
    if median_width:
        half = float(median_width) / 2.0
        ax.axvspan(-half, half, color=_ACCENT, alpha=0.22, label="median footprint width", zorder=0)
    ax.plot(xs, ys, color=_BAR, linewidth=1.2, label=ylabel, zorder=2)
    ax.axvline(0, color=ink, linewidth=0.6)
    ax.set_xlabel("Distance from footprint center (bp)")
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.legend(frameon=False)
    _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _scan_event_signal(kind: str, assay_norm: str, bam: Path, intervals: list[Interval],
                       pairs: list[tuple[Interval, tuple[int, int]]], flank: int,
                       ) -> tuple[list[tuple[int, float]], list[list[tuple[int, int]]], str | None]:
    """Count the assay event: 5' ends, or C→T/G→A conversions on a raw deaminase BAM."""
    if kind == "deaminase-edits" and assay_norm != "PSEUDOCUTSITE":
        return _edit_signal_pass(bam, intervals, pairs, flank)
    return _atac_signal_pass(bam, intervals, pairs, flank)


def _atac_signal_pass(bam: Path, intervals: list[Interval],
                      pairs: list[tuple[Interval, tuple[int, int]]], flank: int,
                      ) -> tuple[list[tuple[int, float]], list[list[tuple[int, int]]], str | None]:
    """One pass over primary alignments. Counts 5' ends.

    On a cut-centred ATAC BAM those ends are Tn5 insertions. On DNase they are
    the cut sites (no Tn5 shift). On a pseudo-cutsite BAM they are the
    deaminase conversions the prep stage wrote as 1 bp records.
    """
    centers: dict[str, list[int]] = defaultdict(list)
    for iv in intervals:
        centers[iv.chrom].append((iv.start + iv.end) // 2)
    for chrom in centers:
        centers[chrom].sort()
    acc = [0] * (2 * flank + 1)
    buckets: list[dict[int, int]] = [{} for _ in pairs]
    targets = [
        (iv.chrom, window[0], window[1], bucket)
        for (iv, window), bucket in zip(pairs, buckets)
    ]
    try:
        n_reads = _accumulate_cuts(bam, centers, flank, acc, targets)
    except (OSError, ValueError, RuntimeError) as exc:
        return [], [], f"signal scan failed: {exc}"
    if n_reads < 0:
        return [], [], "samtools/pysam produced no alignments"
    n = max(len(intervals), 1)
    aggregate = [(i - flank, acc[i] / n) for i in range(len(acc))]
    top_rows = [
        [(pos, bucket.get(pos, 0)) for pos in range(window[0], window[1])]
        for (_iv, window), bucket in zip(pairs, buckets)
    ]
    return aggregate, top_rows, None


def _accumulate_cuts(bam: Path, centers: dict[str, list[int]], flank: int, acc: list[int],
                     targets: list[tuple[str, int, int, dict[int, int]]]) -> int:
    try:
        import pysam
    except ImportError:
        pysam = None
    n_reads = 0
    if pysam is not None:
        handle = pysam.AlignmentFile(str(bam), "rb")
        try:
            for rec in handle.fetch():
                if rec.is_unmapped or rec.is_secondary or rec.is_supplementary or rec.is_qcfail:
                    continue
                if rec.reference_start is None or rec.reference_end is None:
                    continue
                cut = (rec.reference_end - 1) if rec.is_reverse else rec.reference_start
                _add_cut(rec.reference_name, cut, centers, flank, acc, targets)
                n_reads += 1
        finally:
            handle.close()
        return n_reads
    proc = subprocess.Popen(
        ["samtools", "view", "-F", "2820", str(bam)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        try:
            flag = int(parts[1])
            pos0 = int(parts[3]) - 1
        except ValueError:
            continue
        span = _ref_span(parts[5])
        cut = pos0 + span - 1 if flag & 16 else pos0
        _add_cut(parts[2], cut, centers, flank, acc, targets)
        n_reads += 1
    err = proc.stderr.read() if proc.stderr is not None else ""
    code = proc.wait()
    if code != 0:
        raise OSError(err.strip() or f"samtools view exited {code}")
    return n_reads


def _add_cut(chrom: str, cut: int, centers: dict[str, list[int]], flank: int, acc: list[int],
             targets: list[tuple[str, int, int, dict[int, int]]]) -> None:
    if cut < 0:
        return
    owned = centers.get(chrom)
    if owned:
        lo = bisect.bisect_left(owned, cut - flank)
        hi = bisect.bisect_right(owned, cut + flank)
        for center in owned[lo:hi]:
            rel = cut - center
            if -flank <= rel <= flank:
                acc[rel + flank] += 1
    for name, start, end, bucket in targets:
        if chrom == name and start <= cut < end:
            bucket[cut] = bucket.get(cut, 0) + 1


def _edit_signal_pass(bam: Path, intervals: list[Interval],
                      pairs: list[tuple[Interval, tuple[int, int]]], flank: int,
                      ) -> tuple[list[tuple[int, float]], list[list[tuple[int, int]]], str | None]:
    """One pass over primary alignments. Counts C→T and G→A conversions."""
    centers: dict[str, list[int]] = defaultdict(list)
    for iv in intervals:
        centers[iv.chrom].append((iv.start + iv.end) // 2)
    for chrom in centers:
        centers[chrom].sort()
    acc = [0] * (2 * flank + 1)
    buckets: list[dict[int, int]] = [{} for _ in pairs]
    targets = [
        (iv.chrom, window[0], window[1], bucket)
        for (iv, window), bucket in zip(pairs, buckets)
    ]
    try:
        n_reads, n_md = _accumulate_edits(bam, centers, flank, acc, targets)
    except (OSError, ValueError, RuntimeError) as exc:
        return [], [], f"signal scan failed: {exc}"
    if n_reads < 0:
        return [], [], "samtools/pysam produced no alignments"
    if n_reads > 0 and n_md == 0:
        return [], [], "deaminase conversions need MD tags on the BAM (samtools calmd)"
    n = max(len(intervals), 1)
    aggregate = [(i - flank, acc[i] / n) for i in range(len(acc))]
    top_rows = [
        [(pos, bucket.get(pos, 0)) for pos in range(window[0], window[1])]
        for (_iv, window), bucket in zip(pairs, buckets)
    ]
    return aggregate, top_rows, None


def _edit_windows(bam: Path, windows: list[tuple[str, int, int]],
                  ) -> tuple[list[list[tuple[int, int]]], str | None]:
    """C→T/G→A conversions inside each window. One fetch per chromosome."""
    if not windows:
        return [], None
    grouped: dict[str, list[int]] = defaultdict(list)
    for index, (chrom, _start, _end) in enumerate(windows):
        grouped[chrom].append(index)
    buckets: list[dict[int, int]] = [{} for _ in windows]

    def _take(chrom: str, sites: list[int]) -> None:
        indexes = grouped.get(chrom) or []
        for site in sites:
            for index in indexes:
                w_start, w_end = windows[index][1], windows[index][2]
                if w_start <= site < w_end:
                    buckets[index][site] = buckets[index].get(site, 0) + 1

    try:
        import pysam
    except ImportError:
        pysam = None
    n_reads = 0
    n_md = 0
    try:
        if pysam is not None:
            handle = pysam.AlignmentFile(str(bam), "rb")
            try:
                for chrom, indexes in grouped.items():
                    start0 = min(windows[i][1] for i in indexes)
                    end0 = max(windows[i][2] for i in indexes)
                    for rec in handle.fetch(chrom, max(0, start0), end0):
                        if rec.is_unmapped or rec.is_secondary or rec.is_supplementary or rec.is_qcfail:
                            continue
                        n_reads += 1
                        sites = _read_conversions_pysam(rec)
                        if sites is None:
                            continue
                        n_md += 1
                        _take(rec.reference_name or chrom, sites)
            finally:
                handle.close()
        else:
            regions = []
            for chrom, indexes in grouped.items():
                start0 = min(windows[i][1] for i in indexes)
                end0 = max(windows[i][2] for i in indexes)
                regions.append(f"{chrom}:{start0 + 1}-{end0}")
            proc = subprocess.run(
                ["samtools", "view", "-F", "2820", str(bam), *regions],
                capture_output=True, text=True, timeout=180, check=False,
            )
            if proc.returncode != 0:
                return [], (proc.stderr or proc.stdout or "samtools view failed")
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 10 or parts[2] not in grouped:
                    continue
                n_reads += 1
                sites = _read_conversions_sam(parts)
                if sites is None:
                    continue
                n_md += 1
                _take(parts[2], sites)
    except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
        return [], str(exc)
    if n_reads > 0 and n_md == 0:
        return [], "deaminase conversions need MD tags on the BAM (samtools calmd)"
    series = [
        [(pos, buckets[index].get(pos, 0)) for pos in range(start0, end0)]
        for index, (_chrom, start0, end0) in enumerate(windows)
    ]
    return series, None


def _accumulate_edits(bam: Path, centers: dict[str, list[int]], flank: int, acc: list[int],
                      targets: list[tuple[str, int, int, dict[int, int]]]) -> tuple[int, int]:
    """Return ``(n_primary_reads, n_reads_with_reference)``."""
    try:
        import pysam
    except ImportError:
        pysam = None
    n_reads = 0
    n_md = 0
    if pysam is not None:
        handle = pysam.AlignmentFile(str(bam), "rb")
        try:
            for rec in handle.fetch():
                if rec.is_unmapped or rec.is_secondary or rec.is_supplementary or rec.is_qcfail:
                    continue
                n_reads += 1
                sites = _read_conversions_pysam(rec)
                if sites is None:
                    continue
                n_md += 1
                chrom = rec.reference_name or ""
                for site in sites:
                    _add_cut(chrom, site, centers, flank, acc, targets)
        finally:
            handle.close()
        return n_reads, n_md
    proc = subprocess.Popen(
        ["samtools", "view", "-F", "2820", str(bam)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        parts = line.split("\t")
        if len(parts) < 10:
            continue
        n_reads += 1
        sites = _read_conversions_sam(parts)
        if sites is None:
            continue
        n_md += 1
        for site in sites:
            _add_cut(parts[2], site, centers, flank, acc, targets)
    err = proc.stderr.read() if proc.stderr is not None else ""
    code = proc.wait()
    if code != 0:
        raise OSError(err.strip() or f"samtools view exited {code}")
    return n_reads, n_md


def _read_conversions_pysam(rec) -> list[int] | None:
    """Reference positions of C→T and G→A. None when the read has no MD tag."""
    seq = rec.query_sequence
    if not seq:
        return None
    try:
        pairs = rec.get_aligned_pairs(matches_only=False, with_seq=True)
    except (ValueError, AttributeError):
        return None
    sites: list[int] = []
    saw_ref = False
    for item in pairs:
        if len(item) < 3:
            return None
        qpos, rpos, rbase = item[0], item[1], item[2]
        if not rbase:
            continue
        saw_ref = True
        if qpos is None or rpos is None or qpos >= len(seq):
            continue
        qb = seq[qpos].upper()
        rb = rbase.upper()
        if (rb == "C" and qb == "T") or (rb == "G" and qb == "A"):
            sites.append(int(rpos))
    if not saw_ref:
        return None
    return sites


def _read_conversions_sam(parts: list[str]) -> list[int] | None:
    """Same conversion positions from a samtools view line. None without an MD tag."""
    if len(parts) < 10 or parts[9] in {"", "*"}:
        return None
    md = ""
    for field in parts[11:]:
        if field.startswith("MD:Z:"):
            md = field[5:]
            break
    if not md:
        return None
    try:
        pos0 = int(parts[3]) - 1
    except ValueError:
        return None
    return _conversions_from_sam_fields(parts[9], parts[5], md, pos0)


def _conversions_from_sam_fields(seq: str, cigar: str, md: str, pos0: int) -> list[int]:
    """C→T and G→A reference positions. ``pos0`` is the 0-based alignment start.

    MD deletions (``^AC``) are skipped so they stay aligned with CIGAR ``D``,
    and insertions are absent from both, so the mismatch index stays on the
    query base that differs from the reference.
    """
    if not seq or not cigar or not md:
        return []
    seq = seq.upper()
    ops: list[tuple[str, int]] = []
    num = ""
    for ch in cigar:
        if ch.isdigit():
            num += ch
            continue
        if not num:
            return []
        ops.append((ch, int(num)))
        num = ""
    aligned: list[tuple[int, str]] = []
    q = 0
    r = pos0
    for op, n in ops:
        if op in "M=X":
            for _ in range(n):
                if q < len(seq):
                    aligned.append((r, seq[q]))
                q += 1
                r += 1
        elif op in "IS":
            q += n
        elif op in "DN":
            r += n
    if not aligned:
        return []
    sites: list[int] = []
    ai = 0
    i = 0
    while i < len(md):
        if md[i].isdigit():
            j = i + 1
            while j < len(md) and md[j].isdigit():
                j += 1
            ai += int(md[i:j])
            i = j
            continue
        if md[i] == "^":
            i += 1
            while i < len(md) and md[i].isalpha():
                i += 1
            continue
        if md[i].isalpha():
            if ai < len(aligned):
                ref_pos, qbase = aligned[ai]
                ref_base = md[i].upper()
                if (ref_base == "C" and qbase == "T") or (ref_base == "G" and qbase == "A"):
                    sites.append(ref_pos)
            ai += 1
            i += 1
            continue
        i += 1
    return sites


def _ref_span(cigar: str) -> int:
    span = 0
    num = ""
    for ch in cigar:
        if ch.isdigit():
            num += ch
            continue
        length = int(num or "0")
        num = ""
        if ch in "MDN=X":
            span += length
    return span


def _split_spec(spec: str) -> tuple[str, Path]:
    label, _, raw = spec.partition("=")
    label = label.strip() or Path(raw).stem
    return label, Path(raw.strip())


def _bed_basics(path: Path, label: str) -> dict:
    widths: list[int] = []
    scores: list[float] = []
    chroms: set[str] = set()
    score_idx: int | None = None
    header = True
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            raw = line.strip()
            if not raw or raw.startswith(("#", "track", "browser")):
                continue
            parts = raw.split("\t") if "\t" in raw else raw.split()
            if header and parts and parts[0].lower() in {"chr", "chrom", "chromosome"} and (
                len(parts) < 2 or not _is_int(parts[1])
            ):
                lower = [part.lower() for part in parts]
                for name in ("score", "p-value", "pvalue", "footprint_score"):
                    if name in lower:
                        score_idx = lower.index(name)
                        break
                header = False
                continue
            header = False
            if len(parts) < 3 or not _is_int(parts[1]) or not _is_int(parts[2]):
                continue
            start, end = int(parts[1]), int(parts[2])
            if end <= start:
                continue
            widths.append(end - start)
            chroms.add(parts[0])
            score = _score_from_bed_fields(parts, score_idx)
            if score is not None:
                scores.append(score)
    return {
        "method": label,
        "n_footprints": len(widths),
        "median_width": _median([float(w) for w in widths]) if widths else "",
        "n_chroms": len(chroms),
        "score_min": min(scores) if scores else "",
        "score_median": _median(scores) if scores else "",
        "score_max": max(scores) if scores else "",
    }


def _basics_from_intervals(intervals: list[Interval], label: str) -> dict:
    widths = [float(iv.width) for iv in intervals]
    scores = [float(iv.score) for iv in intervals if iv.score is not None]
    return {
        "method": label,
        "n_footprints": len(intervals),
        "median_width": _median(widths) if widths else "",
        "n_chroms": len({iv.chrom for iv in intervals}),
        "score_min": min(scores) if scores else "",
        "score_median": _median(scores) if scores else "",
        "score_max": max(scores) if scores else "",
    }


def _score_from_bed_fields(parts: list[str], score_idx: int | None) -> float | None:
    if score_idx is not None and score_idx < len(parts):
        return _float_or_none(parts[score_idx])
    if len(parts) <= 6:
        return _float_or_none(parts[4]) if len(parts) >= 5 else None
    for raw in reversed(parts):
        value = _float_or_none(raw)
        if value is not None:
            return value
    return None


def _is_int(text: str) -> bool:
    try:
        int(text)
    except ValueError:
        return False
    return True


def _append_method_compare(req, primary, label, primary_path, run_dir,
                           tab_dir, fig_dir, tables, figures, panels, conclusions,
                           skipped, errors, doc, outdir) -> None:
    rows = [_basics_from_intervals(primary, label or "this_run")]
    seen = {primary_path.resolve()} if primary_path else set()
    for spec in req.method_beds:
        name, path = _split_spec(spec)
        if not path.is_file():
            errors.append(f"method BED not found: {path}")
            skipped.append({"panel": "method_compare", "reason": "method_bed_missing"})
            continue
        if path.resolve() in seen:
            continue
        seen.add(path.resolve())
        rows.append(_bed_basics(path, name))
    if len(rows) < 2:
        if not any(item["panel"] == "method_compare" for item in skipped):
            skipped.append({"panel": "method_compare", "reason": "no_methods"})
        return
    path = tab_dir / "method_compare.tsv"
    _write_tsv(path, list(rows[0].keys()), rows)
    tables.append(str(path))
    fig = _plot_method_compare(fig_dir / "method_compare.png", rows)
    figures += fig
    panels["method_compare"] = {"methods": [row["method"] for row in rows]}
    busiest = max(rows, key=lambda row: row["n_footprints"])
    conclusions.append(
        f"Compared basics for {len(rows)} methods. The most footprints are from {busiest['method']} ({busiest['n_footprints']})."
    )
    doc.h2("Method basics")
    doc.p("Counts and lengths can be read together. Score scales differ across methods, so the table keeps each method's raw scores and does not compare them on one axis.")
    if fig:
        doc.image(_rel(Path(fig[0]), outdir), "Footprint count and length by method")
    doc.p(f"Comparison table: `{_rel(path, outdir)}`.")
    doc.table(list(rows[0].keys()), [[row[k] for k in rows[0]] for row in rows])


def _plot_method_compare(path: Path, rows: list[dict]) -> list[str]:
    plt, ink, _muted, grid = _style()
    labels = [str(row["method"]) for row in rows]
    fig, axes = plt.subplots(1, 2, figsize=(9.4, 4.0))
    axes[0].bar(labels, [row["n_footprints"] for row in rows], color=_BAR)
    axes[0].set_title("Footprints")
    axes[0].tick_params(axis="x", rotation=20)
    _finish_axes(axes[0], ink, grid)
    axes[1].bar(labels, [float(row["median_width"] or 0) for row in rows], color=_ACCENT)
    axes[1].set_title("Median width (bp)")
    axes[1].tick_params(axis="x", rotation=20)
    _finish_axes(axes[1], ink, grid)
    fig.tight_layout()
    return _save(fig, path)


_EVAL_KEYS = (
    ("auprc_global", "footprint AUPRC"),
    ("auprc_per_tf_median_n50", "median per-TF AUPRC"),
    ("auprc_median_n50", "median per-TF AUPRC"),
    ("f1_global", "global F1"),
    ("micro_f1", "global F1"),
)


def _append_evaluate_compare(req, primary_path, run_dir, tab_dir, fig_dir, tables, figures,
                             panels, conclusions, skipped, errors, doc, outdir) -> None:
    specs: list[tuple[str, Path]] = []
    for spec in req.evaluate_jsons:
        specs.append(_split_spec(spec))
    if primary_path is not None:
        specs.extend(_evaluate_near(primary_path, "this_run"))
    specs.extend(_evaluate_near(run_dir / "footprints.bed", run_dir.name))
    for spec in req.method_beds:
        name, path = _split_spec(spec)
        if path.is_file():
            specs.extend(_evaluate_near(path, name))
    seen: set[Path] = set()
    parsed: list[tuple[str, dict[str, float]]] = []
    for label, path in specs:
        if not path.is_file():
            if any(spec.startswith(label + "=") or spec.endswith(str(path)) for spec in req.evaluate_jsons):
                errors.append(f"evaluate JSON not found: {path}")
                skipped.append({"panel": "evaluate_compare", "reason": "evaluate_missing"})
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        metrics = _eval_scalars(path)
        if metrics:
            parsed.append((label, metrics))
    if len(parsed) < 1:
        if not any(item["panel"] == "evaluate_compare" for item in skipped):
            skipped.append({"panel": "evaluate_compare", "reason": "no_evaluate"})
        return
    names = []
    for _label, metrics in parsed:
        for name in metrics:
            if name not in names:
                names.append(name)
    rows = []
    for label, metrics in parsed:
        row = {"method": label}
        for name in names:
            row[name] = metrics.get(name, "")
        rows.append(row)
    path = tab_dir / "evaluate_compare.tsv"
    _write_tsv(path, list(rows[0].keys()), rows)
    tables.append(str(path))
    fig = _plot_evaluate(fig_dir / "evaluate_compare.png", rows, names)
    figures += fig
    panels["evaluate_compare"] = {"methods": [row["method"] for row in rows], "metrics": names}
    conclusions.append(f"Evaluate compared {len(rows)} results. The metrics are {', '.join(names)}.")
    doc.h2("Evaluate comparison")
    doc.p("These values come from each method's own evaluate/metrics.json or mpbs_peak/metrics.json.")
    if fig:
        doc.image(_rel(Path(fig[0]), outdir), "Evaluate metric comparison")
    doc.p(f"Comparison table: `{_rel(path, outdir)}`.")
    doc.table(list(rows[0].keys()), [[row[k] for k in rows[0]] for row in rows])


def _evaluate_near(bed: Path, label: str) -> list[tuple[str, Path]]:
    cur = bed.parent if bed.suffix else bed
    if bed.is_file():
        cur = bed.parent
    found: list[tuple[str, Path]] = []
    for _ in range(8):
        metrics = cur / "evaluate" / "metrics.json"
        mpbs = cur / "evaluate" / "mpbs_peak" / "metrics.json"
        if metrics.is_file() or mpbs.is_file():
            if metrics.is_file():
                found.append((f"{label} footprint", metrics))
            if mpbs.is_file():
                found.append((f"{label} MPBS", mpbs))
            return found
        if cur.parent == cur:
            break
        cur = cur.parent
    return found


def _eval_scalars(path: Path) -> dict[str, float]:
    body = _read_json(path)
    if not isinstance(body, dict):
        return {}
    peak = body.get("peak") if isinstance(body.get("peak"), dict) else {}
    out: dict[str, float] = {}
    mpbs = "mpbs" in path.as_posix()
    if mpbs:
        for source, name in (
            (body.get("auprc_global", peak.get("auprc_global")), "MPBS AUPRC"),
            (body.get("auprc_per_tf_median_n50", peak.get("auprc_median_n50")), "median per-TF MPBS AUPRC"),
        ):
            value = _float_or_none(source)
            if value is not None:
                out[name] = value
        return out
    for key, name in _EVAL_KEYS:
        if name in out:
            continue
        value = _float_or_none(body.get(key))
        if value is not None:
            out[name] = value
    return out


def _plot_evaluate(path: Path, rows: list[dict], names: list[str]) -> list[str]:
    plt, ink, _muted, grid = _style()
    n = max(len(names), 1)
    fig, axes = plt.subplots(1, n, figsize=(3.4 * n, 3.8), squeeze=False)
    methods = [row["method"] for row in rows]
    for ax, name in zip(axes[0], names):
        vals = [float(row[name]) if row.get(name) not in ("", None) else 0 for row in rows]
        ax.bar(methods, vals, color=_BAR)
        ax.set_title(name)
        ax.tick_params(axis="x", rotation=20)
        _finish_axes(ax, ink, grid)
    fig.tight_layout()
    return _save(fig, path)


def _score_sentence(threshold, source, view: dict, higher_is_stronger: bool) -> str:
    n = view["n"]
    pct_below = 100.0 * view["n_below"] / n if n else 0.0
    pct_above = 100.0 * view["n_above"] / n if n else 0.0
    if threshold is None:
        text = f"Position scores cover all {n} MPBS. No calling threshold was recorded."
    else:
        kept = "sites above the line are kept" if higher_is_stronger else "sites below the line are kept"
        where = f"The calling line (calling threshold {_fmt_num(threshold)})"
        if source == "min_retained_score":
            where += " is the lowest score that was written, with no separate numeric cutoff"
        elif source == "max_retained_score":
            where += " is the highest score that was written, with no separate numeric cutoff"
        elif source:
            where += f" comes from {source}"
        text = (f"Position scores cover all {n} MPBS. {where}, and {kept}. "
                f"{view['n_below']} are below the line ({pct_below:.1f}%), "
                f"and {view['n_above']} are above the line ({pct_above:.1f}%).")
    if view["n_omitted"]:
        text += (f" {view['n_omitted']} scores were too high (>{_fmt_num(view['display_max'])}) "
                 "and were not drawn on the axis; they are still included in the percentages above.")
    return text


def _chrom_caption(label: str) -> str:
    body = "Footprints per chromosome, and counts relative to chromosome length"
    text = label.strip()
    if not text:
        return "Footprint counts by chromosome"
    if text == "All cell types":
        return f"All cell types: {body}"
    return f"Cell type: {text}: {body}"


def _chrom_sentence(rows: list[dict], label: str = "") -> str:
    busiest = max(rows, key=lambda row: row["n_footprints"])
    text_label = label.strip()
    if text_label == "All cell types":
        subject = "Footprints from all cell types"
    elif text_label:
        subject = f"Footprints from {text_label}"
    else:
        subject = "Footprints"
    n_chrom = len(rows)
    chrom_word = "chromosome" if n_chrom == 1 else "chromosomes"
    text = (f"{subject} are spread across {n_chrom} {chrom_word}. "
            f"The most footprints are on {busiest['chrom']} ({busiest['n_footprints']}).")
    if busiest.get("per_mb") not in ("", None):
        densest = max((row for row in rows if row["per_mb"] != ""), key=lambda row: float(row["per_mb"]))
        text += f" Per megabase, the densest chromosome is {densest['chrom']} ({_fmt_num(float(densest['per_mb']))} per Mb)."
    return text


def _composition_sentence(rows: list[dict]) -> str:
    labels = {"no_tf": "no TF", "one_tf": "only 1 TF", "two_or_more_tfs": "2 or more TFs"}
    parts = [f"{labels[row['class']]} {row['n']} ({100.0 * float(row['fraction']):.1f}%)" for row in rows]
    return "Annotation composition: " + ", ".join(parts) + "."


# ---------------------------------------------------------------------------
# Prose
# ---------------------------------------------------------------------------

def _length_sentence(stats: dict, pooled: bool) -> str:
    lead = "Pooling all cell types gives" if pooled else "This calling produced"
    return (f"{lead} {stats['n']} footprints, with median length {stats['median']} bp "
            f"(mean {stats['mean']} bp, range {stats['min']}–{stats['max']} bp).")


def _width_sentence(median) -> str:
    try:
        med = float(median)
    except (TypeError, ValueError):
        return ""
    if med <= 40:
        return " The median length sits in the usual transcription-factor footprint range (about 10–30 bp), or a little wider."
    if med <= 100:
        return " The median length is wider than a typical transcription-factor footprint (about 10–30 bp), and is still short of nucleosome scale (about 150 bp)."
    return " The median length is already at nucleosome scale (about 150 bp). Check whether the caller is also reporting nucleosomes as footprints."


def _tf_sentence(count_rows, score_rows, n_with: int, n_rows: int, top: int) -> str:
    def _names(rows) -> str:
        if not rows:
            return "none"
        return ", ".join(f"{r[1]} ({r[2]})" for r in rows[:top])

    score_names = ", ".join(
        f"{r[1]} (mean strength {r[3]})" for r in score_rows[:top]
    ) if score_rows else "none"
    return (f"The annotation table covers {n_with}/{n_rows} footprints. "
            f"By footprint count, the top {min(top, len(count_rows))} are {_names(count_rows)}. "
            f"By mean strength, the top {min(top, len(score_rows)) if score_rows else 0} are {score_names}.")


def _celltype_sentence(rows: list[dict]) -> str:
    by_n = max(rows, key=lambda r: (int(r["n"]), r["cell_type"]))
    by_len = max(rows, key=lambda r: (float(r["median"] or 0), float(r["mean"] or 0), r["cell_type"]))
    return (f"Compared {len(rows)} cell types. "
            f"The most footprints are in {by_n['cell_type']} ({by_n['n']}), "
            f"and the longest median is {by_len['cell_type']} ({by_len['median']} bp).")


def _celltype_count_sentence(rows: list[dict], top: list[dict], bottom: list[dict], rank_n: int,
                             annotated: bool = False) -> str:
    note = " The end of each bar is labeled with the number of cells used for that type." if annotated else ""
    if not bottom:
        return (f"There are {len(rows)} cell types, fewer than {rank_n} at each end, "
                f"so the count figure shows all {len(top)}.{note}")
    fewest = bottom[-1]
    return (f"The count figure takes the {len(top)} cell types with the most footprints and the {len(bottom)} with the fewest. "
            f"The fewest are in {fewest['cell_type']} ({fewest['n']})."
            f"{note} "
            "Each panel scales its own x-axis. "
            f"Change `celltype_rank_n` (currently {rank_n}) to take a different number from each end.")


def _cells_vs_footprints_sentence(rows: list[dict], labels: list[str],
                                  class_of: dict[str, str] | None = None,
                                  class_source: str = "") -> str:
    by_cells = max(rows, key=lambda row: (int(row["n_cells"]), str(row["cell_type"])))
    by_fp = max(rows, key=lambda row: (int(row["n"]), str(row["cell_type"])))
    named = ", ".join(labels)
    text = (f"Each point is one cell type. The x-axis is the cell count and the y-axis is the footprint count. "
            f"The most cells are in {by_cells['cell_type']} ({by_cells['n_cells']}), "
            f"and the most footprints are in {by_fp['cell_type']} ({by_fp['n']}). "
            f"Names are labeled for cell types at either end of cell count or footprint count: {named}. "
            "An axis uses a log scale when its maximum is more than 20 times its minimum.")
    if class_of:
        shown = ", ".join(_ordered_class_names(list(class_of.values())))
        if class_source == "name_prefix":
            text += f" Color groups cell types by name prefix: {shown}."
        else:
            text += f" Color is the class from `{class_source}`: {shown}."
    return text


def _cell_count_sentence(rows: list[dict], top: list[dict], bottom: list[dict], rank_n: int) -> str:
    most = top[0]
    if not bottom:
        return (f"There are {len(rows)} cell types with a cell count, fewer than {rank_n} at each end, "
                f"so the cell-count figure shows all {len(top)}. "
                f"The most cells are in {most['cell_type']} ({most['n_cells']}).")
    fewest = bottom[-1]
    return (f"The cell-count figure takes the {len(top)} cell types with the most cells and the {len(bottom)} with the fewest. "
            f"The most cells are in {most['cell_type']} ({most['n_cells']}), "
            f"and the fewest are in {fewest['cell_type']} ({fewest['n_cells']}). "
            "Each panel scales its own x-axis. "
            f"Change `celltype_rank_n` (currently {rank_n}) to take a different number from each end.")


def _celltype_length_sentence(rows: list[dict], top: list[dict], bottom: list[dict], rank_n: int) -> str:
    if not bottom:
        return (f"There are {len(rows)} cell types, fewer than {rank_n} at each end, "
                f"so the length figure shows all {len(top)}. "
                f"Each violin draws at most {_VIOLIN_SAMPLE_CAP} footprints. "
                "The horizontal line is the full-set median from the summary table.")
    longest, shortest = top[0], bottom[-1]
    return (f"The length violin takes the {len(top)} cell types with the longest median and the {len(bottom)} with the shortest. "
            f"The longest is {longest['cell_type']} (median {longest['median']} bp), "
            f"and the shortest is {shortest['cell_type']} (median {shortest['median']} bp). "
            "Ties in the median are broken by the mean. "
            "The horizontal line is that full-set median, the same number as the summary table and this sentence. "
            f"Each violin draws at most {_VIOLIN_SAMPLE_CAP} footprints. "
            f"Change `celltype_rank_n` (currently {rank_n}) to take a different number from each end.")


def _pheno_sentence(rows: list[dict], score_col: str, top: int) -> str:
    shown = ", ".join(f"{r['cell_type']} ({score_col}={r['score']})" for r in rows[:top])
    return f"The top {min(top, len(rows))} cell types most associated with the phenotype (by {score_col}, high to low) are {shown}."


def _profile_sentence(ivs: list[Interval], motifs: dict[tuple[str, int, int], list[str]],
                      drawn: bool) -> str:
    first = ivs[0]
    where = f"{first.chrom}:{first.start}-{first.end}"
    sample = f" (cell type {first.sample})" if first.sample else ""
    labeled = [name for iv in ivs for name in motifs.get((iv.chrom, iv.start, iv.end), [])]
    base = (f"Drew the top {len(ivs)} footprints by score, each window {_TOP_PROFILE_FLANK} bp on each side of the footprint. "
            f"The highest is at {where}{sample}, width {first.width} bp, raw score {_fmt_num(first.score)}.")
    if labeled:
        shown = ", ".join(dict.fromkeys(labeled))
        base += f" Intervals with a motif annotation are labeled: {shown}."
    if drawn:
        return base + " Shading and the vertical lines on each side are the called footprint."
    return base + " No coverage was available, so only the locus table was kept and no profile was drawn."


def _finish_skips(doc: "_Doc", skipped: list[dict[str, str]], errors: list[str]) -> None:
    if not skipped and not errors:
        return
    doc.h2("Figures not drawn this time")
    lines = []
    for item in skipped:
        text = _uw(_SKIP_TEXT.get(item["reason"], item["reason"]))
        lines.append(f"{item['panel']}: {text}")
    for err in errors:
        lines.append(_uw(err))
    doc.ul(lines)
    doc.p("How many names to show: `top_tfs` defaults to 10, `top_celltypes` defaults to 3, "
          "and `celltype_rank_n` defaults to 10 (the count figure ranks by footprint count, "
          "the length violin by median length, and the cell-count figure by nucleus count, "
          "taking that many from each end). "
          "When nucleus counts are available, the count figure labels them after the footprint count. "
          "The full ranking is always written to the tables.")


# ---------------------------------------------------------------------------
# Document + manifest
# ---------------------------------------------------------------------------

class _Doc:
    def __init__(self) -> None:
        self.md: list[str] = []
        self.html: list[str] = []
        self.records: list[dict] = []
        self._marks: dict[int, int] = {}
        self._seq = 0

    def mark(self) -> int:
        self._seq += 1
        token = f"@@MARK{self._seq}@@"
        self.md.append(token)
        self.html.append(token)
        return self._seq

    def fill(self, mark: int, items: list[str]) -> None:
        token = f"@@MARK{mark}@@"
        items = [_uw(item) for item in items]
        block_md = "\n".join(f"- {item}" for item in items)
        block_html = "<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in items) + "</ul>"
        self.md = [block_md if line == token else line for line in self.md]
        self.html = [block_html if line == token else line for line in self.html]

    def h1(self, text: str) -> None:
        text = _uw(text)
        self.md.append(f"# {text}\n")
        self.html.append(f"<h1>{html.escape(text)}</h1>")

    def h2(self, text: str) -> None:
        text = _uw(text)
        self.md.append(f"\n## {text}\n")
        self.html.append(f"<h2>{html.escape(text)}</h2>")

    def h3(self, text: str) -> None:
        text = _uw(text)
        self.md.append(f"\n### {text}\n")
        self.html.append(f"<h3>{html.escape(text)}</h3>")

    def p(self, text: str) -> None:
        text = _uw(text)
        self.md.append(text + "\n")
        self.html.append(f"<p>{_inline_html(text)}</p>")

    def ul(self, items: list[str]) -> None:
        items = [_uw(item) for item in items]
        self.md.append("\n".join(f"- {item}" for item in items) + "\n")
        self.html.append("<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in items) + "</ul>")

    def table(self, header: list[str], rows: list[list]) -> None:
        self.md.append(_md_table(header, rows))
        self.html.append(_html_table(header, rows))

    def image(self, rel: str, caption: str) -> None:
        caption = _uw(caption)
        self.md.append(f"![{caption}]({rel})\n\n*{caption}*\n")
        self.html.append(
            f"<figure><img src=\"{html.escape(rel)}\" alt=\"{html.escape(caption)}\">"
            f"<figcaption>{html.escape(caption)}</figcaption></figure>"
        )


def _inline_html(text: str) -> str:
    parts = text.split("`")
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(f"<code>{html.escape(part)}</code>")
        else:
            out.append(html.escape(part))
    return "".join(out)


def _md_table(header: list[str], rows: list[list]) -> str:
    def cell(value: object) -> str:
        return str(value).replace("|", "\\|")

    head = "| " + " | ".join(cell(h) for h in header) + " |"
    rule = "| " + " | ".join("---" for _ in header) + " |"
    body = ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join([head, rule, *body]) + "\n"


def _html_table(header: list[str], rows: list[list]) -> str:
    th = "".join(f"<th>{html.escape(str(h))}</th>" for h in header)
    body = []
    for row in rows:
        tds = "".join(f"<td>{html.escape(str(v))}</td>" for v in row)
        body.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _close(doc: _Doc, outdir: Path, tables: list[str], figures: list[str],
           panels: dict, conclusions: list[str], skipped: list[dict],
           errors: list[str], ok: bool, questions: list[dict] | None = None,
           catalog: bool = False) -> dict:
    summary = outdir / ("SUMMARY.catalog.md" if catalog else "SUMMARY.md")
    page = outdir / ("summary.catalog.html" if catalog else "summary.html")
    manifest_path = outdir / ("manifest.catalog.json" if catalog else "manifest.json")
    conclusions[:] = [_uw(item) for item in conclusions]
    # Conclusions were buffered before section fill; rewrite any leftover wording.
    doc.md = [_uw(line) if "@@MARK" not in line else line for line in doc.md]
    doc.html = [_uw(line) if "@@MARK" not in line else line for line in doc.html]
    summary.write_text("\n".join(doc.md).rstrip() + "\n", encoding="utf-8")
    title = "Footprint results (catalog)" if catalog else "Footprint results"
    page.write_text(_html_page(title, "\n".join(doc.html)), encoding="utf-8")
    manifest = {
        "ok": ok,
        "summary": str(summary),
        "html": str(page),
        "group_label": _group().singular,
        "tables": tables,
        "figures": figures,
        "panels": panels,
        "conclusions": conclusions,
        "skipped": skipped,
        "questions": list(questions or []),
        "errors": errors,
        "figure_records": list(getattr(doc, "records", []) or []),
    }
    manifest["catalog"] = bool(catalog)
    _write_json(manifest_path, manifest)
    return manifest


def write_catalog_summary(outdir: Path, figures: list[tuple[str, Path, list[str]]], *,
                          note: str = "") -> Path:
    """Write ``summary.catalog.html`` from catalog metadata and existing images.

    Does not write ``summary.html``, ``SUMMARY.md``, ``manifest.json``, or a notebook.
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    doc = _Doc()
    doc.h1("Footprint results")
    doc.p(
        "This is a catalog summary. It is separate from summary.html and does not replace that report. "
        "Figure text comes from the figure catalog."
    )
    if note:
        doc.p(note)
    for figure_id, image, sources in figures:
        image_path = Path(image)
        rel = _rel(image_path, outdir) if image_path.is_file() else None
        _record_figure(
            doc, figure_id,
            status="generated" if rel else "unavailable",
            sources=list(sources),
            rel=rel,
        )
    page = outdir / "summary.catalog.html"
    page.write_text(_html_page("Footprint results (catalog)", "\n".join(doc.html)), encoding="utf-8")
    return page


def _empty_manifest(outdir: Path, errors: list[str]) -> dict:
    return {
        "ok": False,
        "summary": "",
        "html": "",
        "tables": [],
        "figures": [],
        "panels": {},
        "conclusions": [],
        "skipped": [{"panel": "footprint_length", "reason": "empty_bed"}],
        "questions": [],
        "errors": errors,
    }


def _html_page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
body {{ font: 16px/1.55 -apple-system, "Helvetica Neue", sans-serif;
        max-width: 980px; margin: 2rem auto; padding: 0 1.25rem; color: #2B2D42; }}
h1 {{ font-size: 1.7rem; color: #1D3557; }}
h2 {{ font-size: 1.2rem; margin-top: 2rem; color: #1D3557; border-bottom: 1px solid #DEE2E6; padding-bottom: 0.3rem; }}
h3 {{ font-size: 1.05rem; margin-top: 1.4rem; color: #1D3557; }}
table {{ border-collapse: collapse; width: 100%; font-size: 0.92rem; margin: 0.6rem 0 1rem; }}
th, td {{ border: 1px solid #DEE2E6; padding: 0.35rem 0.55rem; text-align: left; vertical-align: top; }}
th {{ background: #F8F9FA; }}
img {{ max-width: 100%; height: auto; }}
figure {{ margin: 0.8rem 0 1.2rem; }}
figcaption {{ color: #6C757D; font-size: 0.92rem; }}
code {{ font-size: 0.9em; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _write_tsv(path: Path, header: list[str], rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            if isinstance(row, dict):
                writer.writerow([row.get(col, "") for col in header])
            else:
                writer.writerow(list(row))


def _write_json(path: Path, body: dict) -> None:
    path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _float_or_none(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in {"", ".", "na", "nan", "none", "null"}:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _median(values: list[float]) -> float:
    return _quantile(sorted(values), 0.5)


def _quantile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return float("nan")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    idx = q * (len(sorted_values) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_values[lo])
    frac = idx - lo
    return float(sorted_values[lo]) * (1 - frac) + float(sorted_values[hi]) * frac


def _fmt_num(value: float | None) -> str:
    if value is None or not math.isfinite(float(value)):
        return ""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4g}"


def _rel(path: Path, outdir: Path) -> str:
    return Path(os.path.relpath(path, outdir)).as_posix()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Write a footprint-run results summary")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--outdir", type=Path, default=None)
    p.add_argument("--bed", type=Path, default=None)
    p.add_argument("--motif-dir", type=Path, default=None)
    p.add_argument("--annotations", type=Path, default=None)
    p.add_argument("--celltype-dir", action="append", default=[], type=Path)
    p.add_argument("--footprint-dir", type=Path, default=None)
    p.add_argument("--enrichment", type=Path, default=None)
    p.add_argument("--confirmation-json", type=Path, default=None)
    p.add_argument("--bam", type=Path, default=None)
    p.add_argument("--caller", default=None)
    p.add_argument("--top-tfs", type=int, default=10)
    p.add_argument("--top-celltypes", type=int, default=3)
    p.add_argument("--celltype-rank-n", type=int, default=_CELLTYPE_RANK_N,
                   help="Groups drawn from each end of the footprint, length, and nucleus-count rankings")
    p.add_argument("--group-label", default="cell type",
                   help="Display name for the cohort axis in figures and prose "
                        "(e.g. 'cell type', 'brain region'). Does not rename TSV columns.")
    p.add_argument("--profile-flank", type=int, default=250)
    p.add_argument("--depth-tsv", type=Path, default=None,
                   help="Optional chrom/pos0/depth table used instead of samtools")
    p.add_argument("--chrom-sizes", type=Path, default=None)
    p.add_argument("--calling-threshold", type=float, default=None,
                   help="Vertical line on the position-score histogram. Default: recorded cutoff, else the minimum retained score.")
    p.add_argument("--method-bed", action="append", default=[],
                   help="Extra caller for the basic comparison, as NAME=path.bed")
    p.add_argument("--evaluate-json", action="append", default=[],
                   help="Evaluate metrics JSON, as NAME=path.json")
    p.add_argument("--assay", default=None,
                   help="ATAC-seq, scATAC, DNase-seq, deaminase, or pseudo-cutsite. "
                        "Selects Tn5 insertions, DNase cuts, or deaminase conversions when --signal is auto.")
    p.add_argument("--signal", default="auto",
                   choices=("auto", "atac-cuts", "dnase-cuts", "deaminase-edits", "depth"))
    p.add_argument("--aggregate-tsv", type=Path, default=None,
                   help="Optional offset/mean table used instead of scanning the BAM")
    p.add_argument("--motif-signal-tsv", type=Path, default=None,
                   help="Motif-centered strand profile: motif, offset_bp, n_sites, mean_merged, mean_plus_read, mean_minus_read")
    p.add_argument("--motif-signal-stats", type=Path, default=None,
                   help="Optional per-motif n and median width used to pick the JASPAR matrix")
    p.add_argument("--motif-db", type=Path, default=None,
                   help="JASPAR MEME for motif logos. Defaults to MCP_MOTIF_DB_MEME or run metadata")
    p.add_argument("--cell-class-tsv", type=Path, default=None,
                   help="cell_type and class table (TSV, CSV, or CATLAS Table S4 xlsx). "
                        "Colors the Jaccard MDS and the cells-versus-footprints scatter. "
                        "Omitted: look beside the run and ask when none or several are found.")
    p.add_argument("--footprint-annotated-motif-tsv", type=Path, default=None,
                   help="Strand profile of footprints annotated as the motif")
    p.add_argument("--motif-with-footprint-tsv", type=Path, default=None,
                   help="Strand profile of motif hits that overlap a footprint")
    p.add_argument("--motif-footprint-contrast-tsv", type=Path, default=None,
                   help="Motif-centered merged profile: motif, group, offset_bp, ...")
    p.add_argument("--motif-footprint-contrast-stats", type=Path, default=None,
                   help="Optional stats for motif footprint contrast (per motif and group)")
    p.add_argument("--figures", default="all",
                   choices=("all", "no_phenotype", "phenotype", "chromosome"),
                   help="no_phenotype draws every panel except trait enrichment. "
                        "phenotype appends only that section to an existing summary. "
                        "chromosome rewrites only the count and density overview.")
    args = p.parse_args(argv)
    if args.figures == "chromosome":
        try:
            manifest = refresh_chromosome_overview(SummaryRequest(
                run_dir=args.run_dir,
                outdir=args.outdir,
                bed=args.bed,
                celltype_dirs=list(args.celltype_dir),
                footprint_dir=args.footprint_dir,
                chrom_sizes=args.chrom_sizes,
                figures="chromosome",
                group_label=args.group_label,
            ))
        except ValueError as exc:
            sys.stderr.write(f"[summary] {exc}\n")
            return 2
        sys.stdout.write(json.dumps({
            "ok": manifest.get("ok"),
            "summary": str((args.outdir or args.run_dir / "results_summary") / "SUMMARY.md"),
            "n_celltypes": manifest.get("n_celltypes"),
            "n_footprints": manifest.get("n_footprints"),
            "label": manifest.get("label"),
            "sentence": manifest.get("sentence"),
        }, ensure_ascii=False) + "\n")
        return 0 if manifest.get("ok") else 1
    depth = None
    if args.depth_tsv:
        depth = []
        with args.depth_tsv.open(encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3 or parts[0].startswith("#") or parts[0] == "chrom":
                    continue
                depth.append((parts[0], int(parts[1]), int(float(parts[2]))))
    aggregate = None
    if args.aggregate_tsv:
        aggregate = []
        with args.aggregate_tsv.open(encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 2 or parts[0].startswith("#") or parts[0] in {"offset", "offset_bp"}:
                    continue
                aggregate.append((int(float(parts[0])), float(parts[1])))
    try:
        manifest = summarize(SummaryRequest(
            run_dir=args.run_dir,
            outdir=args.outdir,
            bed=args.bed,
            motif_dir=args.motif_dir,
            annotations=args.annotations,
            celltype_dirs=list(args.celltype_dir),
            footprint_dir=args.footprint_dir,
            enrichment=args.enrichment,
            confirmation_json=args.confirmation_json,
            bam=args.bam,
            caller=args.caller,
            top_tfs=args.top_tfs,
            top_celltypes=args.top_celltypes,
            celltype_rank_n=args.celltype_rank_n,
            profile_flank=args.profile_flank,
            depth_rows=depth,
            chrom_sizes=args.chrom_sizes,
            calling_threshold=args.calling_threshold,
            method_beds=list(args.method_bed),
            evaluate_jsons=list(args.evaluate_json),
            signal=args.signal,
            assay=args.assay,
            aggregate_rows=aggregate,
            group_label=args.group_label,
            motif_signal_tsv=args.motif_signal_tsv,
            motif_signal_stats=args.motif_signal_stats,
            motif_db=args.motif_db,
            cell_class_tsv=args.cell_class_tsv,
            footprint_annotated_motif_tsv=args.footprint_annotated_motif_tsv,
            motif_with_footprint_tsv=args.motif_with_footprint_tsv,
            motif_footprint_contrast_tsv=args.motif_footprint_contrast_tsv,
            motif_footprint_contrast_stats=args.motif_footprint_contrast_stats,
            figures=args.figures,
        ))
    except ValueError as exc:
        sys.stderr.write(f"[summary] {exc}\n")
        return 2
    sys.stdout.write(json.dumps({
        "ok": manifest["ok"],
        "summary": manifest["summary"],
        "n_figures": len(manifest["figures"]),
        "n_tables": len(manifest["tables"]),
    }, ensure_ascii=False) + "\n")
    return 0 if manifest["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
