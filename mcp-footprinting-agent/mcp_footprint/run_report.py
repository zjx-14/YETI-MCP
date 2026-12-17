"""Figure section of a run report, and the legacy render entry.

``render_run_report`` reads one execution record. Figure embedding stays here:
a generated or reused figure is shown only when its recorded file can be read.
This module does not settle figures, scan a directory, or recompute a result.
"""

from __future__ import annotations

import html
import os
import sys
from pathlib import Path
from typing import Any

_VIZ = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "viz"
if str(_VIZ) not in sys.path:
    sys.path.insert(0, str(_VIZ))
import figure_catalog  # noqa: E402

_THEMES: tuple[tuple[str, frozenset[str]], ...] = (
    ("Footprint results", frozenset({
        "footprint_count", "length_ridge", "chromosome_density", "position_score",
    })),
    ("Motif analysis", frozenset({
        "motif_profile", "group_tf", "occupancy_hexbin",
        "motif_bound_rank", "motif_bound_distribution", "motif_score_distribution",
        "motif_sequence_logo", "representative_tn5",
    })),
    ("Group comparison", frozenset({
        "caller_jaccard", "group_jaccard", "mds", "lineage_composition", "upset",
    })),
    ("Benchmark / evaluation", frozenset({"depth_metrics", "runtime_memory"})),
    ("Enrichment", frozenset({"genetic_enrichment"})),
)

_TITLES = {
    "footprint_count": "Footprint counts",
    "length_ridge": "Footprint length",
    "chromosome_density": "Chromosome distribution",
    "position_score": "Footprint score distribution",
    "motif_profile": "Motif profile",
    "motif_bound_rank": "Motifs with the most bound footprints",
    "motif_bound_distribution": "Bound-count distribution across motifs",
    "motif_score_distribution": "Footprint-score distribution for one motif",
    "motif_sequence_logo": "Representative motif sequence logo",
    "representative_tn5": "Highest-scoring footprint, 50 bp each side",
    "group_tf": "TF specificity",
    "occupancy_hexbin": "Occupancy",
    "caller_jaccard": "Caller comparison",
    "group_jaccard": "Group comparison",
    "mds": "Group similarity",
    "lineage_composition": "Lineage composition",
    "upset": "Set overlap",
    "depth_metrics": "Evaluation metrics",
    "runtime_memory": "Runtime and memory",
    "genetic_enrichment": "Genetic enrichment",
    "schematic": "Schematic",
}

_STATUS_LABELS = {
    "generated": "Generated in this workflow",
    "reused": "Reused an existing figure",
    "pending": "Not generated yet",
    "defer": "Waiting for a later stage",
    "failed": "Drawing failed",
    "skip": "Not used for this purpose",
    "not_implemented": "Not implemented",
    "blocked": "Required input is missing",
    "missing": "Recorded figure file is missing",
}

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}


def _explain(category: str) -> dict[str, Any] | None:
    fields = figure_catalog.fields_for_category(category)
    return fields or None


def _paper(row: dict[str, Any], category: str) -> tuple[str, str]:
    from .figure_artifacts import paper_for

    recorded = paper_for(category)
    panel = str(row.get("paper_panel") or recorded.get("paper_panel") or "")
    difference = str(row.get("paper_difference") or recorded.get("paper_difference") or "")
    return panel, difference


def _sources(row: dict[str, Any], info: dict[str, Any] | None) -> list[str]:
    from .notebook_evidence import display_path

    recorded = row.get("source_artifacts")
    if isinstance(recorded, list) and any(str(item).strip() for item in recorded):
        return [display_path(item) for item in recorded if str(item).strip()]
    catalog = (info or {}).get("source_artifacts")
    if isinstance(catalog, list):
        return [display_path(item) for item in catalog if str(item).strip()]
    return []


