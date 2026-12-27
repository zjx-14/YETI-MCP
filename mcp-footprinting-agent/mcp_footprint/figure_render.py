"""Named manuscript panels and which driver draws them.

Drawing runs in the biotools image on the execution host, from a script under
``drivers/_lib/viz/``. This module does not accept a script written in the
session, and it does not run matplotlib in the MCP process.

A panel is drawable only when that named script already exists and its inputs
are paths on the execution host. Figure 4, Figure 5, and the other
supplementary panels are registered with their subplot counts and input
requirements so a request can be answered without inventing a local script.
"""

from __future__ import annotations

from typing import Any


_LENGTH_SCRIPT = "drivers/_lib/viz/plot_length_ridges.py"
_JACCARD_SCRIPT = "drivers/_lib/viz/plot_interval_jaccard.py"

# panel, group, n_subplots, title, requirements, tool, script
_ROWS: tuple[tuple[str, str, int, str, str, str, str], ...] = (
    (
        "cd34_umap_schematic", "cd34", 1,
        "CD34+ BMMC UMAP and pseudobulk calling schematic",
        "Eight CD34 cell types and 3,373 cells (Persad et al. 2023), plus the calling schematic. This panel is artwork, not a table plot.",
        "", "",
    ),
    (
        "cd34_caller_footprint_counts", "cd34", 1,
        "Exported interval counts for fourteen callers",
        "Per-caller footprint counts on the eight CD34 pseudobulks. The fourteen callers are the ones that produce an scATAC-seq footprint.",
        "", "",
    ),
    (
        "cd34_caller_interval_jaccard", "cd34", 1,
        "Mean interval Jaccard across eight populations",
        "A caller-by-caller matrix of mean interval Jaccard. Eleven callers: CENTIPEDE, BinDNase, and Footprint-tools are absent because each misses at least one population. The diagonal is 1 and is left blank. Colour runs from 0 to the 98th percentile of the off-diagonal values. This is one modest labelled square, not the full-page named square used for brain_celltype_interval_jaccard.",
        "", "",
    ),
    (
        "cd34_finemo_hit_counts", "cd34", 1,
        "Fi-NeMo hit counts",
        "Per-cell-type Fi-NeMo hit counts for scPrinter and ChromBPNet on HSC, HMP, CLP, MEP, Ery, Mono, cDC, and pDC. scPrinter counts are the step4_8 export, not the older footprints_scored.bed.",
        "", "",
    ),
    (
        "cd34_tf_occupancy_hexbin", "cd34", 1,
        "Hexbin of TF–population pairs",
        "One point per transcription factor and CD34 population, from the occupancy table used for the hexbin.",
        "", "",
    ),
    (
        "cd34_gchromvar", "cd34", 1,
        "g-chromVAR at the literature cells",
        "A g-chromVAR table with cell_type and z. The highlighted results are red-cell count in erythroid cells and platelet count in MEP. Weights are SuSiE PIP, not an LDSC coefficient.",
        "", "",
    ),
    (
        "cd34_lineage_tf_specificity", "cd34", 1,
        "Lineage-TF occupancy specificity",
        "Occupancy specificity for the ten typical cell-type-specific factors across the eight CD34 populations. Specificity is log2 of this population's occupancy over the other populations, the quantity in equation (26).",
        "", "",
    ),
    (
        "brain_workflow_schematic", "brain", 1,
        "Workflow overview",
        "The brain schematic, structure leaders, and the analysis list. This panel is artwork, not a result table.",
        "", "",
    ),
    (
        "brain_footprint_count_extremes", "brain", 1,
        "Cell types with the most and fewest footprints",
        "celltype_footprint_summary.tsv with cell_type and n_footprints, plus a cell_type and class table. The panel keeps the cell types at both ends of the count ranking.",
        "", "",
    ),
    (
        "brain_celltype_tf_specificity", "brain", 1,
        "TF occupancy enrichment, ten TFs by twenty cell types",
        "The full cell-type specificity matrix. Enrichment is log2[(occupancy + 1e-4) / (mean of the other groups + 1e-4)]. The panel keeps the ten TFs and twenty cell types with the highest maximum, ties broken by name.",
        "", "",
    ),
    (
        "brain_region_tf_specificity", "brain", 1,
        "TF occupancy enrichment, ten TFs by twenty regions",
        "The region specificity matrix, selected by the same maximum-then-name rule as brain_celltype_tf_specificity. Twenty brain regions.",
        "", "",
    ),
    (
        "brain_motif_tn5_profiles", "brain", 1,
        "Motif-centred Tn5 profiles in ITL23_3",
        "A motif-centred strand profile for ITL23_3 comparing FIMO hits that overlap a called footprint with hits that do not. The sample in the caption is ITL23_3.",
        "", "",
    ),
    (
        "brain_celltype_jaccard_mds", "brain", 1,
        "Classical MDS of cell-type interval distance",
        "A 107-by-107 interval-Jaccard matrix and a cell_type plus class table. Distance is 1 minus Jaccard. A class with one cell type has no ellipse.",
        "", "",
    ),
    (
        "brain_celltype_gchromvar", "brain", 1,
        "g-chromVAR by cell type",
        "celltype_gchromvar_z.tsv and the within-trait BH q table. Asterisks mark q < 0.05 within a trait. Extraversion and tiredness are not in this panel.",
        "", "",
    ),
    (
        "brain_region_gchromvar", "brain", 1,
        "g-chromVAR by brain region",
        "region_gchromvar_z.tsv and the within-trait BH q table, with the same threshold as brain_celltype_gchromvar.",
        "", "",
    ),
    (
        "brain_region_hint_summary", "supplementary", 5,
        "Region-grouped RGT-HINT footprints",
        "Five subplots. (A) ten brain regions with the most footprints and ten with the fewest. (B) chromosome count and count per Mb summed over 42 regions, chr1–22 and X. (C) the same sum over 107 cell types. (D) motif-centred Tn5 for CTCF and NRF1 in the middle temporal gyrus, footprint-overlapping hits against the rest, n = 4,000. (E) classical MDS of 1 − Jaccard among 42 regions, coloured by brain structure; a structure with one region has no ellipse.",
        "", "",
    ),
    (
        "depth_footprint_jaccard_mds", "supplementary", 8,
        "Footprint Jaccard MDS across depth",
        "Eight subplots, one per retained depth, for the K562 and GM12878 assay combinations. Distance is 1 − Jaccard of merged footprint intervals.",
        "", "",
    ),
    (
        "scatac_stage_time_memory", "supplementary", 8,
        "ChromBPNet and scPrinter stage time and memory",
        "Eight subplots: scoring and TF-MoDISco + Fi-NeMo, each as Core time and peak memory, at five depths.",
        "", "",
    ),
    (
        "cd34_motif_centred_tn5", "supplementary", 16,
        "Motif-centred Tn5 for the top factors in eight CD34 cell types",
        "Sixteen subplots: eight BM_CD34_Rep1 cell types by scPrinter and ChromBPNet. Each subplot is the mean of 4,000 FIMO sites, footprint-overlapping hits against the rest, in a ±100 bp strand-oriented window. The caption assigns no panel letters.",
        "", "",
    ),
    (
        "cd34_footprint_upset", "supplementary", 8,
        "CD34 footprint UpSet",
        "Eight subplots, one BM_CD34_Rep1 cell type. Callers are scPrinter, ChromBPNet, RGT-HINT, DNase2TF, and TOBIAS. Intervals are merged before the overlap count.",
        "", "",
    ),
    (
        "cd34_caller_jaccard_by_celltype", "supplementary", 8,
        "Interval Jaccard in eight CD34 cell types",
        "Eight small heatmaps on one page, three per row, one BM_CD34_Rep1 cell type. Each square is callers, not cell types. Method names sit on the axes. The shared colour bar occupies the empty last cell. Top 20,000 merged segments; an unscored BED is kept only when it already has at most 20,000 segments.",
        "", "",
    ),
    (
        "cd34_lineage_tf_composition", "supplementary", 5,
        "Lineage-TF footprint composition",
        "Five stacked-bar subplots, one each for scPrinter, ChromBPNet, RGT-HINT, DNase2TF, and TOBIAS. Bars are lineage-TF footprint counts by CD34 cell type.",
        "", "",
    ),
    (
        "cellline_footprint_upset", "supplementary", 16,
        "K562 and GM12878 footprint UpSet",
        "Sixteen subplots. Top four motif-agnostic and top four motif-informed methods, across DNase, ATAC, scATAC-seq, and deaminase-based assay, for both cell lines.",
        "", "",
    ),
    (
        "assay_jaccard_mds", "supplementary", 6,
        "Jaccard MDS across assays, depth, and cell types",
        "Six subplots. (A–E) K562 and GM12878 at 100, 50, 25, 10, and 5 percent depth; colour is the method and shape is the assay. (F) BM_CD34_Rep1, shape is the cell type. Distance is 1 − Jaccard after merging intervals. Empty call sets are omitted.",
        "", "",
    ),
    (
        "hint_tobias_motif_cleavage", "supplementary", 16,
        "Motif-centred cleavage for RGT-HINT and TOBIAS",
        "Sixteen subplots: K562 and GM12878, each by DNase, ATAC, scATAC-seq, and deaminase-based assay, for RGT-HINT and TOBIAS. The three transcription factors with the most annotated footprints. The caption assigns no panel letters.",
        "", "",
    ),
    (
        "cellline_caller_jaccard", "supplementary", 8,
        "Interval Jaccard on K562 and GM12878",
        "Eight small heatmaps on one page, three per row: K562 and GM12878 by DNase, ATAC, scATAC-seq, and deaminase-based assay. Rows are callers. The shared colour bar occupies the empty last cell. Top 20,000 merged segments. Callers with no footprints are omitted.",
        "", "",
    ),
    (
        "sampling_stability", "supplementary", 8,
        "Subsampling stability at 25 percent depth",
        "Eight subplots, one column per caller, for K562 and GM12878 across four assays. Three equal points stacked by deviation from the mean, ordered by StabilityScore.",
        "", "",
    ),
    (
        "per_tf_footprint_auprc", "supplementary", 8,
        "Per-TF footprint AUPRC",
        "Eight box-plot subplots: K562 and GM12878 by DNase, ATAC, scATAC-seq, and deaminase-based assay. One box per caller that has footprints. Transcription factors with at least 50 positive sites. Ordered by median.",
        "", "",
    ),
    (
        "per_tf_mpbs_auprc", "supplementary", 8,
        "Per-TF MPBS AUPRC",
        "Eight box-plot subplots, same cell-line and assay grid as per_tf_footprint_auprc. A caller appears only when it has a native track or site score on that assay. At least 50 bound motif sites inside the calling peaks.",
        "", "",
    ),
    (
        "dnase2tf_footprints_per_mb", "supplementary", 8,
        "DNase2TF footprints per megabase",
        "Eight subplots: K562 and GM12878 by DNase, ATAC, scATAC-seq, and deaminase-based assay. Chromosomes chr1–22 and X.",
        "", "",
    ),
    (
        "k562_atac_footprints_per_mb", "supplementary", 15,
        "K562 ATAC footprints per megabase by caller",
        "Fifteen subplots, one caller. chrY is omitted. BinDNase, trained on chr1–chr16 labels, is drawn only on chr17–22 and chrX.",
        "", "",
    ),
    (
        "assay_footprint_length_ridges", "supplementary", 8,
        "Assay footprint-length ridges",
        "Histogram TSV with length_bp, n, panel, and method, or BED specs PANEL:METHOD=path. Eight columns: K562 and GM12878 by DNase, ATAC, scATAC-seq, and deaminase-based assay. One ridge per caller. layout=grid.",
        "plot_length_ridges", _LENGTH_SCRIPT,
    ),
    (
        "cd34_footprint_length_ridges", "supplementary", 8,
        "CD34 footprint-length ridges",
        "The same histogram columns as assay_footprint_length_ridges. Eight columns are the BM_CD34_Rep1 cell types, one ridge per caller. layout=grid.",
        "plot_length_ridges", _LENGTH_SCRIPT,
    ),
    (
        "brain_footprint_length_ridges", "supplementary", 2,
        "Brain footprint-length ridges",
        "Two ranked panels for one caller, RGT-HINT. (A) ten cell types with the most footprints. (B) ten brain regions with the most footprints. Histogram TSV with length_bp, n, and name or cell_type. Optional class_tsv (cell_type, class, class_color) colours the ridges. layout=ranked and top_n=10.",
        "plot_length_ridges", _LENGTH_SCRIPT,
    ),
    (
        "cd34_gchromvar_expectations", "supplementary", 1,
        "g-chromVAR at five literature expectations",
        "One heatmap. Rows are five callers, three open-chromatin controls, and the 3/4 and 4/4 consensus of RGT-HINT, DNase2TF, ChromBPNet, and scPrinter. Columns are HGB, RBC, and RDW-CV in erythroid cells, PLT in MEP, and MONO in monocytes.",
        "", "",
    ),
    (
        "cd34_ldsc_enrichment", "supplementary", 1,
        "Split LDSC enrichment heatmap",
        "One heatmap. Lower-left triangle scPrinter, upper-right ChromBPNet. Five blood traits by eight CD34 cell types. log2 enrichment, colour from −2 to 6.",
        "", "",
    ),
    (
        "depth_footprint_auprc", "supplementary", 16,
        "Footprint AUPRC from 100 to 5 percent depth",
        "Sixteen line-plot subplots. Motif-agnostic and motif-informed callers, Global footprint AUPRC and median Per-TF footprint AUPRC, four assays. Solid line K562, dashed GM12878. Depths 100, 50, 25, 10, and 5 percent.",
        "", "",
    ),
    (
        "cd34_lineage_tf_profiles", "supplementary", 20,
        "RGT-HINT differential Tn5 for ten lineage factors",
        "Twenty subplots: ten factors by scPrinter and ChromBPNet. Factors are MEIS1, HOXA9, TCF3, BCL11A, GATA1, KLF1, CEBPA, BATF3, IRF8, and TCF4. Shared FIMO hits that overlap a footprint in any of the eight CD34 populations. Each subplot has its own y-axis.",
        "", "",
    ),
    (
        "brain_ldsc_coefficient", "supplementary", 2,
        "LDSC coefficient z for brain footprints",
        "Two heatmaps of RGT-HINT annotations. (a) cell types with a completed test. (b) 42 brain regions. Twelve traits. Colour saturates at ±4.",
        "", "",
    ),
    (
        "depth_mpbs_auprc", "supplementary", 16,
        "MPBS AUPRC from 100 to 5 percent depth",
        "Sixteen line-plot subplots, same depth grid as depth_footprint_auprc, scored on FIMO sites inside the calling peaks. Each depth uses that unit's own track or calling signal.",
        "", "",
    ),
    (
        "depth_footprint_f1", "supplementary", 16,
        "Footprint F1 from 100 to 5 percent depth",
        "Sixteen line-plot subplots, same caller, assay, and cohort grid as depth_footprint_auprc, for global and per-TF footprint F1.",
        "", "",
    ),
    (
        "cd34_expected_cell_boxplots", "supplementary", 2,
        "Literature-expected cell box plots",
        "Two subplots on BM_CD34_Rep1. (a) g-chromVAR z. (b) LDSC enrichment on a symmetric log scale. One literature cell per primary phenotype. Callers missing any of the 16 phenotypes sit to the right of the dashed line.",
        "", "",
    ),
    (
        "depth_calling_time_memory", "supplementary", 16,
        "Calling time and peak memory across depth",
        "Sixteen subplots: effective calling time and peak memory, from 100 to 5 percent depth, for K562 and GM12878 callers on four assays.",
        "", "",
    ),
    (
        "tobias_footprints_per_mb", "supplementary", 8,
        "TOBIAS footprints per megabase",
        "Eight subplots: K562 and GM12878 by DNase, ATAC, scATAC-seq, and deaminase-based assay, chromosomes chr1–22 and X.",
        "", "",
    ),
    (
        "cd34_celltype_interval_jaccard", "supplementary", 14,
        "Interval Jaccard among CD34 cell types",
        "Fourteen small heatmaps on one page, four per row, one caller. Each square compares the eight BM_CD34_Rep1 cell types. Cell-type names sit on the axes. The shared colour bar occupies the next free cell. Top 20,000 merged segments.",
        "", "",
    ),
    (
        "cd34_lineage_specificity_by_caller", "supplementary", 14,
        "Specificity of ten lineage factors, one caller per subplot",
        "Fourteen heatmaps. Rows and open circles match cd34_lineage_tf_specificity. One panel per caller on BM_CD34_Rep1.",
        "", "",
    ),
    (
        "brain_celltype_interval_jaccard", "supplementary", 1,
        "Interval Jaccard of 107 brain cell types",
        "A 107-by-107 interval-Jaccard TSV and a cell_type plus class table. Pass it with brain_region_interval_jaccard in one call. Two name layers print every cell type. Colour is the shared 98th percentile.",
        "plot_interval_jaccard", _JACCARD_SCRIPT,
    ),
    (
        "brain_region_interval_jaccard", "supplementary", 1,
        "Interval Jaccard of 42 brain regions",
        "A 42-by-42 interval-Jaccard TSV and a region plus structure table. Pass it with brain_celltype_interval_jaccard. One name layer fits every region. The colour scale is the one computed with brain_celltype_interval_jaccard.",
        "plot_interval_jaccard", _JACCARD_SCRIPT,
    ),
    (
        "footprint_peak_by_chromosome", "supplementary", 5,
        "Footprints against peaks by chromosome",
        "Five subplots. (A–D) RGT-HINT footprint counts against ATAC peak counts, one point per chromosome, for K562, GM12878, BMMC, and brain. (E) peak density relative to each dataset's mean, including ENCODE tissue ATAC.",
        "", "",
    ),
)


