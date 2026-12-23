"""Paper figure scripts from the benchmark repo's ``analysis/`` tree.

Three figures the advisor knows how to draw — `method_overview`, `accuracy_robustness_scalability`,
and the LDSC / g-chromVAR enrichment heatmaps — by running the paper's own scripts
**unchanged** inside the `biotools` image. This module only decides the argv, the
output directory, and which files to collect; it reads no project data itself, so
it is testable without containers.

``analysis_root`` is that ``analysis/`` tree on the execution host
(``paths.analysis_root`` in the config, ``FOOTPRINT_MCP_ANALYSIS_ROOT`` to override).
The scripts are run from there, not copied, so a figure edited in the benchmark repo
is the figure the advisor draws.

Every script here writes into ``--out-dir``; the two method-overview scripts also
copy into the paper directory by default, which is disabled with ``--no-paper-copy``
because the advisor writes under ``runs_root`` and must not touch the paper tree.
"""

from __future__ import annotations

import fnmatch
import shlex
from dataclasses import dataclass, field
from typing import Sequence

ANALYSIS_ROOT_HINT = (
    "Set paths.analysis_root in the config (or FOOTPRINT_MCP_ANALYSIS_ROOT) to the "
    "benchmark repo's analysis/ tree on the execution host, e.g. "
    "/…/benchmark/analysis. It is bind-mounted into the container automatically."
)

# ---------------------------------------------------------------------------
# method_overview
# ---------------------------------------------------------------------------

METHOD_OVERVIEW_TABLE_SCRIPT = "plot_property_table.py"
METHOD_OVERVIEW_HEATMAP_SCRIPT = "plot_occupancy_heatmap.py"
#: Variants and which script produces each.
METHOD_OVERVIEW_VARIANTS: tuple[str, ...] = (
    "table", "visual", "agnostic_heatmap", "informed_heatmap",
)
_METHOD_OVERVIEW_VARIANT_SCRIPT = {
    "table": METHOD_OVERVIEW_TABLE_SCRIPT,
    "visual": METHOD_OVERVIEW_TABLE_SCRIPT,
    "agnostic_heatmap": METHOD_OVERVIEW_HEATMAP_SCRIPT,
    "informed_heatmap": METHOD_OVERVIEW_HEATMAP_SCRIPT,
}
#: Default input table, relative to analysis_root (overridable with ``tsv=``).
METHOD_OVERVIEW_TSV = "extended/all/method_overview/method_property_table.tsv"

_HEATMAP_STEM = {
    "agnostic_heatmap": "method_overview_agnostic_heatmap",
    "informed_heatmap": "method_overview_informed_heatmap",
}


def _method_overview_files(variants: Sequence[str]) -> list[str]:
    out: list[str] = []
    for v in variants:
        if v in ("table", "visual"):
            stem = f"method_overview_{v}"
            out += [f"{stem}.{ext}" for ext in ("pdf", "png", "svg")]
        else:
            stem = _HEATMAP_STEM[v]
            for suffix in ("", "_boxed", "_open", "_legend"):
                out += [f"{stem}{suffix}.{ext}" for ext in ("pdf", "png", "svg")]
    return out


# ---------------------------------------------------------------------------
# caller ranks: accuracy, robustness, scalability, integrated_score
# ---------------------------------------------------------------------------

