"""Write one Jupyter notebook from an execution record.

Called by ``publish_execution_report`` after Markdown and HTML succeed.
A failure here is recorded on ``notebook_report`` and does not change the
run status. The notebook is a report of recorded evidence. Building it does
not call a caller, a container, or a scheduler.
"""

from __future__ import annotations

import hashlib
import html
import json
import shutil
from pathlib import Path
from typing import Any, Callable

from .execution_record import NOT_RECORDED, _invoke_writer, _local_writer, utc_now
from .notebook_evidence import (
    TEMPLATE_VERSION,
    display_path,
    evidence_json,
    normalize_report_evidence,
    redact_text,
    redaction_findings,
    refresh_summary,
    status_class,
)

_TEMPLATE = Path(__file__).resolve().parent / "templates" / "run_report_notebook.json"
_PHASE_LOOP_EXCERPT = """\
# File: mcp-footprinting-agent/mcp_footprint/workflow_autopilot.py
# Function: run_autopilot_from_manifest
# Git commit: not recorded on this execution record.
# This excerpt identifies the engine that already ran the phases.
# Read the Docs does not execute this cell.
                    out = _phase_runner(phase)
                commit_phase(state, phase, out, open_mono, unit_id=unit_id)
                delivery = _settle_phase_figures(cfg, active["manifest"], phase, out)
                    _publish_run_report(ex, manifest, state)
"""
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}


