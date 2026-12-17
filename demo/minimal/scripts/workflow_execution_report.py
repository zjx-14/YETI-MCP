"""Retired demo execution report.

Demo runners no longer call this module. Autopilot publishes ``RUN_REPORT.md``
and ``RUN_REPORT.html`` from the execution record. The functions remain for
their unit tests and are not a production renderer.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}
_LINK_ONLY_SUFFIXES = {".pdf"}
_SKIP_DIRS = {"logs", "log", "tmp", "temp", ".cache", "__pycache__"}
_CORE_NAMES = {
    "footprints.bed",
    "footprints_scored.bed",
    "footprints.bed.gz",
    "footprint_tf_annotations.tsv",
    "stats.json",
    "metrics.json",
}
_CONFIG_KEYS = (
    "assay",
    "sample",
    "cell_line",
    "cell_type",
    "genome",
    "strategy",
    "goal",
    "objective",
    "caller",
    "preset",
    "chroms",
    "scope_mode",
    "peaks_source",
)
_BUCKET_LABELS = (
    ("environment", "Environment / container preparation"),
    ("input", "Input preparation"),
    ("reference", "Reference preparation"),
    ("planning", "Planning"),
    ("analysis", "Analysis / footprint calling"),
    ("collection", "Result collection"),
    ("report", "Report generation"),
)
_SUMMARY_KEYS = (
    "n_footprints",
    "footprint_count",
    "n_peaks",
    "n_tfs",
    "n_records",
    "n_motifs",
)
_RECORDED_PANEL_KEYS = ("n_total", "n_cells", "n_traits", "n_stars", "n_sites")
_ABS_PATH = re.compile(r"(?:/[\w.+@=-]+){2,}")
_PRIVATE_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_PRIVATE_HOST = re.compile(r"\b[\w.-]+\.(?:local|internal|lan|cluster)\b", re.IGNORECASE)
_SPECIAL_MARKERS = (
    "hard resource",
    "was not applied",
    "no caller",
    "not ranked",
    "fallback",
    "override",
    "insufficient",
    "gpu availability was not confirmed",
    "unrecognized objective",
    "no frozen benchmark",
    "partial evidence",
    "outside that band",
    "excluded",
    "was not scored",
)


def select_trace_rows(
    trace: list[dict[str, Any]],
    *,
    own_prefix: str | None = None,
    shared_prefixes: list[str] | None = None,
    exclude_prefixes: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split one session trace into this execution and shared setup.

    Rows under ``exclude_prefixes`` belong to other executions and are dropped.
    """
    excludes = tuple(prefix for prefix in (exclude_prefixes or []) if prefix)
    shared_list = [prefix for prefix in (shared_prefixes or []) if prefix]
    own_rows: list[dict[str, Any]] = []
    shared_rows: list[dict[str, Any]] = []
    for row in trace:
        step = str(row.get("step") or "")
        if excludes and step.startswith(excludes):
            continue
        if own_prefix and step.startswith(own_prefix):
            own_rows.append(row)
            continue
        if any(step.startswith(prefix) for prefix in shared_list):
            shared_rows.append(row)
            continue
        if not own_prefix and not shared_list:
            own_rows.append(row)
    return own_rows, shared_rows