# Older figure-number ids still resolve. The catalog returns the content id.
_PANEL_ALIASES = {
    "figure4.a": "cd34_umap_schematic",
    "figure4.b": "cd34_caller_footprint_counts",
    "figure4.c": "cd34_caller_interval_jaccard",
    "figure4.d": "cd34_finemo_hit_counts",
    "figure4.e": "cd34_tf_occupancy_hexbin",
    "figure4.f": "cd34_gchromvar",
    "figure4.g": "cd34_lineage_tf_specificity",
    "figure5.a": "brain_workflow_schematic",
    "figure5.b": "brain_footprint_count_extremes",
    "figure5.c": "brain_celltype_tf_specificity",
    "figure5.d": "brain_region_tf_specificity",
    "figure5.e": "brain_motif_tn5_profiles",
    "figure5.f": "brain_celltype_jaccard_mds",
    "figure5.g": "brain_celltype_gchromvar",
    "figure5.h": "brain_region_gchromvar",
    "sf01": "brain_region_hint_summary",
    "sf02": "depth_footprint_jaccard_mds",
    "sf03": "scatac_stage_time_memory",
    "sf04": "cd34_motif_centred_tn5",
    "sf05": "cd34_footprint_upset",
    "sf06": "cd34_caller_jaccard_by_celltype",
    "sf07": "cd34_lineage_tf_composition",
    "sf08": "cellline_footprint_upset",
    "sf09": "assay_jaccard_mds",
    "sf10": "hint_tobias_motif_cleavage",
    "sf11": "cellline_caller_jaccard",
    "sf12": "sampling_stability",
    "sf13": "per_tf_footprint_auprc",
    "sf14": "per_tf_mpbs_auprc",
    "sf15": "dnase2tf_footprints_per_mb",
    "sf16": "k562_atac_footprints_per_mb",
    "sf17": "assay_footprint_length_ridges",
    "sf18": "cd34_footprint_length_ridges",
    "sf19": "brain_footprint_length_ridges",
    "sf20": "cd34_gchromvar_expectations",
    "sf21": "cd34_ldsc_enrichment",
    "sf22": "depth_footprint_auprc",
    "sf23": "cd34_lineage_tf_profiles",
    "sf24": "brain_ldsc_coefficient",
    "sf25": "depth_mpbs_auprc",
    "sf26": "depth_footprint_f1",
    "sf27": "cd34_expected_cell_boxplots",
    "sf28": "depth_calling_time_memory",
    "sf29": "tobias_footprints_per_mb",
    "sf30": "cd34_celltype_interval_jaccard",
    "sf31": "cd34_lineage_specificity_by_caller",
    "sf32": "brain_celltype_interval_jaccard",
    "sf33": "brain_region_interval_jaccard",
    "sf34": "footprint_peak_by_chromosome",
}
_GROUP_ALIASES = {
    "4": "cd34", "fig4": "cd34", "figure4": "cd34", "cd34": "cd34",
    "5": "brain", "fig5": "brain", "figure5": "brain", "brain": "brain",
    "supp": "supplementary", "supplementary": "supplementary", "sf": "supplementary",
}