ACCURACY_ROBUSTNESS_SCALABILITY_SCRIPT = "dnase_figure2_square_heatmap/plot_rank_heatmap.py"
ACCURACY_ROBUSTNESS_SCALABILITY_ASSAYS: tuple[str, ...] = ("dnase", "atac", "scatac", "deaminase")
#: One entry per figure variant the script writes. The script always writes all of
#: them; this list selects which are reported and downloaded.
#: ``stripe`` is the labelled panel, ``ai`` the unstriped 80 mm Illustrator panel.
ACCURACY_ROBUSTNESS_SCALABILITY_VARIANTS: tuple[str, ...] = (
    "stripe", "notext", "notext_all", "nostripe",
    "notext_nostripe", "notext_all_nostripe", "ai",
)
_AI_WIDTH_MM = 80
#: variant -> (filename suffix, extensions)
_ACCURACY_ROBUSTNESS_SCALABILITY_STEMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "stripe": ("", ("pdf", "png")),
    "notext": ("_notext", ("pdf", "png")),
    "notext_all": ("_notext_all", ("pdf", "png")),
    "nostripe": ("_nostripe", ("pdf", "png")),
    "notext_nostripe": ("_notext_nostripe", ("pdf", "png")),
    "notext_all_nostripe": ("_notext_all_nostripe", ("pdf", "png")),
    # The AI panel is vector-only: the helper writes .pdf and .svg, never a .png.
    "ai": (f"_nostripe_notext_ai_{_AI_WIDTH_MM}mm", ("pdf", "svg")),
}

#: Standalone legends written by a legend-only run (each .pdf + .png).
_ACCURACY_ROBUSTNESS_SCALABILITY_LEGEND_STEMS: tuple[str, ...] = (
    "accuracy_robustness_scalability_legend_score",
    "accuracy_robustness_scalability_legend_score_notext",
    "accuracy_robustness_scalability_legend_ranking_arrow",
    "accuracy_robustness_scalability_legend_ranking_arrow_notext",
) + tuple(
    f"accuracy_robustness_scalability_legend_ranking_{cat}{suffix}"
    for cat in ("accuracy", "robustness", "scalability", "overall")
    for suffix in ("", "_notext")
)


def _accuracy_robustness_scalability_files(prefix: str, variants: Sequence[str]) -> tuple[list[str], list[str]]:
    """(required, optional) filenames for a heatmap run of ``prefix``.

    The AI legend is written only by a full (non-replot) run, so it is optional.
    """
    base = f"{prefix}_accuracy_robustness_scalability_heatmap"
    required: list[str] = []
    for v in variants:
        suffix, exts = _ACCURACY_ROBUSTNESS_SCALABILITY_STEMS[v]
        required += [f"{base}{suffix}.{ext}" for ext in exts]
    optional = [f"accuracy_robustness_scalability_legend_score_notext_{_AI_WIDTH_MM}mm.{ext}"
                for ext in ("pdf", "png")]
    return required, optional


def _accuracy_robustness_scalability_legend_files() -> list[str]:
    return [f"{stem}.{ext}" for stem in _ACCURACY_ROBUSTNESS_SCALABILITY_LEGEND_STEMS
            for ext in ("pdf", "png")]


# ---------------------------------------------------------------------------
# LDSC / g-chromVAR enrichment
# ---------------------------------------------------------------------------

GWAS_HINT_SCRIPT = "hint_gwas_enrichment_heatmaps/plot_enrichment_heatmap.py"
GWAS_SCBENCHMARK_SCRIPT = "hint_gwas_enrichment_heatmaps/plot_enrichment_from_runs.py"
GWAS_MULTIMETHOD_SCRIPT = "hint_gwas_enrichment_heatmaps/plot_enrichment_multimethod.py"
GWAS_BOXPLOT_SCRIPT = "hint_gwas_enrichment_heatmaps/plot_enrichment_boxplot.py"