def stages_from_rows(
    own_rows: list[dict[str, Any]],
    shared_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate tool rows into stage durations.

    The returned seconds are stage durations. They are not an elapsed time.
    Shared rows stay marked so the report does not add them to this execution.
    """
    grouped: dict[tuple[str, bool], float] = {}
    for shared, rows in ((False, own_rows), (True, shared_rows or [])):
        for row in rows:
            key = (_row_bucket(row), shared)
            grouped[key] = grouped.get(key, 0.0) + float(row.get("seconds") or 0)
    labels = dict(_BUCKET_LABELS)
    stages = []
    for bucket, label in _BUCKET_LABELS:
        for shared in (False, True):
            seconds = grouped.get((bucket, shared))
            if not seconds:
                continue
            stages.append({
                "bucket": bucket,
                "label": labels[bucket],
                "seconds": round(seconds, 3),
                "shared": shared,
            })
    return stages


def decision_from_recommendation(
    recommended: dict[str, Any] | None,
    *,
    strategy: str | None = None,
    caller: str | None = None,
) -> dict[str, Any]:
    """Fields that describe the decision this execution used.

    Generic scoring prose is not copied. A rationale is returned only for a
    condition that changed the choice.
    """
    recommended = recommended or {}
    selected = caller or recommended.get("suggested_caller")
    row = _selected_row(recommended, selected, strategy)
    preference = recommended.get("preference") if isinstance(recommended.get("preference"), dict) else {}
    estimate = {}
    evidence = row.get("evidence") if isinstance(row, dict) else None
    if isinstance(evidence, dict) and isinstance(evidence.get("resource_estimate"), dict):
        estimate = evidence["resource_estimate"]
    score = row.get("preference_score") if isinstance(row, dict) else None
    return {
        "caller": selected,
        "preset": preference.get("preset"),
        "weights": preference.get("weights") if isinstance(preference.get("weights"), dict) else None,
        "preference_score": score,
        "estimated_wall": _estimate_text(estimate.get("wall"), "h"),
        "estimated_memory": _estimate_text(estimate.get("memory"), "GiB"),
        "rationale": _special_rationale(recommended),
    }


def assemble_execution(
    *,
    run_id: str,
    status: str,
    workflow_seconds: float,
    trace: list[dict[str, Any]] | None = None,
    recommendation: dict[str, Any] | None = None,
    assay: str | None = None,
    sample: str | None = None,
    genome: str | None = None,
    reference_scope: str | None = None,
    strategy: str | None = None,
    caller: str | None = None,
    objective: str | None = None,
    completed_at: str | None = None,
    own_prefix: str | None = None,
    shared_prefixes: list[str] | None = None,
    exclude_prefixes: list[str] | None = None,
    trace_path: str | None = None,
    output_dir: str | None = None,
    limitations: list[str] | None = None,
    config_snapshot: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    reference_assets: list[str] | None = None,
    result_hints: list[dict[str, Any]] | None = None,
    failures: list[str] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build the report payload for one execution from its own records."""
    decision = decision_from_recommendation(recommendation, strategy=strategy, caller=caller)
    own_rows, shared_rows = select_trace_rows(
        list(trace or []),
        own_prefix=own_prefix,
        shared_prefixes=shared_prefixes,
        exclude_prefixes=exclude_prefixes,
    )
    stage_rows = stages_from_rows(own_rows, shared_rows)
    trace_warnings, trace_failures = _issue_lines(own_rows + shared_rows)
    noted = list(warnings or [])
    noted.extend(trace_warnings)
    failed = list(failures or [])
    failed.extend(trace_failures)
    return {
        "run_id": run_id,
        "status": status,
        "assay": assay,
        "sample": sample,
        "genome": genome,
        "reference_scope": reference_scope,
        "strategy": strategy,
        "caller": decision.get("caller") or caller,
        "objective": objective,
        "preset": decision.get("preset"),
        "weights": decision.get("weights"),
        "preference_score": decision.get("preference_score"),
        "estimated_wall": decision.get("estimated_wall"),
        "estimated_memory": decision.get("estimated_memory"),
        "rationale": decision.get("rationale") or [],
        "completed_at": completed_at,
        "workflow_seconds": float(workflow_seconds),
        "stages": stage_rows,
        "warnings": noted,
        "failures": failed,
        "output_dir": output_dir,
        "result_hints": list(result_hints or []),
        "limitations": [str(item) for item in (limitations or []) if str(item).strip()],
        "config_snapshot": dict(config_snapshot or {}),
        "provenance": dict(provenance or {}),
        "reference_assets": [str(item) for item in (reference_assets or []) if str(item).strip()],
        "trace_path": trace_path,
    }


def build_report_view(payload: dict[str, Any], *, report_dir: Path) -> dict[str, Any]:
    """One content model for Markdown, HTML, and the documentation export."""
    output_dir = Path(payload["output_dir"]) if payload.get("output_dir") else None
    results = _analysis_results(output_dir, payload.get("result_hints") or [])
    figure_section = _attached_figure_section(payload, report_dir)
    if figure_section is None:
        figures, skipped_figures = _figures(output_dir, report_dir)
    else:
        figures = list(figure_section.get("figures") or [])
        skipped_figures = []
    trace = payload.get("trace_path")
    return {
        "overview": _overview_rows(payload),
        "decision": _decision_rows(payload),
        "estimate_note": bool(payload.get("estimated_wall") or payload.get("estimated_memory")),
        "rationale": [str(item).strip() for item in (payload.get("rationale") or []) if str(item).strip()],
        "timing": _timing_rows(payload),
        "stages": list(payload.get("stages") or []),
        "warnings": [str(item).strip() for item in (payload.get("warnings") or []) if str(item).strip()],
        "failures": [str(item).strip() for item in (payload.get("failures") or []) if str(item).strip()],
        "trace_link": _link(report_dir, str(trace)) if trace else None,
        "results": results,
        "result_overview": _result_overview(payload, results, figures),
        "figures": figures,
        "figure_section": figure_section,
        "skipped_figures": skipped_figures,
        "provenance": _provenance_rows(payload, report_dir),
        "limitations": [str(item) for item in (payload.get("limitations") or []) if str(item).strip()],
    }


def write_workflow_report(payload: dict[str, Any], report_path: Path) -> str:
    """Write the Markdown report. A standard execution report also gets HTML."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    view = build_report_view(payload, report_dir=report_path.parent)
    text = render_markdown(view)
    report_path.write_text(text, encoding="utf-8")
    if report_path.name == "WORKFLOW_REPORT.md":
        report_path.with_suffix(".html").write_text(render_html(view), encoding="utf-8")
    return text


def render_workflow_report(payload: dict[str, Any], *, report_path: Path) -> str:
    return render_markdown(build_report_view(payload, report_dir=report_path.parent))


def render_markdown(view: dict[str, Any]) -> str:
    lines = [
        "# Workflow Execution Report",
        "",
        "## Run overview",
        "",
        *_kv_table(view["overview"]),
        "",
        "## Agent decision",
        "",
        *_kv_table(view["decision"]),
    ]
    if view.get("estimate_note"):
        lines.extend([
            "",
            "Estimated wall time and peak memory come from the recommendation. "
            "They are not measured durations or memory from this execution.",
        ])
    if view.get("rationale"):
        lines.extend(["", "Selection notes:"])
        lines.extend(f"- {item}" for item in view["rationale"])
    lines.extend([
        "",
        "## Execution summary",
        "",
        *_kv_table(view["timing"]),
        "",
        "Total elapsed is the measured wall clock for this execution. "
        "Stage durations below are components or shared setup. They are not added into the elapsed time.",
        "",
        "| Stage | Duration | Scope |",
        "| --- | --- | --- |",
    ])
    stages = view.get("stages") or []
    if stages:
        for row in stages:
            scope = "shared setup; not added to elapsed" if row.get("shared") else "this execution"
            lines.append(f"| {row['label']} | {_seconds(row['seconds'])} | {scope} |")
    else:
        lines.append("| — | — | — |")
    if view.get("warnings"):
        lines.extend(["", "Warnings:"])
        lines.extend(f"- {item}" for item in view["warnings"])
    else:
        lines.extend(["", "Warnings: none recorded."])
    if view.get("failures"):
        lines.extend(["", "Failures:"])
        lines.extend(f"- {item}" for item in view["failures"])
    if view.get("trace_link"):
        lines.extend(["", f"Detailed tool trace: `{view['trace_link']}`"])
    lines.extend(["", "## Results and generated visualizations", "", "### Results overview", ""])
    lines.extend(_kv_table(view["result_overview"]))
    lines.extend([
        "",
        "Execution completion and result validation are separate. "
        "A completed execution is not by itself a validated result.",
        "",
        "### Analysis results",
        "",
    ])
    lines.extend(_result_table(view["results"]))
    lines.extend(["", "### Generated figures", ""])
    if view.get("figure_section") is not None:
        from mcp_footprint.run_report import render_figure_markdown

        lines.extend(render_figure_markdown(view["figure_section"]))
    else:
        if not view.get("figures"):
            lines.append("No figures generated.")
        for figure in view.get("figures") or []:
            lines.extend(["", f"#### {figure['heading']}", "", figure["caption"], ""])
            if figure.get("description"):
                lines.extend([figure["description"], ""])
            if figure.get("embed"):
                lines.extend([f"![{_alt(figure['caption'])}]({figure['link']})", ""])
            lines.append(f"[Full-size file]({figure['link']})")
            if figure.get("related"):
                lines.extend(["", f"Related: {figure['related']}"])
            lines.append("")
    if view.get("skipped_figures"):
        lines.append("Skipped or failed figures:")
        lines.extend(f"- {item}" for item in view["skipped_figures"])
    lines.extend(["", "## Provenance and limitations", ""])
    if view.get("provenance"):
        lines.extend(_kv_table(view["provenance"]))
    else:
        lines.append("No run-specific provenance was recorded.")
    lines.extend(["", "Limitations:"])
    if view.get("limitations"):
        lines.extend(f"- {item}" for item in view["limitations"])
    else:
        lines.append("- No run-specific limitations were recorded.")
    lines.append("")
    return "\n".join(lines)


def export_docs_report(payload: dict[str, Any], destination: Path) -> Path:
    """Write a Markdown report and figure copies for the existing docs tree.

    The repository documents execution notes in Markdown. This export uses that
    format. It writes only under ``destination`` and does not publish the page
    or edit a documentation index.
    """
    destination.mkdir(parents=True, exist_ok=True)
    view = build_report_view(payload, report_dir=destination)
    figure_dir = destination / "figures"
    used: set[str] = set()
    for figure in view["figures"]:
        source = Path(str(figure.get("source") or ""))
        if not source.is_file():
            continue
        flat = _docs_figure_name(source, used)
        figure_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, figure_dir / flat)
        figure["link"] = f"figures/{flat}"
        figure["source"] = ""
    view["trace_link"] = None
    if payload.get("trace_path"):
        view["provenance"] = [
            row for row in view["provenance"]
            if row[0] != "Trace log"
        ]
        view["provenance"].append((
            "Trace log",
            "Local execution trace is omitted from this documentation export.",
        ))
    _sanitize_view(view)
    text = render_markdown(view)
    out = destination / "execution_report.md"
    out.write_text(text, encoding="utf-8")
    return out


def _overview_rows(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    return [
        ("Run ID", payload.get("run_id")),
        ("Status", payload.get("status")),
        ("Assay / sample", _join_pair(payload.get("assay"), payload.get("sample"))),
        ("Genome", payload.get("genome")),
        ("Reference scope", payload.get("reference_scope")),
        ("Caller", payload.get("caller")),
        ("Strategy", payload.get("strategy")),
        ("Completed", payload.get("completed_at")),
    ]


def _decision_rows(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    return [
        ("Objective", payload.get("objective")),
        ("Strategy", payload.get("strategy")),
        ("Caller", payload.get("caller")),
        ("Preset", payload.get("preset")),
        ("Preference score", _plain(payload.get("preference_score"))),
        ("Preference weights", _weights(payload.get("weights"))),
        ("Estimated wall time", payload.get("estimated_wall")),
        ("Estimated peak memory", payload.get("estimated_memory")),
    ]


def _timing_rows(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    workflow = round(float(payload.get("workflow_seconds") or 0), 3)
    stages = list(payload.get("stages") or [])
    env_inside = round(sum(
        float(row["seconds"]) for row in stages
        if row.get("bucket") == "environment" and not row.get("shared")
    ), 3)
    env_shared = round(sum(
        float(row["seconds"]) for row in stages
        if row.get("bucket") == "environment" and row.get("shared")
    ), 3)
    rows: list[tuple[str, Any]] = []
    if env_inside:
        rows.append((
            "Environment preparation",
            f"{_seconds(env_inside)} (included in the workflow elapsed; not added again)",
        ))
    if env_shared:
        rows.append((
            "Environment preparation",
            f"{_seconds(env_shared)} (shared or outside this execution; not added to elapsed)",
        ))
    if not env_inside and not env_shared:
        rows.append(("Environment preparation", "not recorded"))
    rows.append(("Workflow execution", f"{_seconds(workflow)} (measured wall clock)"))
    rows.append(("Total elapsed", f"{_seconds(workflow)} (measured wall clock)"))
    return rows


def _result_overview(
    payload: dict[str, Any],
    results: list[dict[str, Any]],
    figures: list[dict[str, Any]],
) -> list[tuple[str, Any]]:
    recorded = [
        f"{row['label']}: {row['records']}"
        for row in results
        if isinstance(row.get("records"), int)
    ]
    validations = []
    for row in results:
        if row.get("validation_status"):
            validations.append(f"{row['label']}: {row['validation_status']}")
        elif row.get("validation"):
            validations.append(f"{row['label']}: {row['validation']}")
    summaries = [f"{row['label']}: {row['summary']}" for row in results if row.get("summary")]
    rows: list[tuple[str, Any]] = [
        ("Execution status", payload.get("status") or "not recorded"),
        ("Core result files", str(len(results)) if results else "none found"),
        ("Recorded records", ", ".join(recorded) if recorded else "not recorded"),
        ("Result validation", "; ".join(validations) if validations else "not recorded"),
        ("Generated figures", str(len([fig for fig in figures if fig.get("embed") or fig.get("link")]))),
    ]
    if summaries:
        rows.append(("Existing result summaries", "; ".join(summaries)))
    warning_count = len([item for item in (payload.get("warnings") or []) if str(item).strip()])
    failure_count = len([item for item in (payload.get("failures") or []) if str(item).strip()])
    if warning_count:
        rows.append(("Warnings", str(warning_count)))
    if failure_count:
        rows.append(("Failures", str(failure_count)))
    return rows


def _result_table(results: list[dict[str, Any]]) -> list[str]:
    if not results:
        return ["No core result files were found."]
    lines = [
        "| File | Format | Records | Size | Validation |",
        "| --- | --- | --- | --- | --- |",
    ]
    notes: list[str] = []
    for row in results:
        records = row["records"] if isinstance(row.get("records"), int) else "not recorded"
        lines.append("| " + " | ".join([
            _cell(row["label"]),
            _cell(row.get("format") or "—"),
            _cell(records),
            _cell(row.get("size") or "—"),
            _cell(row.get("validation_status") or row.get("validation") or "not recorded"),
        ]) + " |")
        if row.get("summary"):
            notes.append(f"{row['label']}: {row['summary']}")
    if notes:
        lines.extend(["", *notes])
    return lines


def _provenance_rows(payload: dict[str, Any], report_dir: Path) -> list[tuple[str, Any]]:
    provenance = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
    rows: list[tuple[str, Any]] = []
    if payload.get("caller"):
        version = provenance.get("caller_version")
        rows.append(("Caller", f"{payload['caller']} {version}".strip() if version else payload["caller"]))
    containers = provenance.get("containers") if isinstance(provenance.get("containers"), list) else []
    for image in containers:
        if not isinstance(image, dict):
            continue
        name = image.get("name") or image.get("id")
        digest = image.get("digest")
        if name or digest:
            shown = " ".join(str(part) for part in (name, digest) if part)
            rows.append(("Container", shown))
    if payload.get("reference_assets"):
        rows.append(("Reference assets", "; ".join(payload["reference_assets"])))
    config_bits = []
    snapshot = payload.get("config_snapshot") if isinstance(payload.get("config_snapshot"), dict) else {}
    for key in _CONFIG_KEYS:
        value = snapshot.get(key)
        if value is None or value == "":
            continue
        config_bits.append(f"{key}={_one_line(value)}")
    if config_bits:
        rows.append(("Run configuration", "; ".join(config_bits)))
    trace = payload.get("trace_path")
    if trace:
        rows.append(("Trace log", _link(report_dir, str(trace))))
    return rows


def _analysis_results(output_dir: Path | None, hints: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    if output_dir is not None and output_dir.is_dir():
        for path in sorted(output_dir.rglob("*")):
            if not path.is_file() or not _inside(path, output_dir) or _skipped(path, output_dir):
                continue
            if path.name not in _CORE_NAMES:
                continue
            found[str(path.resolve())] = _result_from_file(path)
    for hint in hints:
        if not isinstance(hint, dict) or not hint.get("path"):
            continue
        path = Path(str(hint["path"]))
        if not path.is_file():
            continue
        key = str(path.resolve())
        row = found.get(key) or _result_from_file(path)
        if hint.get("records") is not None:
            row["records"] = hint["records"]
        if hint.get("validation_status"):
            row["validation_status"] = _one_line(hint["validation_status"])
        if hint.get("validation"):
            row["validation"] = _one_line(hint["validation"])
        if hint.get("summary"):
            row["summary"] = _one_line(hint["summary"])
        found[key] = row
    return list(found.values())


def _figures(output_dir: Path | None, report_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    if output_dir is None or not output_dir.is_dir():
        return [], []
    manifest = _load_manifest(output_dir)
    captions = _caption_index(manifest)
    skipped = _skipped_figures(manifest)
    discovered: list[Path] = []
    seen: set[str] = set()
    for raw in manifest.get("figures") or []:
        path = _resolve_figure(raw, output_dir)
        if path is None:
            _note_missing_figure(raw, skipped)
            continue
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        discovered.append(path)
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or not _inside(path, output_dir) or _skipped(path, output_dir):
            continue
        if path.suffix.lower() not in _IMAGE_SUFFIXES | _LINK_ONLY_SUFFIXES:
            continue
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        discovered.append(path)
    figures = []
    generated_stems = {path.stem for path in discovered}
    for path in discovered:
        meta = captions.get(path.name) or captions.get(path.stem) or {}
        caption = str(meta.get("caption") or path.stem.replace("_", " "))
        description = _figure_description(meta, caption)
        figures.append({
            "name": path.name,
            "heading": str(meta.get("title") or path.name),
            "caption": caption,
            "description": description,
            "link": _link(report_dir, str(path)),
            "embed": path.suffix.lower() in _IMAGE_SUFFIXES,
            "related": meta.get("related"),
            "source": str(path),
        })
    visible_skipped = []
    for item in skipped:
        panel = item.split(":", 1)[0].strip()
        if panel and panel in generated_stems:
            continue
        visible_skipped.append(item)
    return figures, visible_skipped


def _attached_figure_section(payload: dict[str, Any], report_dir: Path) -> dict[str, Any] | None:
    """Use the settled figure delivery when the workflow recorded one.

    Without that record, the report keeps discovering figures in the output
    directory. The delivery path does not draw.
    """
    delivery = payload.get("figure_delivery")
    if not isinstance(delivery, dict):
        return None
    pkg = Path(__file__).resolve().parents[3] / "mcp-footprinting-agent"
    if str(pkg) not in sys.path:
        sys.path.insert(0, str(pkg))
    from mcp_footprint.run_report import figure_section

    return figure_section(delivery, report_dir)


def _load_manifest(output_dir: Path) -> dict[str, Any]:
    for candidate in (output_dir / "results_summary" / "manifest.json", output_dir / "manifest.json"):
        if not candidate.is_file():
            continue
        try:
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(loaded, dict):
            return loaded
    return {}


def _caption_index(manifest: dict[str, Any]) -> dict[str, dict[str, str]]:
    index: dict[str, dict[str, str]] = {}
    panels = manifest.get("panels") if isinstance(manifest.get("panels"), dict) else {}
    for key, info in panels.items():
        if not isinstance(info, dict):
            continue
        caption = info.get("caption") or info.get("title") or str(key).replace("_", " ")
        entry = _figure_meta_entry(info, str(caption))
        index[str(key)] = entry
        index[f"{key}.png"] = entry
    for raw in manifest.get("figures") or []:
        if not isinstance(raw, dict):
            continue
        name = Path(str(raw.get("path") or raw.get("file") or "")).name
        if not name or not (raw.get("caption") or raw.get("title") or raw.get("description")):
            continue
        caption = str(raw.get("caption") or raw.get("title") or Path(name).stem.replace("_", " "))
        index[name] = _figure_meta_entry(raw, caption)
        index[Path(name).stem] = index[name]
    return index


def _figure_meta_entry(info: dict[str, Any], caption: str) -> dict[str, str]:
    entry: dict[str, str] = {"caption": caption}
    if info.get("title"):
        entry["title"] = str(info["title"])
    if info.get("description"):
        entry["description"] = str(info["description"])
    related = info.get("related") or info.get("table")
    if related:
        entry["related"] = _one_line(related)
    recorded = []
    for key in _RECORDED_PANEL_KEYS:
        value = info.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            recorded.append(f"{key}={value}")
    if recorded:
        entry["recorded"] = "Recorded " + ", ".join(recorded) + "."
    return entry


def _figure_description(meta: dict[str, str], caption: str) -> str | None:
    """Use an existing description or recorded counts. Do not invent one."""
    text = str(meta.get("description") or "").strip()
    if text and text != caption:
        return text
    recorded = str(meta.get("recorded") or "").strip()
    if recorded and recorded != caption:
        return recorded
    return None


def _skipped_figures(manifest: dict[str, Any]) -> list[str]:
    lines = []
    for item in manifest.get("skipped") or []:
        if not isinstance(item, dict):
            continue
        panel = str(item.get("panel") or "").strip()
        reason = str(item.get("reason") or "").strip()
        status = str(item.get("status") or "").strip().lower()
        if not panel or not reason:
            continue
        if status and status not in {"skipped", "failed", ""}:
            continue
        prefix = "Failed" if status == "failed" else "Skipped"
        lines.append(f"{panel}: {prefix}: {reason}")
    return lines


def _note_missing_figure(raw: Any, skipped: list[str]) -> None:
    if not isinstance(raw, dict):
        return
    status = str(raw.get("status") or "").strip().lower()
    reason = str(raw.get("reason") or "").strip()
    name = Path(str(raw.get("path") or raw.get("file") or raw.get("name") or "")).stem
    if status in {"skipped", "failed"} and reason and name:
        prefix = "Failed" if status == "failed" else "Skipped"
        skipped.append(f"{name}: {prefix}: {reason}")


def _resolve_figure(raw: Any, output_dir: Path) -> Path | None:
    if isinstance(raw, dict):
        text = str(raw.get("path") or raw.get("file") or "")
    else:
        text = str(raw or "")
    if not text:
        return None
    path = Path(text)
    if path.is_file() and _inside(path, output_dir) and not _skipped(path, output_dir):
        return path
    name = path.name
    if not name:
        return None
    matches = [
        candidate
        for candidate in output_dir.rglob(name)
        if candidate.is_file() and _inside(candidate, output_dir) and not _skipped(candidate, output_dir)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _result_from_file(path: Path) -> dict[str, Any]:
    facts = _json_facts(path)
    row = {
        "label": path.name,
        "format": path.suffix.lstrip(".").lower() or "file",
        "records": _record_count(path),
        "size": _size(path.stat().st_size),
        "path": str(path),
    }
    row.update(facts)
    return row


def _json_facts(path: Path) -> dict[str, str]:
    """Copy numeric fields and validation text that the result file already stores."""
    if path.suffix.lower() != ".json" or path.stat().st_size > 1_000_000:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    bits = []
    for key in _SUMMARY_KEYS:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            bits.append(f"{key}={value}")
    if bits:
        out["summary"] = "Recorded " + ", ".join(bits) + "."
    status = data.get("validation_status")
    if isinstance(status, str) and status.strip():
        out["validation_status"] = status.strip()
    elif isinstance(data.get("validation"), str) and data["validation"].strip():
        out["validation"] = data["validation"].strip()
    return out


def _record_count(path: Path) -> int | None:
    if path.stat().st_size > 20_000_000:
        return None
    suffix = path.suffix.lower()
    if suffix not in {".bed", ".tsv", ".csv", ".narrowpeak"} and not path.name.endswith(".narrowPeak"):
        return None
    count = 0
    header = suffix in {".tsv", ".csv"}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip() or line.startswith("#"):
                    continue
                if header:
                    header = False
                    continue
                count += 1
    except OSError:
        return None
    return count


def _row_bucket(row: dict[str, Any]) -> str:
    """Group one trace row for the report. The tool trace file keeps the raw steps."""
    tool = str(row.get("tool") or "")
    step = str(row.get("step") or "")
    if tool in {"pull_container_images", "pull_images_for_caller", "check_run_readiness"}:
        return "environment"
    if (
        tool in {"ensure_hint_rgtdata", "ensure_references", "build_peakseq_mapdir"}
        or "build_peakseq_mapdir" in step
        or "fimo" in step
        or "reference" in step
    ):
        return "reference"
    if (
        tool in {"install_example_dataset", "install_demo_package", "install_singlecell_resources"}
        or step.startswith("data/")
        or step.startswith("assets/")
        or "inspect_inputs" in step
        or "pseudobulk" in step
        or "peak_calling" in step
    ):
        return "input"
    if tool == "collect_results":
        return "collection"
    if tool in {"analyze_footprints", "summarize_run"} or "summarize_run" in step or "analyze_footprints" in step:
        return "report"
    if (
        tool in {"submit_job", "job_status", "prepare_run", "run_downstream"}
        or "job_wait" in step
        or "prepare_run" in step
        or "run_downstream" in step
    ):
        return "analysis"
    return "planning"


def _selected_row(recommended: dict[str, Any], caller: Any, strategy: str | None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    groups = recommended.get("strategy_groups")
    if isinstance(groups, dict) and strategy:
        grouped = groups.get(strategy)
        if isinstance(grouped, dict):
            rows.extend(row for row in (grouped.get("recommendations") or []) if isinstance(row, dict))
        elif isinstance(grouped, list):
            rows.extend(row for row in grouped if isinstance(row, dict))
    rows.extend(row for row in (recommended.get("recommendations") or []) if isinstance(row, dict))
    for row in rows:
        if caller and row.get("caller") == caller:
            return row
    if len(rows) == 1:
        return rows[0]
    return {}


def _special_rationale(recommended: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    excluded = recommended.get("excluded") or []
    if excluded:
        rendered = []
        for item in excluded:
            if isinstance(item, dict):
                name = str(item.get("caller") or item.get("name") or "").strip()
                reason = str(item.get("reason") or "").strip()
                rendered.append(f"{name}: {reason}".strip(": "))
            elif str(item).strip():
                rendered.append(str(item).strip())
        if rendered:
            notes.append("Excluded callers: " + "; ".join(rendered))
    gpu = recommended.get("gpu_dependent") or []
    if gpu:
        names = []
        for item in gpu:
            if isinstance(item, dict) and item.get("caller"):
                names.append(str(item["caller"]))
            elif str(item).strip():
                names.append(str(item).strip())
        if names:
            notes.append(
                "GPU-required callers were held out because GPU availability was not confirmed: "
                + ", ".join(names)
            )
    partial = recommended.get("partial_evidence") or []
    if partial:
        notes.append("Callers with incomplete evidence were not ranked with the complete set.")
    tied = recommended.get("tied_callers") or []
    if tied and not recommended.get("suggested_caller"):
        notes.append("No single caller was selected. Tied callers: " + ", ".join(str(name) for name in tied))
    for sentence in _sentences(str(recommended.get("explanation") or "")):
        lowered = sentence.lower()
        if lowered.startswith("estimated "):
            continue
        if any(marker in lowered for marker in _SPECIAL_MARKERS):
            notes.append(sentence)
    deduped: list[str] = []
    seen: set[str] = set()
    for note in notes:
        key = note.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(note)
    return deduped


def _issue_lines(rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    failures: list[str] = []
    for row in rows:
        step = row.get("step") or row.get("tool") or "stage"
        if row.get("skipped"):
            warnings.append(f"Skipped stage: {step}")
        elif row.get("ok") is False:
            failures.append(f"Failed stage: {step}")
    return warnings, failures


def _estimate_text(block: Any, unit: str) -> str | None:
    if not isinstance(block, dict):
        return None
    value = block.get("value")
    if value is None:
        value = block.get("ranking_value")
    if value is None:
        return None
    detail = block.get("provenance") or block.get("status") or "estimated"
    tier = block.get("downsampling_tier")
    if tier:
        detail = f"{detail}, tier {tier}"
    return f"{value} {unit} ({detail})"


def _sentences(text: str) -> list[str]:
    parts: list[str] = []
    for chunk in text.replace("\n", " ").split(". "):
        sentence = chunk.strip().strip(".")
        if sentence:
            parts.append(sentence + ".")
    return parts


def _weights(weights: Any) -> str | None:
    if not isinstance(weights, dict) or not weights:
        return None
    return ", ".join(f"{key}={weights[key]}" for key in weights)


def _kv_table(rows: list[tuple[str, Any]]) -> list[str]:
    visible = [(label, value) for label, value in rows if value is not None and str(value).strip()]
    if not visible:
        return ["No fields recorded."]
    lines = ["| | |", "| --- | --- |"]
    for label, value in visible:
        lines.append(f"| {label} | {_cell(value)} |")
    return lines


def _join_pair(left: Any, right: Any) -> str | None:
    parts = [str(part).strip() for part in (left, right) if part is not None and str(part).strip()]
    return " / ".join(parts) if parts else None


def _plain(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def _seconds(value: float) -> str:
    text = f"{float(value):.3f}".rstrip("0").rstrip(".")
    return f"{text} s"


def _size(nbytes: int) -> str:
    value = float(nbytes)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{int(nbytes)} B"


def _link(report_dir: Path, target: str) -> str:
    path = Path(target)
    if not path.is_absolute():
        return path.as_posix()
    try:
        return Path(os.path.relpath(path, report_dir)).as_posix()
    except ValueError:
        return path.as_posix()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _skipped(path: Path, root: Path) -> bool:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return True
    if any(part in _SKIP_DIRS for part in relative.parts[:-1]):
        return True
    name = path.name
    return name.startswith(".") or name.endswith(".tmp") or name.endswith(".partial")


def _cell(value: Any) -> str:
    return _one_line(value).replace("|", "\\|")


def _one_line(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _alt(caption: str) -> str:
    return caption.replace("[", "(").replace("]", ")")


def render_html(view: dict[str, Any]) -> str:
    """Standalone report. CSS is embedded. Figure files stay beside the report."""
    parts = [
        "<!DOCTYPE html>",
        "<html lang=\"en\">",
        "<head>",
        "<meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
        "<title>Workflow Execution Report</title>",
        "<style>",
        _HTML_CSS,
        "</style>",
        "</head>",
        "<body>",
        "<h1>Workflow Execution Report</h1>",
        "<h2>Run overview</h2>",
        _html_pairs(view["overview"]),
        "<h2>Agent decision</h2>",
        _html_pairs(view["decision"]),
    ]
    if view.get("estimate_note"):
        parts.append(
            "<p>Estimated wall time and peak memory come from the recommendation. "
            "They are not measured durations or memory from this execution.</p>"
        )
    if view.get("rationale"):
        parts.append("<p>Selection notes:</p>")
        parts.append(_html_list(view["rationale"]))
    parts.extend([
        "<h2>Execution summary</h2>",
        _html_pairs(view["timing"]),
        "<p>Total elapsed is the measured wall clock for this execution. "
        "Stage durations below are components or shared setup. "
        "They are not added into the elapsed time.</p>",
        _html_stages(view.get("stages") or []),
    ])
    if view.get("warnings"):
        parts.append("<p>Warnings:</p>")
        parts.append(_html_list(view["warnings"]))
    else:
        parts.append("<p>Warnings: none recorded.</p>")
    if view.get("failures"):
        parts.append("<p>Failures:</p>")
        parts.append(_html_list(view["failures"]))
    if view.get("trace_link"):
        parts.append(f"<p>Detailed tool trace: {_html_code(view['trace_link'])}</p>")
    parts.extend([
        "<h2>Results and generated visualizations</h2>",
        "<h3>Results overview</h3>",
        _html_pairs(view["result_overview"]),
        "<p>Execution completion and result validation are separate. "
        "A completed execution is not by itself a validated result.</p>",
        "<h3>Analysis results</h3>",
        _html_results(view["results"]),
        "<h3>Generated figures</h3>",
    ])
    if view.get("figure_section") is not None:
        from mcp_footprint.run_report import render_figure_html

        parts.append(render_figure_html(view["figure_section"]))
    else:
        if not view.get("figures"):
            parts.append("<p>No figures generated.</p>")
        for figure in view.get("figures") or []:
            parts.append("<figure>")
            parts.append(f"<h4>{html.escape(figure['heading'])}</h4>")
            if figure.get("embed"):
                parts.append(
                    f"<img src=\"{html.escape(figure['link'], quote=True)}\" "
                    f"alt=\"{html.escape(figure['caption'])}\">"
                )
            parts.append(f"<figcaption>{html.escape(figure['caption'])}</figcaption>")
            if figure.get("description"):
                parts.append(f"<p>{html.escape(figure['description'])}</p>")
            parts.append(
                f"<p><a href=\"{html.escape(figure['link'], quote=True)}\">Full-size file</a></p>"
            )
            if figure.get("related"):
                parts.append(f"<p>Related: {html.escape(figure['related'])}</p>")
            parts.append("</figure>")
    if view.get("skipped_figures"):
        parts.append("<p>Skipped or failed figures:</p>")
        parts.append(_html_list(view["skipped_figures"]))
    parts.append("<h2>Provenance and limitations</h2>")
    if view.get("provenance"):
        parts.append(_html_pairs(view["provenance"]))
    else:
        parts.append("<p>No run-specific provenance was recorded.</p>")
    parts.append("<p>Limitations:</p>")
    if view.get("limitations"):
        parts.append(_html_list(view["limitations"]))
    else:
        parts.append("<p>No run-specific limitations were recorded.</p>")
    parts.extend(["</body>", "</html>", ""])
    return "\n".join(parts)


_HTML_CSS = """
html { background: #fff; color-scheme: light; }
body { font: 17px/1.55 Georgia, "Iowan Old Style", "Palatino Linotype", serif;
       background: #fff; color: #1c1c1c; max-width: 920px; margin: 2rem auto; padding: 0 1.25rem; }
h1, h2, h3, h4 { font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; color: #14213d; }
h1 { font-size: 1.7rem; margin-bottom: 0.4rem; }
h2 { font-size: 1.2rem; margin-top: 2rem; border-bottom: 1px solid #d9d9d9; padding-bottom: 0.25rem; }
h3 { font-size: 1.05rem; margin-top: 1.4rem; }
table { border-collapse: collapse; width: 100%; margin: 0.6rem 0 1rem; font-size: 0.95rem;
        table-layout: fixed; }
th, td { border: 1px solid #d9d9d9; padding: 0.35rem 0.55rem; text-align: left; vertical-align: top;
         overflow-wrap: anywhere; }
th { background: #f6f6f6; color: #1c1c1c; }
td { background: #fff; color: #1c1c1c; }
figure { margin: 1.4rem 0 1.8rem; }
img { max-width: 100%; height: auto; }
figcaption { margin-top: 0.45rem; color: #333; }
code { font-size: 0.92em; overflow-wrap: anywhere; }
@media (max-width: 640px) {
  body { margin: 1rem auto; padding: 0 0.8rem; }
  table { font-size: 0.88rem; }
}
"""


def _html_pairs(rows: list[tuple[str, Any]]) -> str:
    visible = [(label, value) for label, value in rows if value is not None and str(value).strip()]
    if not visible:
        return "<p>No fields recorded.</p>"
    body = []
    for label, value in visible:
        body.append(
            "<tr><th>" + html.escape(str(label)) + "</th><td>"
            + html.escape(_one_line(value)) + "</td></tr>"
        )
    return "<table><tbody>" + "".join(body) + "</tbody></table>"


def _html_list(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in items) + "</ul>"


def _html_code(value: str) -> str:
    return f"<code>{html.escape(value)}</code>"


def _html_stages(stages: list[dict[str, Any]]) -> str:
    rows = ["<tr><th>Stage</th><th>Duration</th><th>Scope</th></tr>"]
    if not stages:
        rows.append("<tr><td>—</td><td>—</td><td>—</td></tr>")
    for row in stages:
        scope = "shared setup; not added to elapsed" if row.get("shared") else "this execution"
        rows.append(
            "<tr><td>" + html.escape(str(row["label"])) + "</td><td>"
            + html.escape(_seconds(row["seconds"])) + "</td><td>"
            + html.escape(scope) + "</td></tr>"
        )
    return "<table>" + "".join(rows) + "</table>"


def _html_results(results: list[dict[str, Any]]) -> str:
    if not results:
        return "<p>No core result files were found.</p>"
    rows = ["<tr><th>File</th><th>Format</th><th>Records</th><th>Size</th><th>Validation</th></tr>"]
    notes = []
    for row in results:
        records = row["records"] if isinstance(row.get("records"), int) else "not recorded"
        validation = row.get("validation_status") or row.get("validation") or "not recorded"
        rows.append("<tr>" + "".join(
            f"<td>{html.escape(_one_line(value))}</td>"
            for value in (row["label"], row.get("format") or "—", records, row.get("size") or "—", validation)
        ) + "</tr>")
        if row.get("summary"):
            notes.append(f"{row['label']}: {row['summary']}")
    html_notes = "".join(f"<p>{html.escape(note)}</p>" for note in notes)
    return "<table>" + "".join(rows) + "</table>" + html_notes


def _docs_figure_name(source: Path, used: set[str]) -> str:
    flat = "__".join(source.parts[-3:]) if len(source.parts) >= 3 else source.name
    flat = re.sub(r"[^A-Za-z0-9._-]", "_", flat)
    if flat not in used:
        used.add(flat)
        return flat
    stem = Path(flat).stem
    suffix = Path(flat).suffix
    n = 2
    while f"{stem}-{n}{suffix}" in used:
        n += 1
    name = f"{stem}-{n}{suffix}"
    used.add(name)
    return name


def _sanitize_view(view: dict[str, Any]) -> None:
    for key in ("overview", "decision", "timing", "result_overview", "provenance"):
        view[key] = [(_sanitize_text(label), _sanitize_text(value)) for label, value in view.get(key) or []]
    for key in ("rationale", "warnings", "failures", "skipped_figures", "limitations"):
        view[key] = [_sanitize_text(item) for item in view.get(key) or []]
    if view.get("trace_link"):
        view["trace_link"] = _sanitize_text(view["trace_link"])
    for row in view.get("results") or []:
        for field in ("label", "summary", "validation", "validation_status"):
            if row.get(field):
                row[field] = _sanitize_text(row[field])
    for figure in view.get("figures") or []:
        for field in ("heading", "caption", "description", "related", "link"):
            if figure.get(field):
                figure[field] = _sanitize_text(figure[field])
    section = view.get("figure_section")
    if isinstance(section, dict):
        for note in section.get("notes") or []:
            for field in ("title", "status_label", "reason"):
                if note.get(field):
                    note[field] = _sanitize_text(note[field])


def _sanitize_text(value: Any) -> str:
    text = _one_line(value)

    def path_name(match: re.Match[str]) -> str:
        tail = match.group(0).rstrip("/").split("/")[-1]
        return tail or "[local path]"

    text = _ABS_PATH.sub(path_name, text)

    def ip_name(match: re.Match[str]) -> str:
        parts = match.group(0).split(".")
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            return match.group(0)
        if any(part < 0 or part > 255 for part in numbers):
            return match.group(0)
        if numbers[0] in {10, 127} or (numbers[0] == 192 and numbers[1] == 168) or (
            numbers[0] == 172 and 16 <= numbers[1] <= 31
        ):
            return "[private address]"
        return match.group(0)

    text = _PRIVATE_IP.sub(ip_name, text)
    return _PRIVATE_HOST.sub("[private host]", text)


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