def _norm(panel: str) -> str:
    text = str(panel or "").strip().lower().replace("_", "").replace(" ", "")
    if text.startswith("supplementary"):
        rest = text[len("supplementary"):].lstrip(".")
        text = rest if rest.startswith("sf") else "sf" + rest
    if text.startswith("fig.") :
        text = "figure" + text[4:]
    elif text.startswith("fig") and not text.startswith("figure"):
        text = "figure" + text[3:]
    if text[:1] in {"4", "5"}:
        text = "figure" + text
    for prefix in ("figure4", "figure5"):
        if text.startswith(prefix) and len(text) > len(prefix) and text[len(prefix)] != ".":
            text = prefix + "." + text[len(prefix):]
    if text.startswith("sf."):
        text = "sf" + text[3:]
    return text


def _record(row: tuple[str, str, int, str, str, str, str]) -> dict[str, Any]:
    panel, group, n_subplots, title, requirements, tool, script = row
    drawable = bool(tool)
    return {
        "panel": panel,
        "group": group,
        "n_subplots": n_subplots,
        "title": title,
        "requirements": requirements,
        "drawable": drawable,
        "tool": tool,
        "script": script,
        "execution": (
            "biotools image on the execution host; inputs are paths on that host"
            if drawable else
            "no named driver; a script is not written on this machine"
        ),
    }