def generate_notebook_report(
    execution_record: dict[str, Any] | None,
    output_dir: str | Path,
    *,
    writer: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Write ``notebook/report.ipynb`` beside the Markdown report.

    The returned object is the notebook delivery record. ``ok`` False means
    the notebook was not delivered. It does not describe the analysis.
    """
    report_dir = Path(output_dir)
    notebook_dir = report_dir / "notebook"
    try:
        template = json.loads(_TEMPLATE.read_text(encoding="utf-8"))
        evidence = normalize_report_evidence(execution_record)
        _copy_figures(evidence, notebook_dir)
        refresh_summary(evidence)
        diagram_error = _write_text(
            writer,
            notebook_dir / "assets" / "diagrams" / "workflow.svg",
            _workflow_svg(evidence),
        )
        notebook = _notebook(template, evidence, diagram_ready=diagram_error is None)
        payload = redact_text(
            json.dumps(notebook, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        )
        findings = redaction_findings(payload)
        if findings:
            return {
                "ok": False,
                "status": "failed",
                "error": "notebook redaction check failed: " + ", ".join(findings),
            }
        ipynb_path = notebook_dir / "report.ipynb"
        write_error = _write_text(writer, ipynb_path, payload)
        if write_error:
            return {"ok": False, "status": "failed", "error": write_error}
        metadata = {
            "template_version": template.get("template_version") or TEMPLATE_VERSION,
            "execution_id": evidence["run"]["execution_id"],
            "notebook": "report.ipynb",
            "notebook_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            "generated_at": utc_now(),
            "volatile_fields": ["generated_at"],
            "notebook_status": "generated",
            "diagram": "assets/diagrams/workflow.svg" if diagram_error is None else NOT_RECORDED,
            "diagram_error": diagram_error,
            "figures": [row["link"] for row in evidence["figures"]["shown"]],
            "redaction": "absolute paths, addresses, and credential-like values are removed",
        }
        meta_error = _write_text(
            writer,
            notebook_dir / "metadata.json",
            json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        )
        if meta_error:
            return {"ok": False, "status": "failed", "error": meta_error, "path": str(ipynb_path)}
        return {
            "ok": True,
            "status": "generated",
            "path": str(ipynb_path),
            "metadata_path": str(notebook_dir / "metadata.json"),
            "error": None,
        }
    except Exception as exc:
        return {"ok": False, "status": "failed", "error": str(exc)}


def stage_notebook_for_docs(
    notebook_dir: str | Path,
    destination: str | Path,
    *,
    catalog_path: str | Path | None = None,
    run_id: str,
    title: str,
    source_note: str,
) -> dict[str, Any]:
    """Copy one notebook into a docs tree after a redaction check.

    Generation and publication are separate. ``publish_execution_report`` does
    not call this function.
    """
    source = Path(notebook_dir)
    findings = _scan_tree(source)
    if findings:
        return {"ok": False, "error": "redaction check failed", "findings": findings}
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        target = dest / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    if catalog_path is not None:
        _update_catalog(Path(catalog_path), run_id=run_id, title=title, source_note=source_note)
    return {"ok": True, "path": str(dest), "findings": []}


def _write_text(writer: Callable[..., Any] | None, path: Path, text: str) -> str | None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    if writer is None:
        _local_writer(str(path), text)
        return None
    return _invoke_writer(writer, str(path), text)


def _copy_figures(evidence: dict[str, Any], notebook_dir: Path) -> None:
    shown: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    used: set[str] = set()
    for job in evidence["figures"]["jobs"]:
        if not job.get("shown"):
            withheld.append(_public_figure(job, link=""))
            continue
        source = Path(str(job.get("source") or ""))
        suffix = source.suffix.lower()
        if suffix not in _IMAGE_SUFFIXES or not source.is_file():
            missing = dict(job)
            missing["shown"] = False
            missing["status"] = "missing"
            missing["status_class"] = status_class("missing")
            withheld.append(_public_figure(missing, link=""))
            continue
        name = _asset_name(job, suffix, used)
        dest = notebook_dir / "assets" / "figures" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        before = source.read_bytes()
        shutil.copyfile(source, dest)
        if source.read_bytes() != before:
            raise RuntimeError(f"figure copy modified the original file: {source.name}")
        link = f"assets/figures/{name}"
        shown.append(_public_figure(job, link=link))
    evidence["figures"]["shown"] = shown
    evidence["figures"]["withheld"] = withheld


def _public_figure(job: dict[str, Any], *, link: str) -> dict[str, Any]:
    unit = job.get("unit_id")
    title = str(job.get("title") or "Figure")
    if unit:
        title = f"{unit}: {title}"
    return {
        "unit_id": unit or NOT_RECORDED,
        "category": job.get("category") or "figure",
        "title": title,
        "status": job.get("status") or NOT_RECORDED,
        "status_class": job.get("status_class") or status_class(job.get("status")),
        "caption": job.get("caption") or title,
        "description": job.get("description") or "",
        "interpretation": job.get("interpretation") or "",
        "limitations": job.get("limitations") or "",
        "analysis_stage": job.get("analysis_stage") or "",
        "generation_method": job.get("generation_method") or "",
        "source_artifacts": [display_path(item) for item in (job.get("source_artifacts") or [])],
        "paper_panel": job.get("paper_panel") or "",
        "paper_difference": job.get("paper_difference") or "",
        "reason": job.get("reason") or "",
        "recorded_execution": job.get("recorded_execution") or "",
        "recorded_decision": job.get("recorded_decision") or "",
        "link": link,
        "embed": bool(link) and bool(job.get("embed")),
    }


def _asset_name(job: dict[str, Any], suffix: str, used: set[str]) -> str:
    unit = str(job.get("unit_id") or "").strip()
    category = str(job.get("category") or "figure")
    stem = f"{unit}_{category}" if unit else category
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in stem)
    name = f"{safe}{suffix}"
    index = 2
    while name in used:
        name = f"{safe}_{index}{suffix}"
        index += 1
    used.add(name)
    return name


def _notebook(template: dict[str, Any], evidence: dict[str, Any], *, diagram_ready: bool) -> dict[str, Any]:
    cells: list[dict[str, Any]] = []
    counter = 1

    def add_markdown(text: str) -> None:
        nonlocal counter
        cells.append(_markdown_cell(f"cell-{counter:03d}", text))
        counter += 1

    def add_code(text: str) -> None:
        nonlocal counter
        cells.append(_code_cell(f"cell-{counter:03d}", text))
        counter += 1

    renderers = {
        "overview": lambda title: _overview(title, evidence),
        "configuration": lambda title: _configuration(title, evidence),
        "inputs": lambda title: _inputs(title, evidence),
        "recommendation": lambda title: _recommendation(title, evidence),
        "workflow": lambda title: _workflow(title, evidence, diagram_ready),
        "resources": lambda title: _resources(title, evidence),
        "results": lambda title: _results(title, evidence),
        "visualization": lambda title: _visualization(title, evidence),
        "provenance": lambda title: _provenance(title, evidence),
        "summary": lambda title: _summary(title, evidence),
    }
    for section in template.get("sections") or []:
        section_id = str(section.get("id") or "")
        title = str(section.get("title") or section_id)
        renderer = renderers.get(section_id)
        if renderer is None:
            add_markdown(f"# {title}\n\nThis template section has no renderer. No evidence was invented for it.")
            continue
        prose, code = renderer(title)
        add_markdown(prose)
        if code:
            add_code(code)
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3 (display only)",
                "language": "python",
                "name": "python3",
            },
            "language_info": {"name": "python", "pygments_lexer": "ipython3"},
            "yeti_run_report": {
                "template_version": template.get("template_version") or TEMPLATE_VERSION,
                "execution": "off",
                "purpose": "run report",
            },
        },
        "cells": cells,
    }


def _markdown_cell(cell_id: str, text: str) -> dict[str, Any]:
    return {
        "cell_type": "markdown",
        "id": cell_id,
        "metadata": {},
        "source": _lines(text),
    }


def _code_cell(cell_id: str, text: str) -> dict[str, Any]:
    return {
        "cell_type": "code",
        "execution_count": None,
        "id": cell_id,
        "metadata": {"yeti_execute": False},
        "outputs": [],
        "source": _lines(text),
    }


def _lines(text: str) -> list[str]:
    body = text if text.endswith("\n") else text + "\n"
    return [line + "\n" for line in body.split("\n")[:-1]]


def _overview(title: str, evidence: dict[str, Any]) -> tuple[str, str | None]:
    run = evidence["run"]
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. This notebook is the run report for one autopilot execution. "
        "It is assembled from the execution record after the phases have already finished recording their status.",
        "",
        "Purpose. The notebook keeps the configuration, the recorded workflow, the resources, and the delivered figures "
        "with the explanation needed to read them. It is a report of this run, and it repeats only the modules this record contains.",
        "",
        "Execution evidence. "
        f"The execution id is `{run['execution_id']}`. "
        f"The recorded purpose is: {run['purpose']}. "
        f"The record status is `{run['status']}` ({run['status_class']}). "
        f"The execution mode is `{run['mode']}`. "
        f"The assay is `{run['assay']}` and the genome is `{run['genome']}`. "
        f"The start time is `{run['started_at']}` and the end time is `{run['finished_at']}`. "
        f"The recorded duration is {run['elapsed']}. "
        "That duration is the autopilot boundary. Unit durations are listed later and are not added into it.",
        "",
        "Interpretation. "
        + _status_meaning(run["status"], "The run"),
        "",
        "A completed status means the recorded autopilot boundary finished. "
        "A failed status means that boundary recorded a failure. "
        "Skipped and pending work stay in their own classes below.",
    ])
    return prose, None


def _configuration(title: str, evidence: dict[str, Any]) -> tuple[str, str]:
    block = evidence["configuration"]
    if not block["present"]:
        prose = "\n".join([
            f"# {title}",
            "",
            "Context. Autopilot stores the agreed configuration on `frozen_config` when a run begins.",
            "",
            "Purpose. The frozen config is the configuration the phases received, rather than a default template read at report time.",
            "",
            "Execution evidence. This execution record has no frozen config.",
            "",
            "Interpretation. Missing configuration stays unavailable. The report does not substitute a default template.",
        ])
    else:
        notes = "\n".join(f"- `{item['key']}`: {item['text']}" for item in block["notes"]) or "- No annotated keys were present."
        prose = "\n".join([
            f"# {title}",
            "",
            "Context. The values below are the frozen config stored on this execution record.",
            "",
            "Purpose. These fields determine the caller, the assay, the genome, and the input scope that the recorded phases used. "
            "Changing one of them would have selected a different recorded workflow, which is why the report quotes the stored values.",
            "",
            f"Configuration source: `{block['source']}`.",
            "",
            "The notes explain the keys that this run actually stored:",
            "",
            notes,
            "",
            "Interpretation. Absolute paths inside the config are reduced to file names. "
            "A key that is absent here was not recorded, and this section does not fill it from a package default.",
        ])
    code = (
        "# Source: execution record field frozen_config\n"
        "# Git commit: not recorded on this execution record.\n"
        "# Display only. This cell is not executed during the Read the Docs build.\n"
        "FROZEN_CONFIG = "
        + json.dumps(block["values"], indent=2, sort_keys=True, ensure_ascii=False, default=str)
        + "\n"
    )
    return prose, code


def _inputs(title: str, evidence: dict[str, Any]) -> tuple[str, None]:
    block = evidence["inputs"]
    file_lines = "\n".join(
        f"- {item['role']}: {item['name']}" for item in block["files"]
    ) or "- No input paths were recorded."
    prep_lines = "\n".join(
        f"- unit {item.get('unit_id')}, phase {item.get('phase')}: bam {item.get('bam')}; peaks {item.get('peaks')}"
        for item in block["preparation"]
    ) or "- No reference-preparation record was stored on a phase."
    motif = (
        f"Motif scope `{block['motif']['scope_mode']}` and TF list `{block['motif']['tf_list']}` were recorded."
        if block["motif_recorded"]
        else "No FIMO database, motif file, or TF list was recorded for this run, so those resources are omitted."
    )
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. Input and reference preparation decide which reads, peaks, assembly, and motif resources the caller can see.",
        "",
        "Purpose. This section quotes the preparation that belongs to this run. Steps with no stored record are left unavailable.",
        "",
        "Execution evidence. "
        f"The recorded input kind is `{block['input_kind']}`. "
        f"The recorded genome assembly is `{block['genome']}`. "
        f"Input scale is {block['scale']}. "
        f"A separate input-check result is {block['checks']}.",
        "",
        "Recorded input files:",
        "",
        file_lines,
        "",
        "Recorded reference preparation:",
        "",
        prep_lines,
        "",
        motif,
        "",
        "Interpretation. File names identify the recorded inputs after absolute locations are removed. "
        "An unavailable scale or check means the execution record did not store that measurement.",
    ])
    return prose, None


def _recommendation(title: str, evidence: dict[str, Any]) -> tuple[str, str | None]:
    block = evidence["recommendation"]
    if not block["applicable"]:
        prose = "\n".join([
            f"# {title}",
            "",
            "Context. Some runs store a caller recommendation on the execution record.",
            "",
            "Purpose. When a recommendation exists, the report can compare it with the frozen caller.",
            "",
            "Execution evidence. This run record has no recommendation.",
            "",
            "Interpretation. Recommendation is not applicable for this run.",
        ])
        return prose, None
    if block["callers_recorded"] and block["same_caller"]:
        relation = (
            f"The suggested caller and the frozen caller are both `{block['frozen_caller']}`."
        )
    elif block["callers_recorded"]:
        relation = (
            f"The recommendation records `{block['suggested_caller']}`. "
            f"The frozen caller is `{block['frozen_caller']}`."
        )
    else:
        relation = "The record does not contain both a suggested caller and a frozen caller."
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. A recommendation records the objective and the caller suggestion that were stored before execution.",
        "",
        "Purpose. The comparison shows how the stored suggestion sits next to the caller that the frozen config actually carried into the phases.",
        "",
        "Execution evidence. "
        f"The recorded objective is `{_plain(block['objective'])}`. "
        f"The recorded preference is `{_plain(block['preference'])}`. "
        f"The recorded explanation is `{_plain(block['explanation'])}`. "
        + relation,
        "",
        "Interpretation. Resource numbers that travel with a recommendation are estimates. "
        "They are repeated in the resource section and are kept apart from measured values.",
    ])
    code = (
        "# Source: execution record field recommendation, compared with frozen_config.caller\n"
        "# Display only. This cell is not executed.\n"
        "RECOMMENDATION = "
        + json.dumps({key: block[key] for key in (
            "objective", "preference", "suggested_caller", "explanation", "frozen_caller", "same_caller",
        )}, indent=2, sort_keys=True, ensure_ascii=False, default=str)
        + "\n"
    )
    return prose, code


def _workflow(title: str, evidence: dict[str, Any], diagram_ready: bool) -> tuple[str, str]:
    workflow = evidence["workflow"]
    lines = [
        f"# {title}",
        "",
        "Context. The units and phases below are the ones stored on this execution record. "
        "The diagram and the table use the recorded status of each one.",
        "",
        "Purpose. Unit status shows which work finished, which work failed, and which later units the failure policy left unrun.",
        "",
        f"The recorded unit failure policy is `{workflow['policy']}`. "
        "Under `skip_remaining`, a failed unit leaves the following units skipped. "
        "A skipped unit has no completed result.",
        "",
    ]
    if not workflow["units"]:
        lines.append("Execution evidence. No units were recorded.")
    for unit in workflow["units"]:
        lines.extend([
            f"## Unit {unit['unit_id']}",
            "",
            f"Status `{unit['status']}` ({unit['status_class']}). "
            f"Elapsed {unit['elapsed']}. Out name `{unit['out_name']}`. "
            f"Cell types `{_plain(unit['cell_types'])}`. "
            f"Run directory {unit['run_dir']}. Job `{unit['job_id']}`.",
            "",
            _status_meaning(unit["status"], f"Unit {unit['unit_id']}"),
            "",
            "| Phase | Status | Class | Started | Finished | Elapsed |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for phase in unit["phases"]:
            lines.append(
                "| {phase} | {status} | {status_class} | {started_at} | {finished_at} | {elapsed} |".format(**phase)
            )
            if phase["error"] != NOT_RECORDED:
                lines.extend(["", f"Recorded error for `{phase['phase']}`: {phase['error']}"])
        lines.append("")
    if diagram_ready:
        lines.extend([
            "![Recorded phase status](assets/diagrams/workflow.svg)",
            "",
            "*Execution diagram derived from recorded unit and phase status. It is a view of this record, and it is not a scientific result figure.*",
            "",
        ])
    else:
        lines.extend([
            "The execution diagram was not written. Phase status remains in the table above.",
            "",
        ])
    lines.extend([
        "Interpretation. A phase class of Pending, Skipped, Failed, or Unavailable is unfinished work. "
        "The report keeps that class even when an earlier phase in the same unit completed.",
    ])
    code = _PHASE_LOOP_EXCERPT
    return "\n".join(lines), code


def _resources(title: str, evidence: dict[str, Any]) -> tuple[str, str | None]:
    block = evidence["resources"]
    estimated = block["estimated"]
    measured = block["measured"]
    configured = block["configured"]
    if estimated["status"] == "recorded":
        estimated_text = f"wall `{estimated['wall']}`, memory `{estimated['memory']}`, source `{estimated['source']}`"
        decision = estimated.get("resource_decision")
        if isinstance(decision, dict):
            estimated_text += (
                "; decision"
                f" input_unit `{decision.get('input_unit')}`"
                f" input_scale `{decision.get('input_scale')}`"
                f" input_scale_source `{decision.get('input_scale_source')}`"
                f" runtime_source `{decision.get('runtime_source')}`"
                f" runtime_value `{decision.get('runtime_value')}`"
                f" runtime_fallback_reason `{decision.get('runtime_fallback_reason')}`"
                f" memory_source `{decision.get('memory_source')}`"
                f" memory_value `{decision.get('memory_value')}`"
                f" memory_fallback_reason `{decision.get('memory_fallback_reason')}`"
            )
    else:
        estimated_text = "not recorded"
    if measured["status"] == "recorded":
        measured_text = (
            f"wall_hours `{measured['wall_hours']}`, peak_mem_gb `{measured['peak_mem_gb']}`, "
            f"source `{measured['source']}`"
        )
    else:
        measured_text = "not recorded"
    if configured.get("status") == "not_recorded":
        configured_text = "not recorded"
    else:
        configured_text = ", ".join(f"{key} `{value}`" for key, value in configured.items())
    phase_lines = []
    for row in block["phase_measured"]:
        item = row["measured"]
        phase_lines.append(
            f"- unit {row['unit_id']} phase {row['phase']}: wall_hours `{item['wall_hours']}`, "
            f"peak_mem_gb `{item['peak_mem_gb']}`, source `{item['source']}`"
        )
    phase_text = "\n".join(phase_lines) or "- No phase stored a measured resource block."
    if block["slurm"]:
        slurm = "The scheduler value is `slurm`. Job ids in the workflow table are the ids stored on those phases."
    elif block["scheduler"] == NOT_RECORDED:
        slurm = "No scheduler was recorded, so this report does not describe a Slurm job."
    else:
        slurm = (
            f"The scheduler value is `{block['scheduler']}`. "
            "This report describes a Slurm job only when that value is `slurm`."
        )
    if measured["status"] == "recorded" and estimated["status"] == "recorded":
        resource_reading = (
            "The measured block and the estimate are both present. "
            "The measured values are the recorded use, and the estimate remains a prediction."
        )
    elif measured["status"] != "recorded" and block["phase_measured"]:
        resource_reading = (
            "The run boundary has no measured block. "
            "The phase rows above are measurements stored on those phases. "
            "They stay separate from the estimate."
        )
    elif estimated["status"] == "recorded":
        resource_reading = (
            "An estimate is present and no measurement was stored. "
            "The estimate remains a prediction."
        )
    else:
        resource_reading = "No estimate and no measurement were stored on this record."
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. The execution record keeps resource estimates, configured caller parameters, and measured scheduler fields in different places.",
        "",
        "Purpose. Splitting the three kinds prevents an estimate from being read as the memory or time the run actually used.",
        "",
        "Execution evidence.",
        "",
        f"- Estimated resources: {estimated_text}.",
        f"- Configured resources: {configured_text}.",
        f"- Measured resources on the run boundary: {measured_text}.",
        "",
        "Measured resources stored on individual phases:",
        "",
        phase_text,
        "",
        slurm,
        "",
        "Interpretation. " + resource_reading + " "
        "The run elapsed in the overview is a clock boundary, and it is not a CPU or memory measurement.",
    ])
    code = (
        "# Source: execution record fields estimated_resources, measured_resources, and phase measured_resources\n"
        "# Display only. Estimated and measured blocks are separate objects.\n"
        "RESOURCES = "
        + json.dumps({
            "estimated": estimated,
            "configured": configured,
            "measured": measured,
            "phase_measured": block["phase_measured"],
            "scheduler": block["scheduler"],
        }, indent=2, sort_keys=True, ensure_ascii=False, default=str)
        + "\n"
    )
    return prose, code


def _results(title: str, evidence: dict[str, Any]) -> tuple[str, str | None]:
    files = evidence["results"]["files"]
    if files:
        rows = "\n".join(
            f"- {item['kind']} ({item['unit_id']}): {item['name']}" for item in files
        )
    else:
        rows = "- No result paths were recorded."
    errors = "\n".join(f"- {item}" for item in evidence["results"]["errors"]) or "- No workflow errors were recorded."
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. Result paths are the files the execution record stored. This report does not search a run directory for extra products.",
        "",
        "Purpose. The list shows what the run recorded as output and which unit owns each path.",
        "",
        "Execution evidence.",
        "",
        rows,
        "",
        "Recorded errors:",
        "",
        errors,
        "",
        "Interpretation. A recorded path identifies an output the workflow claimed. "
        "The notebook embeds a file only when a later section copies a delivered figure. "
        "A summary path that is listed here was recorded; its scientific text is left in that file.",
        "",
        "Limitation. Absolute output locations are reduced to file names, so this page can be read without a private directory layout.",
    ])
    code = (
        "# Source: execution record result_paths\n"
        "# Display only. Parsing this object does not open the result files.\n"
        "RESULT_PATHS = "
        + json.dumps(files, indent=2, sort_keys=True, ensure_ascii=False, default=str)
        + "\n"
    )
    return prose, code


def _visualization(title: str, evidence: dict[str, Any]) -> tuple[str, None]:
    lines = [
        f"# {title}",
        "",
        "Context. Figure delivery records say whether a plot was generated, reused, pending, skipped, or blocked. "
        "A decision value of ready means the figure was eligible to be drawn. It does not mean the drawing completed.",
        "",
        "Purpose. The notebook shows a figure only after the delivery record names a readable image and this report has copied that image into its assets directory. The original file is left unchanged.",
        "",
        "Execution evidence.",
        "",
    ]
    shown = evidence["figures"]["shown"]
    withheld = evidence["figures"]["withheld"]
    if not shown:
        lines.append("No delivered image was available to copy.")
        lines.append("")
    for figure in shown:
        lines.extend([
            f"## {figure['title']}",
            "",
            f"Delivery status `{figure['status']}` ({figure['status_class']}).",
            "",
            f"![{figure['title']}]({figure['link']})",
            "",
            f"*{figure['caption']}*",
            "",
        ])
        if figure["description"] and figure["description"] != figure["caption"]:
            lines.extend([figure["description"], ""])
        if figure.get("interpretation"):
            lines.extend([figure["interpretation"], ""])
        if figure.get("analysis_stage") or figure.get("generation_method"):
            lines.extend([
                " ".join(part for part in (
                    f"Stage: {figure['analysis_stage']}." if figure.get("analysis_stage") else "",
                    f"Method: {figure['generation_method']}" if figure.get("generation_method") else "",
                ) if part),
                "",
            ])
        if figure.get("source_artifacts"):
            lines.extend(["Sources: " + ", ".join(str(item) for item in figure["source_artifacts"]), ""])
        if figure.get("paper_panel"):
            lines.extend([f"Paper: {figure['paper_panel']}", ""])
            if figure.get("paper_difference"):
                lines.extend([figure["paper_difference"], ""])
        if figure.get("limitations"):
            lines.extend([f"Limitations: {figure['limitations']}", ""])
        decision = figure["recorded_decision"] or NOT_RECORDED
        execution = figure["recorded_execution"] or figure["status"]
        lines.extend([
            "The image above is the copy stored with this notebook. "
            f"Delivery execution is `{execution}` and the decision value is `{decision}`. "
            "The file is shown because that execution status is generated or reused and the image file was readable. "
            "A decision value of ready is not the completion signal.",
            "",
        ])
    if withheld:
        lines.extend(["Figures that are not shown:", ""])
        for figure in withheld:
            extra = ""
            if figure["recorded_decision"] or figure["recorded_execution"]:
                extra = (
                    f" Recorded decision `{figure['recorded_decision'] or NOT_RECORDED}`, "
                    f"recorded execution `{figure['recorded_execution'] or NOT_RECORDED}`."
                )
            detail = str(figure.get("description") or "")
            reason = str(figure.get("reason") or "")
            if reason and reason not in detail:
                detail = f"{detail} {reason}".strip()
            if figure.get("analysis_stage"):
                detail = f"{detail} Stage: {figure['analysis_stage']}.".strip()
            if figure.get("generation_method"):
                detail = f"{detail} Method: {figure['generation_method']}".strip()
            if figure.get("source_artifacts"):
                detail = f"{detail} Sources: {', '.join(str(item) for item in figure['source_artifacts'])}".strip()
            if figure.get("limitations"):
                detail = f"{detail} Limitations: {figure['limitations']}".strip()
            if figure.get("paper_panel"):
                detail = f"{detail} Paper: {figure['paper_panel']}".strip()
            lines.append(
                f"- {figure['title']}: status `{figure['status']}` ({figure['status_class']})."
                f"{extra} {detail}".rstrip()
            )
        lines.append("")
    lines.extend([
        "Interpretation. Pending, failed, missing, and blocked figures stay in the list above and have no image. "
        "A ready decision beside a pending or missing file remains unfinished.",
    ])
    return "\n".join(lines), None


def _provenance(title: str, evidence: dict[str, Any]) -> tuple[str, None]:
    block = evidence["provenance"]
    images = block["images"]
    if images.get("status") == "not_recorded":
        image_text = "No container image or image digest was recorded."
    else:
        image_text = _plain(images)
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. Provenance is the software version, commit, runtime, and container identity stored on the execution record.",
        "",
        "Purpose. A reader can see which recorded environment produced the run. Fields the record omitted stay unavailable.",
        "",
        "Execution evidence. "
        f"Software version: `{block['software_version']}`. "
        f"Git commit: `{block['git_commit']}`. "
        f"Runtime: `{block['runtime']}`. "
        f"Execution mode: `{block['execution_mode']}`. "
        f"Scheduler: `{block['scheduler']}`. "
        f"Images: {image_text}",
        "",
        f"Source: {block['source']}.",
        "",
        "Interpretation. The report generator does not query git, pull a container, or download a reference to fill a blank provenance field. "
        "A value of not recorded means this run stored nothing in that field. "
        "The token [redacted] removes a path or credential. It is not a run identity.",
    ])
    return prose, None


def _summary(title: str, evidence: dict[str, Any]) -> tuple[str, str]:
    summary = evidence["summary"]
    bucket_lines = []
    for name in ("Completed", "Failed", "Skipped", "Pending", "Running", "Planned", "Unavailable"):
        rows = summary["buckets"].get(name) or []
        if rows:
            bucket_lines.append(f"- {name}: " + "; ".join(rows))
        else:
            bucket_lines.append(f"- {name}: none recorded")
    limitations = evidence["limitations"][:]
    if evidence["resources"]["measured"]["status"] != "recorded":
        limitations.append("The run-level measured resource block is not recorded. Phase measurements, when present, stay on those phases.")
    if evidence["figures"]["withheld"]:
        limitations.append("Some recorded figures were pending, failed, or missing, so they are listed and not shown as images.")
    if not limitations:
        limitations.append("No extra limitation string was stored on the presentation block.")
    limitation_text = "\n".join(f"- {redact_text(item)}" for item in limitations)
    prose = "\n".join([
        f"# {title}",
        "",
        "Context. The final status is the autopilot record status, read together with the unit and phase classes.",
        "",
        "Purpose. The summary separates finished work from failed, skipped, and pending work so a partial run stays partial.",
        "",
        f"The parent status is `{summary['parent_status']}` ({summary['parent_class']}). "
        + _status_meaning(summary["parent_status"], "This run"),
        "",
        "Recorded operations by class:",
        "",
        *bucket_lines,
        "",
        f"Generated notebook figures: {len(evidence['figures']['shown'])}.",
        f"Recorded result paths: {len(evidence['results']['files'])}.",
        "",
        "Known limitations:",
        "",
        limitation_text,
        "",
        "Interpretation. Completed entries are the units and phases whose recorded status is complete, plus figures whose files were copied. "
        "Skipped entries did not run. Pending and unavailable entries have no completed product in this notebook.",
    ])
    code = (
        "# Source: notebook_evidence.normalize_report_evidence\n"
        "# Display only. This object is the evidence already collected for this report.\n"
        "REPORT_EVIDENCE = "
        + evidence_json(evidence)
        + "\n"
    )
    return prose, code


def _status_meaning(status: Any, label: str) -> str:
    raw = str(status or "not_recorded")
    klass = status_class(raw)
    if raw in {"complete", "completed"}:
        return f"{label} finished with recorded status complete."
    if raw in {"failed", "error", "interrupted"}:
        return f"{label} recorded status {raw}, class {klass}."
    if raw == "skipped":
        return f"{label} is skipped. The failure policy left it unrun, so it has no completed result."
    if raw == "running":
        return f"{label} is running. This report is a snapshot of an unfinished boundary."
    if raw in {"pending", "ready", "defer"}:
        return f"{label} is {raw}, class {klass}. A ready or pending record is unfinished."
    if raw in {"", "not_recorded"}:
        return f"{label} has no recorded status."
    return (
        f"{label} has recorded status {raw}, class {klass}. "
        "An unrecognized status stays out of the Completed class."
    )


def _plain(value: Any) -> str:
    if isinstance(value, str):
        return redact_text(value)
    try:
        return redact_text(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
    except TypeError:
        return redact_text(str(value))


def _workflow_svg(evidence: dict[str, Any]) -> str:
    units = evidence["workflow"]["units"] or [{
        "unit_id": "run",
        "status": evidence["run"]["status"],
        "status_class": evidence["run"]["status_class"],
        "phases": [],
    }]
    width = max(320, 220 * len(units))
    height = 80 + max((len(unit["phases"]) for unit in units), default=1) * 48
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<style>text{font-family:Helvetica,Arial,sans-serif;font-size:12px}</style>',
    ]
    colors = {
        "Completed": "#1b7f4e",
        "Failed": "#a33b32",
        "Skipped": "#8a8f98",
        "Pending": "#c48a12",
        "Running": "#1f6feb",
        "Planned": "#6f42c1",
        "Unavailable": "#d0d7de",
    }
    for index, unit in enumerate(units):
        x = 16 + index * 220
        parts.append(
            f'<text x="{x}" y="22" fill="#24292f">{html.escape(str(unit["unit_id"]))}</text>'
        )
        parts.append(
            f'<text x="{x}" y="38" fill="#57606a">{html.escape(str(unit["status"]))}</text>'
        )
        phases = unit["phases"] or [{
            "phase": "no phases recorded",
            "status_class": "Unavailable",
        }]
        for step, phase in enumerate(phases):
            y = 52 + step * 48
            color = colors.get(phase["status_class"], "#d0d7de")
            ink = "#24292f" if phase["status_class"] == "Unavailable" else "#ffffff"
            parts.append(
                f'<rect x="{x}" y="{y}" width="190" height="36" rx="6" fill="{color}"/>'
            )
            parts.append(
                f'<text x="{x + 8}" y="{y + 22}" fill="{ink}">{html.escape(str(phase["phase"]))}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


def _scan_tree(root: Path) -> list[str]:
    findings: list[str] = []
    if not root.exists():
        return ["notebook directory is missing"]
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        for item in redaction_findings(text):
            labeled = f"{path.name}: {item}"
            if labeled not in findings:
                findings.append(labeled)
    return findings


def _update_catalog(catalog_path: Path, *, run_id: str, title: str, source_note: str) -> None:
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    if catalog_path.is_file():
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    else:
        catalog = {"reports": []}
    reports = [row for row in catalog.get("reports") or [] if row.get("run_id") != run_id]
    reports.append({
        "run_id": run_id,
        "title": title,
        "notebook": f"{run_id}/report.ipynb",
        "source": source_note,
    })
    reports.sort(key=lambda row: str(row.get("run_id")))
    catalog["reports"] = reports
    catalog_path.write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [
        "# Run reports",
        "",
        "These pages are notebooks selected for the documentation tree. "
        "A run can generate a notebook during report delivery without publishing that notebook here.",
        "",
        "The pages below use the outputs saved in the notebook. The Read the Docs build does not execute the cells.",
        "",
        "```{toctree}",
        ":maxdepth: 1",
        "",
    ]
    for row in reports:
        lines.append(f"{row['run_id']}/report")
    lines.extend(["```", ""])
    (catalog_path.parent / "index.md").write_text("\n".join(lines), encoding="utf-8")