#: ``kind`` -> the script that draws it.
GWAS_KINDS: dict[str, str] = {
    "ldsc": GWAS_HINT_SCRIPT,
    "gchromvar": GWAS_HINT_SCRIPT,
    "pvalue": GWAS_HINT_SCRIPT,
    "scbenchmark": GWAS_SCBENCHMARK_SCRIPT,
    "multimethod": GWAS_MULTIMETHOD_SCRIPT,
    "boxplot": GWAS_BOXPLOT_SCRIPT,
}
_GWAS_HINT_KINDS = ("ldsc", "gchromvar", "pvalue")
_GWAS_REP_SUFFIX = {
    "ldsc": "_ldsc_enrichment_heatmap",
    "gchromvar": "_gchromvar_enrichment_heatmap",
    "pvalue": "_ldsc_pvalue_heatmap",
}


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PaperFigureCommand:
    """One script invocation: relative script path, quoted argv, where it writes."""

    label: str
    script: str
    argv: str                 # shell fragment, already quoted
    out_dir: str
    #: Filenames (fnmatch patterns allowed) expected under ``out_dir``.
    files: tuple[str, ...] = ()
    #: Filenames collected when present, but not required for ``ok``.
    optional: tuple[str, ...] = ()
    variant: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _bad(values: Sequence[str], allowed: Sequence[str], what: str) -> str | None:
    unknown = [v for v in values if v not in allowed]
    if unknown:
        return (f"unknown {what} {', '.join(sorted(set(unknown)))}; "
                f"choose from {', '.join(allowed)}")
    return None


def plan_method_overview(
    *,
    analysis_root: str,
    out_dir: str,
    variants: Sequence[str] | None = None,
    tsv: str | None = None,
    refresh_tsv: bool = False,
) -> tuple[list[PaperFigureCommand], list[str], list[str]]:
    """Plan the method-overview table / visual / occupancy heatmaps.

    Returns (commands, errors, warnings). ``table``+``visual`` come from one script run
    and the two heatmap variants from another, so each script runs at most once.
    """
    wanted = list(variants or METHOD_OVERVIEW_VARIANTS)
    err = _bad(wanted, METHOD_OVERVIEW_VARIANTS, "variant")
    if err:
        return [], [err], []
    tsv_path = tsv or f"{analysis_root.rstrip('/')}/{METHOD_OVERVIEW_TSV}"

    commands: list[PaperFigureCommand] = []
    table_variants = [v for v in wanted if v in ("table", "visual")]
    if table_variants:
        argv = [
            f"-o {shlex.quote(out_dir)}",
            f"--tsv {shlex.quote(tsv_path)}",
            "--no-paper-copy",
        ]
        commands.append(PaperFigureCommand(
            label="method_overview_table",
            script=METHOD_OVERVIEW_TABLE_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=tuple(_method_overview_files(table_variants)),
        ))

    heat_variants = [v for v in wanted if v in _HEATMAP_STEM]
    if heat_variants:
        cohort = "both" if len(heat_variants) == 2 else heat_variants[0].split("_")[0]
        argv = [
            f"-o {shlex.quote(out_dir)}",
            f"--tsv {shlex.quote(tsv_path)}",
            f"--cohort {cohort}",
            "--no-paper-copy",
        ]
        if not refresh_tsv:
            # Refresh would rewrite the input TSV in place; the analysis tree is
            # normally read-only for the advisor, so this is opt-in.
            argv.append("--no-tsv-refresh")
        commands.append(PaperFigureCommand(
            label="method_overview_heatmap",
            script=METHOD_OVERVIEW_HEATMAP_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=tuple(_method_overview_files(heat_variants)),
        ))
    return commands, [], []