def panels(group: str = "") -> list[dict[str, Any]]:
    """Return the registered panels, optionally limited to one group."""
    wanted = _GROUP_ALIASES.get(str(group or "").strip().lower(), str(group or "").strip().lower())
    rows = [_record(row) for row in _ROWS if not wanted or row[1] == wanted]
    return rows


def lookup_panel(panel: str) -> dict[str, Any] | None:
    raw = str(panel or "").strip().lower()
    keys = [raw, _PANEL_ALIASES.get(raw, "")]
    normed = _norm(panel)
    keys.extend((normed, _PANEL_ALIASES.get(normed, "")))
    seen: list[str] = []
    for key in keys:
        if key and key not in seen:
            seen.append(key)
    for key in seen:
        for row in _ROWS:
            if row[0] == key:
                return _record(row)
    return None


def catalog_summary(group: str = "") -> dict[str, Any]:
    rows = panels(group)
    if group and not rows:
        return {
            "ok": False,
            "error": "unknown group; use cd34, brain, or supplementary",
        }
    drawable = [row for row in rows if row["drawable"]]
    return {
        "ok": True,
        "group": group or "all",
        "n_panels": len(rows),
        "n_subplots": sum(row["n_subplots"] for row in rows),
        "n_drawable_panels": len(drawable),
        "n_drawable_subplots": sum(row["n_subplots"] for row in drawable),
        "panels": rows,
    }