def figure_section(delivery: dict[str, Any] | None, report_dir: Path) -> dict[str, Any]:
    """Group readable figures by analysis theme. A missing file is not shown as done."""
    rows = _latest_by_category((delivery or {}).get("figures") or [])
    shown: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    skip_count = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = _status(row)
        category = str(row.get("category") or "")
        title = _TITLES.get(category, category or "Figure")
        reason = str(row.get("error") or row.get("reason") or "").strip()
        info = _explain(category)
        description = str(row.get("description") or (info or {}).get("description") or reason)
        interpretation = str(row.get("interpretation") or (info or {}).get("interpretation") or "")
        limitations = str(row.get("limitations") or (info or {}).get("limitations") or "")
        method = str(row.get("generation_method") or (info or {}).get("generation_method") or "")
        stage = str(row.get("analysis_stage") or (info or {}).get("analysis_stage") or "")
        sources = _sources(row, info)
        panel, difference = _paper(row, category)
        path = _readable(row.get("figure"))
        if status in {"generated", "reused"} and path is not None:
            shown.append({
                "category": category,
                "title": title,
                "status": status,
                "status_label": _STATUS_LABELS[status],
                "description": description,
                "interpretation": interpretation,
                "limitations": limitations,
                "generation_method": method,
                "analysis_stage": stage,
                "source_artifacts": sources,
                "paper_panel": panel,
                "paper_difference": difference,
                "path": str(path),
                "source": str(path),
                "link": _link(report_dir, path),
                "embed": path.suffix.lower() in _IMAGE_SUFFIXES,
                "shown": True,
                "heading": title,
                "caption": description,
            })
            continue
        if status == "skip":
            skip_count += 1
            continue
        if status in {"generated", "reused"}:
            status = "missing"
        if status not in _STATUS_LABELS:
            continue
        notes.append({
            "category": category,
            "title": title,
            "status": status,
            "status_label": _STATUS_LABELS[status],
            "reason": reason,
            "description": description,
            "interpretation": interpretation,
            "limitations": limitations,
            "generation_method": method,
            "analysis_stage": stage,
            "source_artifacts": sources,
            "paper_panel": panel,
            "paper_difference": difference,
        })
    themes = []
    used: set[str] = set()
    for theme, categories in _THEMES:
        figures = [fig for fig in shown if fig["category"] in categories]
        if not figures:
            continue
        used.update(fig["category"] for fig in figures)
        themes.append({"title": theme, "figures": figures})
    other = [fig for fig in shown if fig["category"] not in used]
    if other:
        themes.append({"title": "Other", "figures": other})
    return {
        "themes": themes,
        "notes": notes,
        "skip_count": skip_count,
        "figures": shown,
        "files": [fig["path"] for fig in shown],
    }


def render_run_report(manifest: dict[str, Any] | None, state: dict[str, Any] | None,
                      *, report_dir: Path) -> dict[str, str]:
    """Markdown and HTML for one execution record. Neither string is a new analysis."""
    from .execution_record import execution_record_from_state, render_execution_report

    record = execution_record_from_state(manifest, state)
    return render_execution_report(record, report_dir)