def plan_accuracy_robustness_scalability(
    *,
    analysis_root: str,
    out_dir: str,
    assays: Sequence[str] | None = None,
    variants: Sequence[str] | None = None,
    runs_root: str | None = None,
    replot_from_metrics: bool = True,
    nostripe_only: bool = False,
    legend_only: bool = False,
    include_tools: Sequence[str] | None = None,
    exclude_tools: Sequence[str] | None = None,
    cohort: str | None = None,
    pack: str | None = None,
) -> tuple[list[PaperFigureCommand], list[str], list[str]]:
    """Plan the accuracy, robustness, scalability, and Integrated Score rank panel, one script run per assay.

    ``replot_from_metrics=True`` (the default) rebuilds from the
    ``{assay}_accuracy_robustness_scalability_metrics.tsv`` already in ``out_dir`` and needs no
    pipeline_runs; otherwise ``runs_root`` is scanned for the pipeline results.
    """
    wanted_assays = list(assays or ("dnase",))
    err = _bad(wanted_assays, ACCURACY_ROBUSTNESS_SCALABILITY_ASSAYS, "assay")
    if err:
        return [], [err], []
    wanted = list(variants or ACCURACY_ROBUSTNESS_SCALABILITY_VARIANTS)
    err = _bad(wanted, ACCURACY_ROBUSTNESS_SCALABILITY_VARIANTS, "variant")
    if err:
        return [], [err], []
    if not replot_from_metrics and not runs_root:
        return [], ["runs_root is required unless replot_from_metrics=True"], []

    common: list[str] = ["--product accuracy_robustness_scalability"]
    if not legend_only:
        common.append("--replot-from-metrics" if replot_from_metrics else
                      f"--runs-root {shlex.quote(runs_root or '')}")
    if nostripe_only:
        common.append("--nostripe-only")
    if cohort:
        common.append(f"--cohort {shlex.quote(cohort)}")
    if pack:
        common.append(f"--pack {shlex.quote(pack)}")
    if include_tools:
        common.append("--include-tools " + " ".join(shlex.quote(t) for t in include_tools))
    if exclude_tools:
        common.append("--exclude-tools " + " ".join(shlex.quote(t) for t in exclude_tools))

    commands: list[PaperFigureCommand] = []
    for assay in wanted_assays:
        argv = common + [f"--assay {shlex.quote(assay)}",
                         f"--out-dir {shlex.quote(out_dir)}"]
        if legend_only:
            argv.append("--legend-only")
            required, optional = _accuracy_robustness_scalability_legend_files(), []
        else:
            required, optional = _accuracy_robustness_scalability_files(assay, wanted)
        commands.append(PaperFigureCommand(
            label=f"accuracy_robustness_scalability[{assay}]",
            script=ACCURACY_ROBUSTNESS_SCALABILITY_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=tuple(required),
            optional=tuple(optional),
            variant=assay,
        ))
    return commands, [], []