def plan_figure_route(
    figure_family: str = "",
    n_panels: int = 1,
    needs_custom_statistic: bool = False,
    needs_shared_scale: bool = False,
    needs_selection_rule: bool = False,
    panel: str = "",
) -> dict[str, Any]:
    """Choose a named drawing tool, or return the registered panel requirements.

    ``panel`` is a content id such as ``cd34_caller_interval_jaccard``,
    ``brain_celltype_jaccard_mds``, or ``assay_footprint_length_ridges``.
    A drawable panel names the driver under ``drivers/_lib/viz/``. Any other
    panel is registered only: the call does not write a script.
    """
    if str(panel or "").strip():
        found = lookup_panel(panel)
        if found is None:
            return {
                "ok": False,
                "error": f"unknown panel {panel!r}; use list_figure_panels",
            }
        found["ok"] = True
        found["reason"] = (
            f"{found['script']} via {found['tool']}"
            if found["drawable"] else
            "registered without a named driver"
        )
        return found
    family = str(figure_family or "").strip()
    try:
        count = int(n_panels)
    except (TypeError, ValueError):
        return {"ok": False, "error": "n_panels must be an integer"}
    complex_request = (
        count > 1 or needs_custom_statistic or needs_shared_scale or needs_selection_rule
        or family == "custom"
    )
    if complex_request:
        return {
            "ok": False,
            "error": (
                "this server does not write a figure script on this machine; "
                "name a panel from list_figure_panels"
            ),
        }
    routes = {
        "simple_table": ("plot_data", "one table, one simple figure"),
        "evaluate": ("plot_benchmark", "evaluate metrics.json panels"),
        "length_ridge": ("plot_length_ridges", "footprint-length ridge layout"),
        "paper": (
            "plot_method_overview",
            "a paper script under paths.analysis_root; use plot_accuracy_robustness_scalability or plot_gwas_enrichment when that is the paper family",
        ),
    }
    if family not in routes:
        return {
            "ok": False,
            "error": "unknown figure_family; use simple_table, evaluate, length_ridge, or paper, or pass panel",
        }
    tool, why = routes[family]
    script = _LENGTH_SCRIPT if tool == "plot_length_ridges" else ""
    return {
        "ok": True,
        "tool": tool,
        "script": script,
        "reason": why,
        "figure_family": family,
        "n_panels": count,
        "drawable": True,
        "execution": "biotools image on the execution host; inputs are paths on that host",
    }


