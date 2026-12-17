"""Normalize one execution record into display-safe notebook evidence.

The normalizer reads fields the autopilot record already stores. It does not
start a phase, settle figures, or invent a missing measurement. Absolute paths,
addresses, and credential-like values are removed before a notebook can store
them. Status words keep the execution record's meaning.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from .execution_record import NOT_RECORDED

TEMPLATE_VERSION = "1"

_STATUS_CLASS = {
    "complete": "Completed",
    "completed": "Completed",
    "failed": "Failed",
    "error": "Failed",
    "interrupted": "Failed",
    "skipped": "Skipped",
    "skip": "Skipped",
    "running": "Running",
    "pending": "Pending",
    "ready": "Pending",
    "defer": "Pending",
    "planned": "Planned",
    "not_recorded": "Unavailable",
    "missing": "Unavailable",
    "blocked": "Unavailable",
    "not_implemented": "Unavailable",
    "unavailable": "Unavailable",
    "generated": "Completed",
    "reused": "Completed",
}

_SECRET_KEYS = {
    # Credentials and host addresses stay hidden. executor_id is execution
    # identity shared with RUN_REPORT and is not treated as a path or secret.
    "password",
    "secret",
    "token",
    "credential",
    "credentials",
    "authorization",
    "api_key",
    "apikey",
    "ssh_host",
    "hostname",
}

_CONFIGURED_KEYS = ("cpu", "cpus", "threads", "mem", "memory", "mem_gb", "wall", "walltime")

_CONFIG_NOTES = {
    "caller": "The caller is the footprint method stored for this run. Later phases use this recorded choice.",
    "assay": "The assay selects the experiment type that the recorded preparation and caller expect.",
    "genome": "The genome is the assembly recorded for this run. Reference paths are separate and are omitted when they are absolute.",
    "pre_shifted": "pre_shifted records the Tn5 shift already applied to the reads. That value decides whether the caller applies another shift.",
    "scope_mode": "scope_mode records how motif or TF scope was limited for this run.",
    "cell_line": "cell_line records the sample label stored with this run.",
    "chroms": "chroms records the chromosomes included in this run.",
    "peaks_source": "peaks_source records whether peaks were supplied or produced inside the workflow.",
    "input_kind": "input_kind records the input class, such as BAM or fragments, that preparation used.",
    "paths": "paths lists the input locations stored on the frozen config. Absolute locations are reduced to file names.",
    "scatac_mode": "scatac_mode records how single-cell fragments were aggregated before the caller.",
    "cell_types": "cell_types records the cell labels selected for this frozen config.",
    "method_config": "method_config is the caller parameter block stored for this run.",
    "tf_list": "tf_list records a transcription-factor subset when this run stored one.",
}

_ABS_PATH = re.compile(r"(?:(?<![A-Za-z0-9])|^)~?(?:/[A-Za-z0-9._+\-]+){2,}")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SECRET_TEXT = re.compile(
    r"(?i)(password|secret|api[_-]?key|authorization)\s*[:=]\s*\S+"
)
_PRIVATE_KEY = re.compile(r"BEGIN (?:RSA |OPENSSH )?PRIVATE KEY")


def status_class(value: Any) -> str:
    """Map one recorded status onto a display class without changing its meaning."""
    key = str(value or "").strip() or "not_recorded"
    return _STATUS_CLASS.get(key, "Unavailable")


def redact_text(value: str) -> str:
    """Remove absolute paths, addresses, and inline secrets from one string."""
    text = _PRIVATE_KEY.sub("[redacted credential]", value)
    text = _SECRET_TEXT.sub(r"\1=[redacted]", text)
    text = _ABS_PATH.sub("[redacted path]", text)
    text = text.replace("/Users/", "[redacted path]/")
    text = text.replace("/home/", "[redacted path]/")
    text = text.replace("/lustre/", "[redacted path]/")
    text = text.replace("/cpl/", "[redacted path]/")
    return _IP.sub("[redacted address]", text)


def display_path(value: Any) -> str:
    """Show a file name when the recorded value is an absolute path."""
    if value is None:
        return NOT_RECORDED
    text = str(value).strip()
    if not text:
        return NOT_RECORDED
    if text.startswith("~") or text.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", text):
        name = Path(text.replace("\\", "/")).name
        if name and name not in {".", "/"}:
            return f"{name} [absolute path redacted]"
        return "[redacted path]"
    return redact_text(text)


def redact_obj(value: Any) -> Any:
    """Return a copy safe to embed in a notebook."""
    if isinstance(value, str):
        return display_path(value) if _looks_like_path(value) else redact_text(value)
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower() in _SECRET_KEYS:
                cleaned[name] = "[redacted]"
            else:
                cleaned[name] = redact_obj(item)
        return cleaned
    return value


def redaction_findings(text: str) -> list[str]:
    """Return hygiene problems that block a notebook from the public docs tree."""
    findings: list[str] = []
    checks = (
        ("/Users/", "/Users/"),
        ("/home/", "/home/"),
        ("/lustre/", "/lustre/"),
        ("/cpl/", "/cpl/"),
        ("private key", "BEGIN RSA PRIVATE KEY"),
        ("private key", "BEGIN OPENSSH PRIVATE KEY"),
        ("private key", "BEGIN PRIVATE KEY"),
    )
    for label, needle in checks:
        if needle in text and label not in findings:
            findings.append(label)
    if _IP.search(text):
        findings.append("ip address")
    if re.search(r"(?i)(password|secret|api[_-]?key)\s*[:=]\s*(?!\[redacted\])\S+", text):
        findings.append("credential")
    return findings


def normalize_report_evidence(record: dict[str, Any] | None) -> dict[str, Any]:
    """Build the evidence object the notebook renderer prints.

    ``figure_jobs`` keeps local source paths in memory so the renderer can copy
    a readable file. Those paths are not part of the JSON embedded in the notebook.
    """
    source = copy.deepcopy(record) if isinstance(record, dict) else {}
    frozen = source.get("frozen_config") if isinstance(source.get("frozen_config"), dict) else {}
    run = _run_block(source, frozen)
    units = _units(source)
    figures = _figure_jobs(source)
    evidence = {
        "template_version": TEMPLATE_VERSION,
        "run": run,
        "configuration": _configuration(frozen),
        "inputs": _inputs(source, frozen),
        "recommendation": _recommendation(source, frozen),
        "workflow": {
            "policy": source.get("unit_failure_policy") or NOT_RECORDED,
            "units": units,
        },
        "resources": _resources(source, units),
        "results": _results(source),
        "figures": {
            "jobs": figures,
            "shown": [],
            "withheld": [],
        },
        "provenance": _provenance(source, frozen),
        "summary": {},
        "limitations": _recorded_limitations(source),
    }
    jobs = evidence["figures"]["jobs"]
    sources = [job.get("source") for job in jobs]
    evidence = redact_obj(evidence)
    for job, stored in zip(evidence["figures"]["jobs"], sources):
        job["source"] = stored
    evidence["summary"] = _summary(evidence)
    return evidence


def public_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Drop in-memory figure sources before a code cell stores the evidence."""
    copied = copy.deepcopy(evidence)
    figures = copied.get("figures") if isinstance(copied.get("figures"), dict) else {}
    figures.pop("jobs", None)
    copied["figures"] = figures
    return redact_obj(copied)