def plan_gwas_enrichment(
    *,
    analysis_root: str,
    out_dir: str,
    kinds: Sequence[str] | None = None,
    ldsc_dir: str | None = None,
    gchromvar_dir: str | None = None,
    expectations_tsv: str | None = None,
    replicates: Sequence[str] | None = None,
    sig_p: float | None = None,
    data_dir: str | None = None,
    runs_root: str | None = None,
    include_tools: Sequence[str] | None = None,
    cohort: str | None = None,
) -> tuple[list[PaperFigureCommand], list[str], list[str]]:
    """Plan the LDSC / g-chromVAR enrichment figures.

    ``ldsc``/``gchromvar``/``pvalue`` are three panels of one run of the RGT-HINT
    enrichment script, so that script runs once and the requested filenames are
    collected. ``scbenchmark``/``multimethod``/``boxplot`` are separate scripts.

    Returns (commands, errors, warnings).
    """
    wanted = list(kinds or ("ldsc", "gchromvar"))
    err = _bad(wanted, tuple(GWAS_KINDS), "kind")
    if err:
        return [], [err], []

    commands: list[PaperFigureCommand] = []
    hint_kinds = [k for k in wanted if k in _GWAS_HINT_KINDS]
    warnings: list[str] = []
    if hint_kinds:
        if not ldsc_dir:
            return [], ["ldsc_dir is required for kinds ldsc/gchromvar/pvalue"], []
        argv = [
            f"--ldsc-dir {shlex.quote(ldsc_dir)}",
            f"--out-dir {shlex.quote(out_dir)}",
        ]
        if gchromvar_dir:
            argv.append(f"--gchromvar-dir {shlex.quote(gchromvar_dir)}")
        elif "gchromvar" in hint_kinds:
            return [], ["gchromvar_dir is required for kind gchromvar"], []
        if expectations_tsv:
            argv.append(f"--expectations-tsv {shlex.quote(expectations_tsv)}")
        for rep in replicates or []:
            argv.append(f"--replicate {shlex.quote(rep)}")
        if sig_p is not None:
            argv.append(f"--sig-p {float(sig_p)}")
        # Replicate slugs are discovered from ldsc_dir, so the per-set filenames are
        # matched by pattern; the legend is always written.
        files = [f"*{_GWAS_REP_SUFFIX[k]}.{ext}"
                 for k in hint_kinds for ext in ("pdf", "png")]
        files += [f"*hint_gwas_enrichment_legend.{ext}" for ext in ("pdf", "png")]
        commands.append(PaperFigureCommand(
            label="gwas_enrichment[hint]",
            script=GWAS_HINT_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=tuple(files),
        ))
        if not replicates:
            warnings.append(
                "replicates were not given, so the script discovers them from "
                "ldsc_dir. Pass replicate=[...] to draw a specific one."
            )

    if "scbenchmark" in wanted:
        if not runs_root:
            return [], ["runs_root is required for kind scbenchmark"], []
        argv = [f"--runs-root {shlex.quote(runs_root)}",
                f"--out-dir {shlex.quote(out_dir)}"]
        if sig_p is not None:
            argv.append(f"--sig-p {float(sig_p)}")
        if cohort:
            argv.append(f"--cohort {shlex.quote(cohort)}")
        if include_tools:
            argv.append("--include-tools "
                        + " ".join(shlex.quote(t) for t in include_tools))
        commands.append(PaperFigureCommand(
            label="gwas_enrichment[scbenchmark]",
            script=GWAS_SCBENCHMARK_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=("*enrichment_heatmap.pdf", "*enrichment_heatmap.png"),
        ))

    if "multimethod" in wanted:
        if not data_dir:
            return [], ["data_dir is required for kind multimethod"], []
        commands.append(PaperFigureCommand(
            label="gwas_enrichment[multimethod]",
            script=GWAS_MULTIMETHOD_SCRIPT,
            argv=f"--data-dir {shlex.quote(data_dir)} --out-dir {shlex.quote(out_dir)}",
            out_dir=out_dir,
            files=("*enrichment_heatmap.pdf", "*enrichment_heatmap.png"),
        ))

    if "boxplot" in wanted:
        if not runs_root:
            return [], ["runs_root is required for kind boxplot"], []
        argv = [f"--runs-root {shlex.quote(runs_root)}",
                f"--out-dir {shlex.quote(out_dir)}"]
        if expectations_tsv:
            argv.append(f"--expectations-tsv {shlex.quote(expectations_tsv)}")
        commands.append(PaperFigureCommand(
            label="gwas_enrichment[boxplot]",
            script=GWAS_BOXPLOT_SCRIPT,
            argv=" ".join(argv),
            out_dir=out_dir,
            files=("*enrichment*.pdf", "*enrichment*.png"),
        ))
    return commands, [], warnings


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def match_files(listing: str, patterns: Sequence[str]) -> list[str]:
    """Basenames from ``ls -1`` output matching any fnmatch pattern (sorted, deduped)."""
    names = [ln.strip() for ln in (listing or "").splitlines() if ln.strip()]
    out: list[str] = []
    for name in names:
        base = name.rsplit("/", 1)[-1]
        if any(fnmatch.fnmatch(base, pat) for pat in patterns):
            if base not in out:
                out.append(base)
    return sorted(out)


def missing_files(found: Sequence[str], patterns: Sequence[str]) -> list[str]:
    """Patterns that matched nothing — a figure set that was not produced."""
    return [pat for pat in patterns if not match_files("\n".join(found), [pat])]


def script_path(analysis_root: str, script: str) -> str:
    return f"{analysis_root.rstrip('/')}/{script}"


def container_command(analysis_root: str, script: str, argv: str) -> str:
    """Py3 command line to run a paper script inside the container."""
    return f"python3 {shlex.quote(script_path(analysis_root, script))} {argv}".strip()