def report_markdown() -> str:
    """Driver catalog as markdown.

    Lists which named driver, if any, can redraw a panel.
    """
    lines = [
        "# Manuscript panels",
        "",
        "Subplot counts follow the caption. A grid cell with its own axes is one subplot even when the caption prints no panel letter.",
        "A panel is drawn only when `drawable` is true. The script runs in the biotools image on the execution host. Inputs are paths on that host. Assay, CD34, and brain length ridges use `drivers/_lib/viz/plot_length_ridges.py`. The full-page brain cell-type and region Jaccard squares use `drivers/_lib/viz/plot_interval_jaccard.py`. The small caller or cell-type Jaccard grids do not.",
        "Other panels are registered so the requirement is known. No script is written on this machine for them.",
        "",
    ]
    for group, heading in (
        ("cd34", "CD34 panels"),
        ("brain", "Brain panels"),
        ("supplementary", "Other panels"),
    ):
        rows = panels(group)
        drawn = sum(row["n_subplots"] for row in rows if row["drawable"])
        total = sum(row["n_subplots"] for row in rows)
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(f"{len(rows)} panels, {total} subplots, {drawn} drawable subplots.")
        lines.append("")
        lines.append("| Panel | Subplots | Drawn by | Requirement |")
        lines.append("|---|---:|---|---|")
        for row in rows:
            tool = row["tool"] or "—"
            requirement = row["requirements"].replace("|", "/")
            lines.append(f"| `{row['panel']}` | {row['n_subplots']} | {tool} | {requirement} |")
        lines.append("")
    summary = catalog_summary()
    lines.append("## Total")
    lines.append("")
    lines.append(
        f"{summary['n_panels']} panels, {summary['n_subplots']} subplots, "
        f"{summary['n_drawable_subplots']} drawable subplots "
        f"({summary['n_drawable_panels']} panels)."
    )
    lines.append("")
    return "\n".join(lines)