def _looks_like_path(value: str) -> bool:
    text = value.strip()
    return text.startswith("/") or text.startswith("~") or bool(re.match(r"^[A-Za-z]:[\\/]", text))


def _elapsed(value: Any) -> str:
    if value is None:
        return NOT_RECORDED
    try:
        return f"{float(value):.3f} s"
    except (TypeError, ValueError):
        return NOT_RECORDED


def _run_block(record: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    execution = record.get("execution") if isinstance(record.get("execution"), dict) else {}
    status = record.get("status") or "not_recorded"
    return {
        "execution_id": record.get("execution_id") or NOT_RECORDED,
        "task_id": record.get("task_id") or NOT_RECORDED,
        "run_id": record.get("run_id") or NOT_RECORDED,
        "executor_id": (execution.get("executor_id") if execution else None) or NOT_RECORDED,
        "purpose": record.get("purpose") or NOT_RECORDED,
        "status": str(status),
        "status_class": status_class(status),
        "mode": record.get("mode") or NOT_RECORDED,
        "started_at": record.get("started_at") or NOT_RECORDED,
        "finished_at": record.get("finished_at") or NOT_RECORDED,
        "elapsed": _elapsed(record.get("elapsed_s")),
        "assay": frozen.get("assay") or NOT_RECORDED,
        "genome": frozen.get("genome") or NOT_RECORDED,
        "caller": frozen.get("caller") or NOT_RECORDED,
        "scheduler": (execution.get("scheduler") if execution else None) or NOT_RECORDED,
        "execution_mode": (execution.get("mode") if execution else None) or NOT_RECORDED,
    }


def _configuration(frozen: dict[str, Any]) -> dict[str, Any]:
    if not frozen:
        return {
            "source": "execution_record.frozen_config",
            "present": False,
            "values": {},
            "notes": [],
        }
    values = redact_obj(frozen)
    notes = []
    for key, text in _CONFIG_NOTES.items():
        if key in frozen and frozen.get(key) not in (None, "", [], {}):
            notes.append({"key": key, "text": text})
    return {
        "source": "execution_record.frozen_config",
        "present": True,
        "values": values,
        "notes": notes,
    }


def _inputs(record: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    paths = frozen.get("paths") if isinstance(frozen.get("paths"), dict) else {}
    files = []
    for key, value in paths.items():
        files.append({
            "role": str(key),
            "name": display_path(value),
        })
    preparation = []
    for unit in record.get("units") or []:
        if not isinstance(unit, dict):
            continue
        for phase in unit.get("phases") or []:
            if not isinstance(phase, dict):
                continue
            prepared = phase.get("dataset_preparation")
            if not isinstance(prepared, dict):
                continue
            preparation.append(redact_obj({
                "unit_id": unit.get("unit_id"),
                "phase": phase.get("phase"),
                "bam": display_path(prepared.get("bam")),
                "peaks": display_path(prepared.get("peaks")),
                "fetched": prepared.get("fetched") or [],
                "notes": prepared.get("notes") or [],
            }))
    motif = {
        "scope_mode": frozen.get("scope_mode") or NOT_RECORDED,
        "tf_list": display_path(frozen.get("tf_list")) if frozen.get("tf_list") else NOT_RECORDED,
    }
    return {
        "input_kind": frozen.get("input_kind") or NOT_RECORDED,
        "genome": frozen.get("genome") or NOT_RECORDED,
        "files": files,
        "scale": NOT_RECORDED,
        "checks": NOT_RECORDED,
        "preparation": preparation,
        "motif": motif,
        "motif_recorded": bool(frozen.get("scope_mode") or frozen.get("tf_list")),
    }


def _recommendation(record: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    raw = record.get("recommendation")
    if not isinstance(raw, dict):
        return {"applicable": False}
    suggested = raw.get("suggested_caller") or raw.get("caller")
    chosen = frozen.get("caller") or raw.get("caller")
    return {
        "applicable": True,
        "objective": redact_obj(raw.get("objective")) if raw.get("objective") is not None else NOT_RECORDED,
        "preference": redact_obj(raw.get("preference")) if raw.get("preference") is not None else NOT_RECORDED,
        "suggested_caller": suggested or NOT_RECORDED,
        "explanation": redact_obj(raw.get("explanation")) if raw.get("explanation") is not None else NOT_RECORDED,
        "frozen_caller": chosen or NOT_RECORDED,
        "same_caller": bool(suggested and chosen and str(suggested) == str(chosen)),
        "callers_recorded": bool(suggested or chosen),
    }


def _measured_block(block: Any) -> dict[str, Any]:
    if not isinstance(block, dict) or block.get("status") != "recorded":
        return {"status": "not_recorded", "wall_hours": None, "peak_mem_gb": None, "source": None}
    return {
        "status": "recorded",
        "wall_hours": block.get("wall_hours"),
        "peak_mem_gb": block.get("peak_mem_gb"),
        "source": block.get("source") or NOT_RECORDED,
    }


def _units(record: dict[str, Any]) -> list[dict[str, Any]]:
    units = []
    for unit in record.get("units") or []:
        if not isinstance(unit, dict):
            continue
        status = unit.get("status") or "not_recorded"
        config = unit.get("config") if isinstance(unit.get("config"), dict) else {}
        phases = []
        for phase in unit.get("phases") or []:
            if not isinstance(phase, dict):
                continue
            phase_status = phase.get("status") or "not_recorded"
            phases.append({
                "phase": str(phase.get("phase") or NOT_RECORDED),
                "status": str(phase_status),
                "status_class": status_class(phase_status),
                "started_at": phase.get("started_at") or NOT_RECORDED,
                "finished_at": phase.get("finished_at") or NOT_RECORDED,
                "elapsed": _elapsed(phase.get("elapsed_s")),
                "error": redact_text(str(phase["error"])) if phase.get("error") else NOT_RECORDED,
                "job_id": str(phase.get("job_id")) if phase.get("job_id") else NOT_RECORDED,
                "measured": _measured_block(phase.get("measured_resources")),
            })
        units.append({
            "unit_id": str(unit.get("unit_id") or NOT_RECORDED),
            "status": str(status),
            "status_class": status_class(status),
            "elapsed": _elapsed(unit.get("elapsed_s")),
            "out_name": unit.get("out_name") or NOT_RECORDED,
            "cell_types": redact_obj(config.get("cell_types")) if config.get("cell_types") is not None else NOT_RECORDED,
            "run_dir": display_path(unit.get("run_dir")),
            "job_id": str(unit.get("job_id")) if unit.get("job_id") else NOT_RECORDED,
            "inputs": redact_obj(unit.get("inputs")) if unit.get("inputs") else NOT_RECORDED,
            "phases": phases,
        })
    return units


def _resources(record: dict[str, Any], units: list[dict[str, Any]]) -> dict[str, Any]:
    estimated = record.get("estimated_resources") if isinstance(record.get("estimated_resources"), dict) else {}
    if estimated.get("status") != "recorded":
        estimated_view = {"status": "not_recorded", "wall": None, "memory": None, "source": None}
    else:
        estimated_view = {
            "status": "recorded",
            "wall": estimated.get("wall"),
            "memory": estimated.get("memory"),
            "source": estimated.get("source") or "recommendation.resource_estimate",
            "resource_decision": (
                estimated.get("resource_decision")
                if isinstance(estimated.get("resource_decision"), dict) else None
            ),
        }
    frozen = record.get("frozen_config") if isinstance(record.get("frozen_config"), dict) else {}
    method = frozen.get("method_config") if isinstance(frozen.get("method_config"), dict) else {}
    configured = {key: method.get(key) for key in _CONFIGURED_KEYS if method.get(key) is not None}
    scheduler = "not recorded"
    execution = record.get("execution") if isinstance(record.get("execution"), dict) else {}
    if execution.get("scheduler"):
        scheduler = str(execution.get("scheduler"))
    return {
        "estimated": estimated_view,
        "configured": configured or {"status": "not_recorded"},
        "measured": _measured_block(record.get("measured_resources")),
        "phase_measured": [
            {
                "unit_id": unit["unit_id"],
                "phase": phase["phase"],
                "measured": phase["measured"],
            }
            for unit in units
            for phase in unit["phases"]
            if phase["measured"]["status"] == "recorded"
        ],
        "scheduler": scheduler,
        "slurm": scheduler == "slurm",
    }


def _results(record: dict[str, Any]) -> dict[str, Any]:
    files = []
    rows = list(record.get("result_paths") or [])
    for unit in record.get("units") or []:
        if isinstance(unit, dict):
            rows.extend(unit.get("result_paths") or [])
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("path"):
            continue
        kind = str(row.get("kind") or "file")
        name = display_path(row.get("path"))
        unit_id = str(row.get("unit_id") or "")
        key = (kind, name, unit_id)
        if key in seen:
            continue
        seen.add(key)
        files.append({"kind": kind, "name": name, "unit_id": unit_id or NOT_RECORDED})
    errors = []
    for item in record.get("errors") or []:
        if isinstance(item, dict) and item.get("kind") == "report":
            continue
        if isinstance(item, dict) and item.get("message"):
            errors.append(redact_text(f"{item.get('kind') or 'error'}: {item['message']}"))
        elif isinstance(item, str) and item.strip():
            errors.append(redact_text(item.strip()))
    return {"files": files, "errors": errors}


def _figure_jobs(record: dict[str, Any]) -> list[dict[str, Any]]:
    from .run_report import figure_section

    jobs: list[dict[str, Any]] = []
    for unit_id, delivery in _deliveries(record):
        section = figure_section(delivery, Path("."))
        for figure in section.get("figures") or []:
            jobs.append({
                "unit_id": unit_id,
                "category": figure.get("category") or "figure",
                "title": figure.get("title") or "Figure",
                "status": figure.get("status") or "generated",
                "status_class": status_class(figure.get("status")),
                "caption": figure.get("caption") or figure.get("title") or "Figure",
                "description": figure.get("description") or "",
                "interpretation": figure.get("interpretation") or "",
                "limitations": figure.get("limitations") or "",
                "analysis_stage": figure.get("analysis_stage") or "",
                "generation_method": figure.get("generation_method") or "",
                "source_artifacts": list(figure.get("source_artifacts") or []),
                "paper_panel": figure.get("paper_panel") or "",
                "paper_difference": figure.get("paper_difference") or "",
                "source": figure.get("source") or "",
                "embed": bool(figure.get("embed")),
                "shown": True,
                "recorded_execution": _raw_execution(delivery, figure.get("category")),
                "recorded_decision": _raw_decision(delivery, figure.get("category")),
            })
        for note in section.get("notes") or []:
            raw_status = note.get("status") or "pending"
            jobs.append({
                "unit_id": unit_id,
                "category": note.get("category") or "figure",
                "title": note.get("title") or "Figure",
                "status": raw_status,
                "status_class": status_class(raw_status),
                "caption": "",
                "description": note.get("description") or note.get("reason") or "",
                "interpretation": note.get("interpretation") or "",
                "limitations": note.get("limitations") or "",
                "analysis_stage": note.get("analysis_stage") or "",
                "generation_method": note.get("generation_method") or "",
                "source_artifacts": list(note.get("source_artifacts") or []),
                "paper_panel": note.get("paper_panel") or "",
                "paper_difference": note.get("paper_difference") or "",
                "reason": note.get("reason") or "",
                "source": "",
                "embed": False,
                "shown": False,
                "recorded_execution": _raw_execution(delivery, note.get("category")),
                "recorded_decision": _raw_decision(delivery, note.get("category")),
            })
    return jobs


def _raw_execution(delivery: dict[str, Any] | None, category: Any) -> str:
    for row in (delivery or {}).get("figures") or []:
        if isinstance(row, dict) and str(row.get("category") or "") == str(category or ""):
            return str(row.get("execution") or "")
    return ""


def _raw_decision(delivery: dict[str, Any] | None, category: Any) -> str:
    for row in (delivery or {}).get("figures") or []:
        if isinstance(row, dict) and str(row.get("category") or "") == str(category or ""):
            return str(row.get("decision") or "")
    return ""


def _deliveries(record: dict[str, Any]):
    units = [unit for unit in (record.get("units") or []) if isinstance(unit, dict)]
    parent = record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else None
    scoped = bool(parent and parent.get("unit_scoped") is True)
    if len(units) > 1 or scoped:
        for unit in units:
            delivery = unit.get("figure_delivery") if isinstance(unit.get("figure_delivery"), dict) else None
            yield unit.get("unit_id"), delivery
        return
    if parent is not None:
        yield (units[0].get("unit_id") if units else None), parent
        return
    if units and isinstance(units[0].get("figure_delivery"), dict):
        yield units[0].get("unit_id"), units[0]["figure_delivery"]


def _provenance(record: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    execution = record.get("execution") if isinstance(record.get("execution"), dict) else {}
    image_keys = ("image", "image_digest", "container", "sif", "container_image")
    images = {}
    for key in image_keys:
        if frozen.get(key) not in (None, "", [], {}):
            images[key] = redact_obj(frozen.get(key))
        if isinstance(record.get(key), (str, dict, list)) and record.get(key) not in (None, "", [], {}):
            images[key] = redact_obj(record.get(key))
    stored = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
    return {
        "software_version": stored.get("software_version") or NOT_RECORDED,
        "git_commit": stored.get("git_commit") or NOT_RECORDED,
        "execution_id": record.get("execution_id") or NOT_RECORDED,
        "task_id": record.get("task_id") or NOT_RECORDED,
        "run_id": record.get("run_id") or NOT_RECORDED,
        "executor_id": execution.get("executor_id") or NOT_RECORDED,
        "runtime": stored.get("runtime") or record.get("runtime_identity") or NOT_RECORDED,
        "execution_mode": execution.get("mode") or NOT_RECORDED,
        "scheduler": execution.get("scheduler") or NOT_RECORDED,
        "images": images or {"status": "not_recorded"},
        "source": "execution record fields provenance, execution, and frozen_config",
    }


def _recorded_limitations(record: dict[str, Any]) -> list[str]:
    presentation = record.get("presentation") if isinstance(record.get("presentation"), dict) else {}
    found = []
    for item in presentation.get("skipped_analyses") or []:
        text = str(item).strip()
        if text:
            found.append(redact_text(text))
    return found


def refresh_summary(evidence: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the summary after figure files have been copied or withheld."""
    evidence["summary"] = _summary(evidence)
    return evidence["summary"]


def _summary(evidence: dict[str, Any]) -> dict[str, Any]:
    buckets = {"Completed": [], "Failed": [], "Skipped": [], "Pending": [], "Unavailable": [], "Running": [], "Planned": []}
    for unit in evidence["workflow"]["units"]:
        buckets.setdefault(unit["status_class"], []).append(f"unit {unit['unit_id']}")
        for phase in unit["phases"]:
            buckets.setdefault(phase["status_class"], []).append(
                f"unit {unit['unit_id']} phase {phase['phase']}"
            )
    figures = evidence.get("figures") if isinstance(evidence.get("figures"), dict) else {}
    for figure in list(figures.get("shown") or []) + list(figures.get("withheld") or []):
        buckets.setdefault(figure["status_class"], []).append(f"figure {figure['title']}")
    return {
        "parent_status": evidence["run"]["status"],
        "parent_class": evidence["run"]["status_class"],
        "buckets": {key: value for key, value in buckets.items() if value},
    }


def evidence_json(evidence: dict[str, Any]) -> str:
    """Stable JSON for a notebook code cell."""
    return json.dumps(public_evidence(evidence), indent=2, sort_keys=True, ensure_ascii=False, default=str)
