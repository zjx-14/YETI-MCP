"""One description for each figure, shared by the HTML summary, the run report, and the docs.

A missing optional input is recorded on that figure. It does not change the
status of a figure that can be drawn from a different file.
"""

from __future__ import annotations

from typing import Any


_FIGURES: dict[str, dict[str, Any]] = {
    "footprint_length": {
        "analysis_stage": "caller",
        "title": {
            "en": "Footprint length distribution",
        },
        "description": {
            "en": "Counts of called intervals by length in base pairs. The curve is the histogram after a 1 bp Gaussian smooth, and the black tick is the median.",
        },
        "interpretation": {
            "en": "The highest part of the curve is the most common called width. The median is the midpoint of that width distribution. It is not a binding-strength score.",
        },
        "generation_method": {
            "en": "Count end minus start on footprints.bed, then smooth the histogram with a 1 bp Gaussian. The axis is 0–80 bp when every length falls in that range.",
        },
        "limitations": {
            "en": "One caller and one assay produce one curve. Width is the called interval, not a protected size read off an insertion profile.",
        },
        "source_fields": ["footprints.bed start,end", "length_bp", "n"],
    },
    "position_score": {
        "analysis_stage": "caller",
        "title": {
            "en": "Footprint score distribution",
        },
        "description": {
            "en": "Histogram of the score stored on each footprint. A vertical line marks the calling threshold when one was recorded.",
        },
        "interpretation": {
            "en": "For a BINDetect footprint score, a higher value is a stronger call. When every written score is at or above the line, the line is the lowest score that was kept, not a separate false-discovery cutoff.",
        },
        "generation_method": {
            "en": "Bin the numeric score column of footprints.bed and mark the threshold recorded for this run.",
        },
        "limitations": {
            "en": "Score meaning follows the caller. Do not read the line as an FDR unless that caller defines it as one.",
        },
        "source_fields": ["footprints.bed score", "calling_threshold"],
    },
    "chromosome_counts": {
        "analysis_stage": "caller",
        "title": {
            "en": "Footprints by chromosome",
        },
        "description": {
            "en": "Number of footprints on each chromosome present in this result.",
        },
        "interpretation": {
            "en": "A single bar means this run was limited to that chromosome. It does not show that other chromosomes lack footprints.",
        },
        "generation_method": {
            "en": "Count footprints.bed rows by chromosome.",
        },
        "limitations": {
            "en": "The bar is a count. A per-megabase rate is a separate column and is not implied by the bar height alone.",
        },
        "source_fields": ["footprints.bed chrom", "n_footprints"],
    },
    "motif_bound_rank": {
        "analysis_stage": "motif",
        "title": {
            "en": "Motifs with the most bound footprints",
        },
        "description": {
            "en": "Bound-footprint counts for the motifs with the highest counts in the BINDetect table.",
        },
        "interpretation": {
            "en": "A longer bar means more footprints were called bound for that motif in this result. Motifs in the same cluster can count overlapping intervals separately, so the bars are not unique genomic sites.",
        },
        "generation_method": {
            "en": "Sort the bound-count column of overview/bindetect_results.txt and plot the highest rows.",
        },
        "limitations": {
            "en": "This figure does not use footprint_tf_annotations.tsv. A missing annotation table does not remove it. The ranking covers only the chromosomes in this run.",
        },
        "source_fields": ["bindetect_results.txt name", "motif_id", "*_bound"],
    },
    "motif_bound_distribution": {
        "analysis_stage": "motif",
        "title": {
            "en": "Bound-count distribution across motifs",
        },
        "description": {
            "en": "Histogram of the bound-footprint count, with one observation per motif.",
        },
        "interpretation": {
            "en": "The shape shows whether bound footprints concentrate in a few motifs or spread across many. It is not a second drawing of the top-ranked bars.",
        },
        "generation_method": {
            "en": "Histogram of the bound-count column after the rank chart, and only when the table has more motifs than that chart shows.",
        },
        "limitations": {
            "en": "Each motif contributes one count, including motifs that overlap the same bases. The histogram is omitted when it would repeat the rank chart.",
        },
        "source_fields": ["bindetect_results.txt *_bound"],
    },
    "motif_sequence_logo": {
        "analysis_stage": "motif",
        "title": {
            "en": "Representative motif sequence logo",
        },
        "description": {
            "en": "Sequence logo for one high-count motif. Letter height is the motif model's sequence preference.",
        },
        "interpretation": {
            "en": "The logo is the position-weight matrix. It is not insertion depth and it is not evidence that the motif is bound.",
        },
        "generation_method": {
            "en": "Use the logo PNG already written under TFBS/<motif>/. The summary does not draw a new logo.",
        },
        "limitations": {
            "en": "A TFBS directory without a logo file is not a logo. The panel is omitted unless a PNG for that motif is present.",
        },
        "source_fields": ["TFBS/<motif>/*.png"],
    },
    "motif_score_distribution": {
        "analysis_stage": "motif",
        "title": {
            "en": "Score distribution for one motif",
        },
        "description": {
            "en": "Distribution of the footprint score on bound intervals that carry one motif name.",
        },
        "interpretation": {
            "en": "The values are the caller footprint scores on those intervals. They are not PWM bit scores.",
        },
        "generation_method": {
            "en": "Histogram of footprints.bed column 5 for rows whose name column is that motif.",
        },
        "limitations": {
            "en": "Not drawn when the name column is empty or is not a motif id. The global score histogram remains a separate figure.",
        },
        "source_fields": ["footprints.bed name", "footprints.bed score"],
    },
    "representative_tn5": {
        "analysis_stage": "motif",
        "title": {
            "en": "Highest-scoring footprint, 50 bp each side",
        },
        "description": {
            "en": "Insertion counts at the single highest-scoring footprint, with 50 bp on each side. Other footprint intervals in that window are marked.",
        },
        "interpretation": {
            "en": "The trace is insertion depth at this one locus. A marked interval is another called footprint in the same window. This is not the average shape of all footprints.",
        },
        "generation_method": {
            "en": "Take the first interval in the score ranking, clip its existing depth track to 50 bp on each side, and mark other intervals from footprints.bed that overlap the window.",
        },
        "limitations": {
            "en": "Several intervals can tie for the highest score; the one shown is the first in the ranking. Depth is the existing profile clipped to the window, not a new alignment. The mean of thousands of footprints is a different figure and is not shown here.",
        },
        "source_fields": ["footprints.bed", "top footprint depth"],
    },
    "motif_profile": {
        "analysis_stage": "motif",
        "title": {
            "en": "Motif-centred signal",
        },
        "description": {
            "en": "Mean signal around a motif, either by strand or as footprint-overlapping sites against sites that do not overlap a footprint.",
        },
        "interpretation": {
            "en": "The curve is mean signal at offsets around the motif. It is not a sequence logo and it is not a PWM bit score.",
        },
        "generation_method": {
            "en": "Plot the recorded profile table. summarize_run draws it when that table path is passed in.",
        },
        "limitations": {
            "en": "A motif directory without a profile table does not produce this figure. The manuscript multi-panel pages are not drawn here.",
        },
        "source_fields": ["profile TSV motif", "group", "offset_bp", "mean signal"],
    },
    "group_jaccard": {
        "analysis_stage": "comparison",
        "title": {
            "en": "Group footprint overlap",
        },
        "description": {
            "en": "Pairwise overlap of footprint intervals between groups.",
        },
        "interpretation": {
            "en": "A higher value means more shared bases or shared intervals, depending on which table was drawn. Base-pair Jaccard and interval Jaccard are different quantities.",
        },
        "generation_method": {
            "en": "summarize_run computes base-pair Jaccard from group BEDs. A recorded interval matrix is drawn by plot_interval_jaccard when a class table is also recorded, otherwise by plot_data.",
        },
        "limitations": {
            "en": "Class ellipses are not drawn. The summarize_run heatmap is limited to 20 groups. This is not the small multi-panel manuscript grid.",
        },
        "source_fields": ["group BED intervals", "interval-Jaccard matrix"],
    },
    "mds": {
        "analysis_stage": "comparison",
        "title": {
            "en": "Group distance",
        },
        "description": {
            "en": "Classical MDS of pairwise footprint distance.",
        },
        "interpretation": {
            "en": "Groups that sit closer had a higher Jaccard in the distance that was embedded. The plot does not draw class ellipses.",
        },
        "generation_method": {
            "en": "summarize_run embeds base-pair Jaccard from group BEDs. A recorded coordinate table is a scatter of mds_1 and mds_2.",
        },
        "limitations": {
            "en": "The distance is base-pair Jaccard unless a coordinate table computed another way is supplied.",
        },
        "source_fields": ["group BED intervals", "mds_1", "mds_2"],
    },
    "group_tf": {
        "analysis_stage": "motif",
        "title": {
            "en": "TF occupancy by group",
        },
        "description": {
            "en": "log2 occupancy of a TF in one group versus the other groups.",
        },
        "interpretation": {
            "en": "A higher value means that TF's occupancy is higher in that group than in the other groups in this table. Ties in the displayed subset are broken by name.",
        },
        "generation_method": {
            "en": "summarize_run reads motif-site counts and sets occupancy to bound sites divided by candidate sites. The leave-one-out mean uses only groups where that ratio is defined. A recorded specificity table can be filtered with select_specificity and drawn by plot_data.",
        },
        "limitations": {
            "en": "This is one heatmap. Reference circles and the fourteen-caller manuscript page are not drawn.",
        },
        "source_fields": ["cell_type or group", "tf", "log2_fc_vs_other"],
    },
    "genetic_enrichment": {
        "analysis_stage": "gchromvar",
        "title": {
            "en": "Genetic enrichment",
        },
        "description": {
            "en": "Heatmap of enrichment Z for groups by trait.",
        },
        "interpretation": {
            "en": "A star marks a positive Z whose Benjamini-Hochberg q is below 0.05 among the tests drawn on this figure.",
        },
        "generation_method": {
            "en": "Read the recorded enrichment table and plot it in summarize_run. The score column is z or coefficient_z.",
        },
        "limitations": {
            "en": "q is computed only on the tests that entered this figure. The manuscript LDSC and g-chromVAR scripts are not called by the workflow.",
        },
        "source_fields": ["enrichment table cell_type", "trait", "z or coefficient_z"],
    },
    "depth_metrics": {
        "analysis_stage": "evaluate",
        "title": {
            "en": "Evaluation metrics",
        },
        "description": {
            "en": "Per-TF scores, precision and recall, a caller comparison, and a per-TF heatmap from metrics.json.",
        },
        "interpretation": {
            "en": "A higher AUPRC means a better ranking of the evaluated sites for that metric. It is not a footprint-width distribution.",
        },
        "generation_method": {
            "en": "plot_benchmark reads metrics.json in the recorded evaluate run directory.",
        },
        "limitations": {
            "en": "The workflow does not subsample reads and does not redraw the manuscript accuracy, robustness, and scalability ranks.",
        },
        "source_fields": ["metrics.json", "per-TF metric columns"],
    },
    "footprint_count": {
        "analysis_stage": "caller",
        "title": {"en": "Footprint counts"},
        "description": {
            "en": "Counts of called footprints, including both ends of a cell-type ranking when groups are present.",
        },
        "interpretation": {
            "en": "The height is the number of footprints. It is not a length distribution and it is not a Jaccard overlap.",
        },
        "generation_method": {
            "en": "summarize_run counts intervals in the recorded footprint BED. plot_data draws one bar chart when only a count table is recorded.",
        },
        "limitations": {
            "en": "A recorded run directory without a footprint BED does not invent counts. This is not a manuscript multi-panel page.",
        },
        "source_fields": ["footprints.bed", "interval count"],
    },
    "caller_jaccard": {
        "analysis_stage": "comparison",
        "title": {"en": "Caller comparison"},
        "description": {
            "en": "Heatmap of a prepared caller-by-caller overlap matrix.",
        },
        "interpretation": {
            "en": "A cell is the recorded overlap of that caller pair. The plotter does not compute the matrix.",
        },
        "generation_method": {
            "en": "plot_data draws the recorded matrix with a blank diagonal and a high-percentile colour cap.",
        },
        "limitations": {
            "en": "summarize_run compares caller counts, not caller Jaccard. No matrix file means this figure is blocked.",
        },
        "source_fields": ["caller Jaccard matrix"],
    },
    "upset": {
        "analysis_stage": "comparison",
        "title": {"en": "Set overlap"},
        "description": {
            "en": "Membership of callers on maximal union spans of their footprint intervals.",
        },
        "interpretation": {
            "en": "A caller is a member when its merged intervals overlap the span by at least one base. That is the same overlap used for Jaccard.",
        },
        "generation_method": {
            "en": "plot_upset reads the recorded caller BED list. It does not invent intervals.",
        },
        "limitations": {
            "en": "Fewer than two caller BED paths blocks the figure. This is not a manuscript UpSet page.",
        },
        "source_fields": ["caller BED paths"],
    },
    "lineage_composition": {
        "analysis_stage": "motif",
        "title": {"en": "Lineage composition"},
        "description": {
            "en": "Stacked share of footprint–TF assignments across the recorded groups.",
        },
        "interpretation": {
            "en": "A row with several TFs counts once per TF. Rows with no TF are unannotated.",
        },
        "generation_method": {
            "en": "plot_lineage_composition reads the recorded group annotation table.",
        },
        "limitations": {
            "en": "The no-TF, one-TF, and several-TF bars in summarize_run are a different figure and are not drawn here.",
        },
        "source_fields": ["group annotation table", "TF assignment"],
    },
}