def render_figure_markdown(section: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    themes = section.get("themes") or []
    if not themes:
        lines.append("No figures to show.")
    for theme in themes:
        lines.extend(["", f"### {theme['title']}", ""])
        for figure in theme.get("figures") or []:
            lines.extend([f"#### {figure['title']}", "", figure["status_label"], ""])
            if figure.get("description"):
                lines.extend([figure["description"], ""])
            if figure.get("interpretation"):
                lines.extend([figure["interpretation"], ""])
            if figure.get("analysis_stage"):
                lines.extend([f"Stage: {figure['analysis_stage']}", ""])
            if figure.get("generation_method"):
                lines.extend([f"Method: {figure['generation_method']}", ""])
            if figure.get("source_artifacts"):
                lines.extend(["Sources: " + ", ".join(figure["source_artifacts"]), ""])
            if figure.get("paper_panel"):
                lines.extend([f"Paper: {figure['paper_panel']}", ""])
                if figure.get("paper_difference"):
                    lines.extend([figure["paper_difference"], ""])
            if figure.get("limitations"):
                lines.extend([f"Limitations: {figure['limitations']}", ""])
            if figure.get("embed"):
                lines.append(f"![{_alt(figure['title'])}]({figure['link']})")
                lines.append("")
            lines.append(f"[Full-size file]({figure['link']})")
            lines.append("")
    if section.get("notes"):
        lines.extend(["", "Not shown:", ""])
        for note in section["notes"]:
            detail = f" {note['reason']}" if note.get("reason") else ""
            lines.append(f"- {note['title']}: {note['status_label']}.{detail}")
            if note.get("analysis_stage"):
                lines.append(f"  Stage: {note['analysis_stage']}")
            if note.get("generation_method"):
                lines.append(f"  Method: {note['generation_method']}")
            if note.get("source_artifacts"):
                lines.append("  Sources: " + ", ".join(note["source_artifacts"]))
            if note.get("limitations"):
                lines.append(f"  Limitations: {note['limitations']}")
            if note.get("paper_panel"):
                lines.append(f"  Paper: {note['paper_panel']}")
    if section.get("skip_count"):
        count = section["skip_count"]
        noun = "figure is" if count == 1 else "figures are"
        lines.extend(["", f"{count} {noun} not used for this purpose."])
    return lines


def render_figure_html(section: dict[str, Any]) -> str:
    parts: list[str] = []
    themes = section.get("themes") or []
    if not themes:
        parts.append("<p>No figures to show.</p>")
    for theme in themes:
        parts.append(f"<h3>{html.escape(theme['title'])}</h3>")
        for figure in theme.get("figures") or []:
            parts.append("<figure>")
            parts.append(f"<h4>{html.escape(figure['title'])}</h4>")
            parts.append(f"<p>{html.escape(figure['status_label'])}</p>")
            if figure.get("description"):
                parts.append(f"<p>{html.escape(figure['description'])}</p>")
            if figure.get("interpretation"):
                parts.append(f"<p>{html.escape(figure['interpretation'])}</p>")
            if figure.get("analysis_stage"):
                parts.append(f"<p>Stage: {html.escape(figure['analysis_stage'])}</p>")
            if figure.get("generation_method"):
                parts.append(f"<p>Method: {html.escape(figure['generation_method'])}</p>")
            if figure.get("source_artifacts"):
                parts.append("<p>Sources: " + html.escape(", ".join(figure["source_artifacts"])) + "</p>")
            if figure.get("paper_panel"):
                parts.append(f"<p>Paper: {html.escape(figure['paper_panel'])}</p>")
                if figure.get("paper_difference"):
                    parts.append(f"<p>{html.escape(figure['paper_difference'])}</p>")
            if figure.get("limitations"):
                parts.append(f"<p>Limitations: {html.escape(figure['limitations'])}</p>")
            if figure.get("embed"):
                parts.append(
                    f"<img src=\"{html.escape(figure['link'], quote=True)}\" "
                    f"alt=\"{html.escape(figure['title'])}\">"
                )
            parts.append(
                f"<p><a href=\"{html.escape(figure['link'], quote=True)}\">Full-size file</a></p>"
            )
            parts.append("</figure>")
    if section.get("notes"):
        parts.append("<p>Not shown:</p><ul>")
        for note in section["notes"]:
            detail = f" {note['reason']}" if note.get("reason") else ""
            extra = []
            if note.get("analysis_stage"):
                extra.append(f"Stage: {note['analysis_stage']}")
            if note.get("generation_method"):
                extra.append(f"Method: {note['generation_method']}")
            if note.get("source_artifacts"):
                extra.append("Sources: " + ", ".join(note["source_artifacts"]))
            if note.get("limitations"):
                extra.append(f"Limitations: {note['limitations']}")
            if note.get("paper_panel"):
                extra.append(f"Paper: {note['paper_panel']}")
            suffix = (" " + " ".join(extra)) if extra else ""
            parts.append(
                "<li>" + html.escape(f"{note['title']}: {note['status_label']}.{detail}{suffix}") + "</li>"
            )
        parts.append("</ul>")
    if section.get("skip_count"):
        count = section["skip_count"]
        noun = "figure is" if count == 1 else "figures are"
        parts.append(f"<p>{count} {noun} not used for this purpose.</p>")
    return "\n".join(parts)


def _latest_by_category(rows: list[Any]) -> list[dict[str, Any]]:
    """Keep the last delivery record for each category. One record is one figure."""
    order: list[str] = []
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        category = str(row.get("category") or "")
        if category not in latest:
            order.append(category)
        latest[category] = row
    return [latest[category] for category in order]


def _status(row: dict[str, Any]) -> str:
    execution = str(row.get("execution") or "")
    decision = str(row.get("decision") or "")
    if execution in {"generated", "reused"}:
        return execution
    if execution == "failed":
        return "failed"
    if decision == "defer":
        return "defer"
    if decision == "not_implemented":
        return "not_implemented"
    if decision == "skip":
        return "skip"
    if decision == "blocked":
        return "blocked"
    if execution == "pending" or decision == "ready":
        return "pending"
    return decision or execution or "pending"


def _readable(value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text)
    try:
        if path.is_file() and path.stat().st_size > 0:
            return path
    except OSError:
        return None
    return None


def _link(report_dir: Path, path: Path) -> str:
    try:
        return Path(os.path.relpath(path.resolve(), Path(report_dir).resolve())).as_posix()
    except (OSError, ValueError):
        return path.name


def _alt(title: str) -> str:
    return title.replace("[", "(").replace("]", ")")