# Workflow category -> catalog id. A category without an entry has no shared explanation.
CATEGORY_FIGURE = {
    "length_ridge": "footprint_length",
    "chromosome_density": "chromosome_counts",
    "position_score": "position_score",
    "motif_bound_rank": "motif_bound_rank",
    "motif_bound_distribution": "motif_bound_distribution",
    "motif_sequence_logo": "motif_sequence_logo",
    "motif_score_distribution": "motif_score_distribution",
    "representative_tn5": "representative_tn5",
    "motif_profile": "motif_profile",
    "group_jaccard": "group_jaccard",
    "mds": "mds",
    "group_tf": "group_tf",
    "genetic_enrichment": "genetic_enrichment",
    "depth_metrics": "depth_metrics",
    "footprint_count": "footprint_count",
    "caller_jaccard": "caller_jaccard",
    "upset": "upset",
    "lineage_composition": "lineage_composition",
}


def figure_ids() -> list[str]:
    return list(_FIGURES)


def explain(figure_id: str, lang: str = "en", *, status: str = "generated",
            source_artifacts: list[str] | None = None) -> dict[str, Any]:
    """Flat metadata for one figure. The text is English."""
    del lang
    row = _FIGURES.get(figure_id)
    if row is None:
        raise KeyError(figure_id)
    language = "en"

    def pick(key: str) -> str:
        value = row[key]
        if isinstance(value, dict):
            return str(value.get(language) or value.get("en") or "")
        return str(value)

    sources = list(source_artifacts) if source_artifacts else list(row["source_fields"])
    return {
        "figure_id": figure_id,
        "analysis_stage": row["analysis_stage"],
        "status": status,
        "title": pick("title"),
        "description": pick("description"),
        "interpretation": pick("interpretation"),
        "source_artifacts": sources,
        "generation_method": pick("generation_method"),
        "limitations": pick("limitations"),
    }


def fields_for_category(category: str) -> dict[str, Any]:
    """Explanation fields shared by the HTML summary, the run report, and the notebook."""
    figure_id = CATEGORY_FIGURE.get(str(category or ""))
    if not figure_id:
        return {}
    info = explain(figure_id)
    return {
        "figure_id": figure_id,
        "description": info["description"],
        "interpretation": info["interpretation"],
        "generation_method": info["generation_method"],
        "limitations": info["limitations"],
        "analysis_stage": info["analysis_stage"],
        "source_artifacts": list(info["source_artifacts"]),
    }
