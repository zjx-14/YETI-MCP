"""Frozen-plan gate shared by the local ledger and the remote progress job.

The progress host may not import this package. ``render_frozen_driver`` copies
this file into the work directory, and the shell calls that copy. Decisions
stay here; the shell does not infer phases, artifacts, or failure policy.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shlex
import sys
import threading
from pathlib import Path
from typing import Any

WORKFLOW_SCHEMA = "workflow-plan-1"
JOURNAL_SCHEMA = "workflow-journal-1"
_TERMINAL = {"SUCCEEDED", "FAILED", "SKIPPED", "BLOCKED"}
_OPEN = {"PREPARED", "RUNNING", "UNKNOWN"}


def _unready_artifact_ask(artifact_id: str, producer: str, state: str) -> str:
    """Ask the user how to fill an unready input. Downstream still does not consume it."""
    name = str(artifact_id or "")
    source = str(producer or "")
    if source in {"motif", "motif_import", "annotation"} or "motif" in name:
        return (
            f"Motif product {name} is not READY ({state}). "
            "If motif scoring or import has not finished, ask whether to run that step. "
            "Otherwise ask the user to provide the motif output. "
            "A later step does not consume this artifact until it is READY."
        )
    if source in {"caller", "prep", "peaks", "pseudocutsite", "pseudobulk"}:
        return (
            f"Artifact {name} from {source} is not READY ({state}). "
            "Ask whether to run the corresponding prep or caller step, "
            "or ask the user to provide the file. "
            "A later step does not consume this artifact until it is READY."
        )
    return (
        f"Artifact {name} is not READY ({state}). "
        "Ask the user to provide it, or to run the step that produces it. "
        "A later step does not consume this artifact until it is READY."
    )


def classify_contract(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Frozen contract, explicit legacy, or blocked. Never a silent phase fallback."""
    plan = plan if isinstance(plan, dict) else {}
    workflow = plan.get("workflow")
    if not isinstance(workflow, dict):
        return {"mode": "legacy", "reason": "no workflow contract", "phases": []}
    if workflow.get("schema") != WORKFLOW_SCHEMA or not isinstance(workflow.get("steps"), list) or not workflow.get("steps"):
        return {"mode": "blocked", "reason": "workflow contract is missing or invalid", "phases": []}
    if workflow.get("frozen") is not True:
        return {"mode": "blocked", "reason": "workflow contract is not frozen", "phases": []}
    task_id = str(plan.get("task_id") or "")
    if not task_id.startswith("task-"):
        return {"mode": "blocked", "reason": "task identity is missing", "phases": []}
    recorded = workflow.get("plan_revision")
    current = plan.get("plan_revision")
    if recorded not in (None, current) and current not in (None, recorded):
        return {"mode": "blocked", "reason": "plan revision does not match the frozen contract", "phases": []}
    phases = [
        str(step.get("step_id"))
        for step in workflow["steps"]
        if isinstance(step, dict) and step.get("top_level", True) and step.get("step_id") not in {None, "evaluate.mpbs"}
    ]
    if not phases:
        return {"mode": "blocked", "reason": "workflow contract has no steps", "phases": []}
    return {"mode": "frozen", "reason": "", "phases": phases, "workflow": workflow}


def normalize_execution_result(result: dict[str, Any] | None = None, *, exc: BaseException | None = None, exit_code: Any = None) -> dict[str, Any]:
    """One status for a Python exception, a Slurm exit code, and a returned failure."""
    if exc is not None:
        return {"status": "FAILED", "exit_code": 1, "ok": False, "verified": True, "error": str(exc), "source": "exception"}
    if exit_code not in (None, 0, "0"):
        return {"status": "FAILED", "exit_code": exit_code, "ok": False, "verified": True, "error": f"exit code {exit_code}", "source": "exit_code"}
    body = dict(result or {})
    if body.get("unverified") or body.get("exit_code") is None and body.get("ok") is not False and not body.get("verified"):
        return {"status": "UNKNOWN", "ok": False, "verified": False, "error": body.get("error") or "exit code was not recorded", "source": "result"}
    if body.get("ok") is False or body.get("products_verified") is False or body.get("business_ok") is False:
        return {"status": "FAILED", "exit_code": body.get("exit_code", 1), "ok": False, "verified": True, "error": body.get("error") or "step failed", "source": "result"}
    return {"status": "SUCCEEDED", "exit_code": body.get("exit_code", 0), "ok": True, "verified": True, "error": "", "source": "result"}


def _failure_effect(step: dict[str, Any], action: str, reason: str = "") -> str:
    if action == "UNKNOWN":
        return "RECONCILE_REQUIRED"
    if action == "SKIPPED" and "unit-local" in reason:
        return "SKIP_UNIT_REMAINDER"
    if action in {"BLOCKED", "FAILED"} and step.get("failure_policy") == "isolate_unit":
        return "SKIP_UNIT_REMAINDER"
    if action == "SKIPPED" and step.get("optional"):
        return "SKIP_OPTIONAL_STEP"
    if action in {"BLOCKED", "FAILED"}:
        return "BLOCK_DEPENDENTS"
    if action == "SKIPPED":
        return "SKIP_OPTIONAL_STEP"
    return "RUN"


def workflow_decision(plan: dict[str, Any] | None, journal: dict[str, Any] | None = None, artifact_status: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """The frozen contract plus current eligibility. Executors do not recompute it."""
    classified = classify_contract(plan if isinstance(plan, dict) else {})
    plan = plan if isinstance(plan, dict) else {}
    if classified["mode"] != "frozen":
        return {
            "schema": "workflow-decision-1",
            "mode": classified["mode"],
            "legacy": classified["mode"] == "legacy",
            "reason": classified.get("reason") or "",
            "task_id": plan.get("task_id"),
            "plan_revision": plan.get("plan_revision"),
            "workflow_contract_version": WORKFLOW_SCHEMA,
            "phases": [],
            "steps": [],
            "artifacts": [],
            "units": [],
            "executes": False,
        }
    workflow = classified["workflow"]
    units = [str(unit.get("unit_id")) for unit in plan.get("units") or [] if isinstance(unit, dict) and unit.get("unit_id")]
    if not units:
        units = ["run"]
    record = journal if isinstance(journal, dict) else {
        "task_id": plan.get("task_id"),
        "plan_revision": plan.get("plan_revision"),
        "attempts": [],
        "artifacts": [],
    }
    views = artifact_status if artifact_status is not None else _views_from_journal(plan, record)
    rows: list[dict[str, Any]] = []
    for step in workflow.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if not step.get("top_level", True):
            rows.append({
                "step_id": step.get("step_id"),
                "parent_step_id": step.get("parent_step_id"),
                "top_level": False,
                "action": "INSIDE_PARENT",
                "effect": "INSIDE_PARENT",
                "submit": False,
                "unit_id": None,
                "inputs": list(step.get("inputs") or []),
                "outputs": list(step.get("outputs") or []),
                "optional": bool(step.get("optional")),
                "failure_policy": step.get("failure_policy"),
                "condition": step.get("condition") or "selected_by_request",
                "condition_result": "selected",
                "reason": "internal step; not a task",
            })
            continue
        scope = units if step.get("failure_policy") == "isolate_unit" and units != ["run"] else ["run"]
        for unit_id in scope:
            decision = decide_step(workflow, record, str(step.get("step_id")), None if unit_id == "run" else unit_id, views)
            action = str(decision.get("action") or "BLOCKED")
            reason = str(decision.get("reason") or "")
            rows.append({
                "step_id": step.get("step_id"),
                "unit_id": unit_id,
                "top_level": True,
                "action": action,
                "effect": _failure_effect(step, action, reason),
                "submit": bool(decision.get("submit")),
                "inputs": list(step.get("inputs") or []),
                "outputs": list(step.get("outputs") or []),
                "optional": bool(step.get("optional")),
                "failure_policy": step.get("failure_policy"),
                "condition": step.get("condition") or "selected_by_request",
                "condition_result": "selected",
                "reason": reason,
                "artifact": decision.get("artifact"),
                "depends_on": list(step.get("depends_on") or []),
            })
    return {
        "schema": "workflow-decision-1",
        "mode": "frozen",
        "legacy": False,
        "reason": "",
        "task_id": plan.get("task_id"),
        "plan_revision": plan.get("plan_revision") or workflow.get("plan_revision"),
        "workflow_contract_version": workflow.get("schema") or WORKFLOW_SCHEMA,
        "executor": (plan.get("decision") or {}).get("selected_path") or workflow.get("execution"),
        "phases": list(classified["phases"]),
        "steps": rows,
        "artifacts": list(workflow.get("artifacts") or []),
        "units": units,
        "unit_failure_policy": plan.get("unit_failure_policy"),
        "failure_policy": workflow.get("failure_policy") or {},
        "executes": False,
    }


def operation_key(task_id: str, revision: Any, step_id: str, unit_id: str | None) -> str:
    raw = f"{task_id}|{revision}|{step_id}|{unit_id or 'run'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def verify_artifact(artifact: dict[str, Any], path: str | None, provenance: dict[str, Any] | None, expected: dict[str, Any] | None = None) -> dict[str, Any]:
    """READY only after the file, its format, and its task identity all check out."""
    artifact_id = str((artifact or {}).get("artifact_id") or "")
    kind = str((artifact or {}).get("type") or "")
    provenance = provenance or {}
    expected = expected or {}
    if not path:
        return {"artifact_id": artifact_id, "status": "MISSING", "reason": "path is not recorded"}
    data: bytes | None = None
    if os.path.isfile(path):
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": str(exc)}
        if kind == "bam":
            data = _bam_payload(data, path)
    else:
        executor = _bound_ssh_executor()
        if executor is None:
            return {"artifact_id": artifact_id, "status": "MISSING", "reason": "path is not a file"}
        status, detail = _remote_classify(executor, path)
        if status == "UNKNOWN":
            return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": detail or "execution host did not answer"}
        if status == "EMPTY":
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "file is empty"}
        if status != "FILE":
            return {"artifact_id": artifact_id, "status": "MISSING", "reason": "path is not a file"}
        data, error = _remote_sample(executor, path, kind)
        if data is None:
            return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": error or "could not read the file on the execution host"}
    if not data:
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": "file is empty"}
    format_error = _format_error(kind, data)
    if format_error:
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": format_error}
    fields = ["task_id", "step_id", "attempt_id"]
    for extra in ("plan_revision", "unit_id", "operation_key"):
        if extra in expected or extra in provenance:
            fields.append(extra)
    for field in fields:
        if provenance.get(field) in (None, ""):
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "provenance does not name the task, step, and attempt"}
        if expected.get(field) not in (None, "") and provenance.get(field) != expected.get(field):
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": f"provenance {field} does not match this task"}
    return {"artifact_id": artifact_id, "status": "READY", "path": path}


def accept_step_output(artifact: dict[str, Any], path: str | None, provenance: dict[str, Any] | None, expected: dict[str, Any] | None = None) -> dict[str, Any]:
    """One entry for every step output. A stored status or ``ok`` flag is not consulted."""
    provenance = dict(provenance or {})
    provenance.pop("status", None)
    provenance.pop("ok", None)
    required = ("task_id", "plan_revision", "step_id", "unit_id", "attempt_id", "operation_key")
    artifact_id = str((artifact or {}).get("artifact_id") or "")
    for field in required:
        if provenance.get(field) in (None, ""):
            return {
                "artifact_id": artifact_id,
                "status": "INVALID",
                "reason": "provenance must name the task, plan revision, step, unit, attempt, and operation",
            }
    identity = dict(expected or provenance)
    identity.setdefault("step_id", (artifact or {}).get("producer") or provenance.get("step_id"))
    view = verify_artifact(artifact, path, provenance, identity)
    view["task_id"] = provenance.get("task_id")
    view["plan_revision"] = provenance.get("plan_revision")
    view["step_id"] = provenance.get("step_id")
    view["unit_id"] = provenance.get("unit_id")
    view["attempt_id"] = provenance.get("attempt_id")
    view["operation_key"] = provenance.get("operation_key")
    return view


def declared_file_exists(path: str) -> bool:
    """Local file test. A copied gate runs on the execution host, so this disk is that host.

    The MCP client must not use this for an SSH execution. ``validate_task_input``
    reads those paths on the bound executor instead.
    """
    return bool(path) and os.path.isfile(path)


def read_declared_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def _bound_ssh_executor():
    """SSH executor for this tool call. The standalone gate copy has no package."""
    try:
        from .config import call_config
        from .executor import Executor
    except ImportError:
        return None
    cfg = call_config()
    if cfg is None:
        return None
    execution = getattr(cfg, "execution", None)
    mode = str(getattr(execution, "mode", "") or "").strip().lower()
    if mode != "ssh":
        return None
    executor = Executor(execution)
    executor.host_config = cfg
    return executor


def _remote_classify(executor: Any, path: str) -> tuple[str, str]:
    """Classify one path on the execution host. A failed probe is unknown, not missing."""
    quoted = shlex.quote(path)
    script = (
        f"if ! test -e {quoted}; then echo MISSING; "
        f"elif test -d {quoted}; then "
        f"if find {quoted} -mindepth 1 -maxdepth 1 -print -quit | grep -q .; "
        f"then echo DIR; else echo DIR_EMPTY; fi; "
        f"elif ! test -f {quoted}; then echo NOT_FILE; "
        f"elif ! test -r {quoted}; then echo UNREADABLE; "
        f"elif ! test -s {quoted}; then echo EMPTY; "
        f"else echo FILE; fi"
    )
    result = executor.run(script, timeout=60, effect=False)
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    status = lines[-1] if lines else ""
    known = {"MISSING", "DIR", "DIR_EMPTY", "NOT_FILE", "UNREADABLE", "EMPTY", "FILE"}
    if status in known:
        return status, ""
    detail = (result.stderr or result.stdout or "execution host did not answer").strip()
    return "UNKNOWN", detail


def _remote_prefix(executor: Any, path: str, limit: int) -> tuple[bytes | None, str]:
    import base64

    quoted = shlex.quote(path)
    script = f"head -c {int(limit)} {quoted} | base64 | tr -d '\\n'"
    result = executor.run(script, timeout=120, effect=False)
    raw = "".join((result.stdout or "").split())
    if not result.ok or not raw:
        detail = (result.stderr or result.stdout or "could not read the file on the execution host").strip()
        return None, detail
    try:
        return base64.b64decode(raw), ""
    except Exception as exc:
        return None, str(exc)


def _remote_sample(executor: Any, path: str, kind: str) -> tuple[bytes | None, str]:
    if kind == "bam":
        return _remote_bam_payload(executor, path)
    data, error = _remote_prefix(executor, path, 1_048_576)
    if data is None:
        return None, error
    return data, error


def _validate_remote_input(
    executor: Any,
    spec: dict[str, Any],
    path: str,
    unit: str,
    kind: str,
    artifact_id: str,
) -> dict[str, Any]:
    """READY only after the execution host shows a readable file or a populated directory."""
    status, detail = _remote_classify(executor, path)
    if status == "UNKNOWN":
        return {
            "artifact_id": artifact_id,
            "status": "UNKNOWN",
            "reason": detail or "execution host did not answer",
            "physical_location": path,
            "unit_id": unit,
        }
    if kind == "directory" or (kind == "reference_bundle" and status in {"DIR", "DIR_EMPTY"}):
        if status == "DIR":
            return {
                "artifact_id": artifact_id,
                "status": "READY",
                "reason": "",
                "physical_location": path,
                "unit_id": unit,
                "validation_evidence": "directory checked on the execution host",
            }
        if status == "DIR_EMPTY":
            reason = "reference bundle is empty" if kind == "reference_bundle" else "directory is empty"
            return {
                "artifact_id": artifact_id,
                "status": "INVALID",
                "reason": reason,
                "physical_location": path,
                "unit_id": unit,
            }
        if status == "MISSING":
            reason = "input path is not a directory"
        elif status == "UNREADABLE":
            return {
                "artifact_id": artifact_id,
                "status": "UNKNOWN",
                "reason": "input path is not readable on the execution host",
                "physical_location": path,
                "unit_id": unit,
            }
        else:
            reason = "input path is not a directory"
        return {
            "artifact_id": artifact_id,
            "status": "MISSING",
            "reason": reason,
            "physical_location": path,
            "unit_id": unit,
        }
    if status != "FILE":
        if status == "EMPTY":
            return {
                "artifact_id": artifact_id,
                "status": "INVALID",
                "reason": "file is empty",
                "physical_location": path,
                "unit_id": unit,
            }
        if status == "UNREADABLE":
            return {
                "artifact_id": artifact_id,
                "status": "UNKNOWN",
                "reason": "input path is not readable on the execution host",
                "physical_location": path,
                "unit_id": unit,
            }
        return {
            "artifact_id": artifact_id,
            "status": "MISSING",
            "reason": "input path is not a file",
            "physical_location": path,
            "unit_id": unit,
        }
    data, error = _remote_sample(executor, path, kind)
    if data is None:
        return {
            "artifact_id": artifact_id,
            "status": "UNKNOWN",
            "reason": error or "could not read the file on the execution host",
            "physical_location": path,
            "unit_id": unit,
        }
    if not data:
        return {
            "artifact_id": artifact_id,
            "status": "INVALID",
            "reason": "file is empty",
            "physical_location": path,
            "unit_id": unit,
        }
    if kind == "bam":
        data = _bam_payload(data, path)
    if kind == "bam" and not data.startswith(b"BAM\x01"):
        return {
            "artifact_id": artifact_id,
            "status": "INVALID",
            "reason": "bam magic is missing",
            "physical_location": path,
            "unit_id": unit,
        }
    if kind == "bai" and not data.startswith(b"BAI\x01"):
        return {
            "artifact_id": artifact_id,
            "status": "INVALID",
            "reason": "index does not match bam",
            "physical_location": path,
            "unit_id": unit,
        }
    if kind == "bed":
        error = _format_error("bed", data)
        if error:
            return {
                "artifact_id": artifact_id,
                "status": "INVALID",
                "reason": error,
                "physical_location": path,
                "unit_id": unit,
            }
    lengths = spec.get("chromosome_lengths") if isinstance(spec.get("chromosome_lengths"), dict) else {}
    if kind == "bam" and lengths:
        names = set(_bam_reference_names(data))
        declared = {str(name) for name in lengths}
        if names and declared and names.isdisjoint(declared):
            return {
                "artifact_id": artifact_id,
                "status": "INVALID",
                "reason": "bam references do not match chromosome metadata",
                "physical_location": path,
                "unit_id": unit,
            }
    return {
        "artifact_id": artifact_id,
        "status": "READY",
        "reason": "",
        "physical_location": path,
        "unit_id": unit,
        "validation_evidence": f"{kind} format checked on the execution host",
    }


def _bam_payload(data: bytes, path: str | None = None) -> bytes:
    """Return uncompressed BAM bytes. A coordinate-sorted BAM is BGZF."""
    if data.startswith(b"BAM\x01"):
        return data
    if not data.startswith(b"\x1f\x8b"):
        return data
    if path:
        try:
            with gzip.open(path, "rb") as handle:
                decoded = handle.read(8_000_000)
            if decoded:
                return decoded
        except OSError:
            pass
    try:
        decoded = gzip.decompress(data)
    except Exception:
        return data
    return decoded or data


def _remote_bam_payload(executor: Any, path: str) -> tuple[bytes | None, str]:
    """Read the BAM header on the execution host, including a BGZF file."""
    import base64

    quoted = shlex.quote(path)
    encoded = (
        "python3 - <<'PY'\n"
        "import base64, gzip, sys\n"
        f"path = {quoted}\n"
        "raw = open(path, 'rb').read(4)\n"
        "opener = gzip.open if raw.startswith(b'\\x1f\\x8b') else open\n"
        "with opener(path, 'rb') as handle:\n"
        "    sys.stdout.write(base64.b64encode(handle.read(8000000)).decode('ascii'))\n"
        "PY"
    )
    packed = executor.run(encoded, timeout=120, effect=False)
    text = "".join((packed.stdout or "").split())
    if not packed.ok or not text:
        detail = (packed.stderr or packed.stdout or "could not read the BAM on the execution host").strip()
        return None, detail
    try:
        return base64.b64decode(text), ""
    except Exception as exc:
        return None, str(exc)


def _bam_reference_names(data: bytes) -> list[str]:
    data = _bam_payload(data)
    if not data.startswith(b"BAM\x01") or len(data) < 8:
        return []
    length = int.from_bytes(data[4:8], "little")
    text = data[8:8 + length]
    names = []
    for line in text.split(b"\n"):
        if not line.startswith(b"@SQ"):
            continue
        for field in line.split(b"\t"):
            if field.startswith(b"SN:"):
                names.append(field[3:].decode("ascii", "replace"))
    return names


def _location_for(spec: dict[str, Any], unit_id: str | None) -> str:
    locations = spec.get("locations") if isinstance(spec.get("locations"), dict) else {}
    unit = unit_id or "run"
    if unit in locations:
        return str(locations.get(unit) or "")
    if "run" in locations and unit == "run":
        return str(locations.get("run") or "")
    if spec.get("scope") == "task" and len(locations) == 1:
        return str(next(iter(locations.values())) or "")
    return str(spec.get("physical_location") or "") if spec.get("scope") != "unit" else ""


def validate_task_input(spec: dict[str, Any], unit_id: str | None = None) -> dict[str, Any]:
    """READY only after the declared file or genome value is checked. Paths are not scanned."""
    artifact_id = str(spec.get("artifact_id") or "")
    kind = str(spec.get("format") or spec.get("type") or "")
    unit = unit_id or "run"
    scope = str(spec.get("scope") or "task")
    spec_unit = str(spec.get("unit_id") or "")
    if scope == "unit" and spec_unit and spec_unit not in {unit, "run"}:
        return {"artifact_id": artifact_id, "status": "MISSING", "reason": "input artifact belongs to another unit", "unit_id": unit}
    if kind == "genome_build":
        build = str(spec.get("genome_build") or "").strip()
        if not build or spec.get("validation_status") == "unresolved":
            return {"artifact_id": artifact_id, "status": "BLOCKED", "reason": "genome is unresolved", "unit_id": unit, "validation_evidence": "no confirmed genome build"}
        return {
            "artifact_id": artifact_id,
            "status": "READY",
            "reason": "",
            "unit_id": unit,
            "genome_build": build,
            "physical_location": "",
            "validation_evidence": "confirmed genome build",
        }
    path = _location_for(spec, unit)
    required_genome = str(spec.get("required_genome") or "")
    recorded_genome = str(spec.get("genome_build") or "")
    if required_genome and recorded_genome and required_genome != recorded_genome:
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": "genome does not match the frozen plan", "unit_id": unit}
    if not path:
        return {"artifact_id": artifact_id, "status": "MISSING", "reason": "input path is not declared", "unit_id": unit}
    remote = _bound_ssh_executor()
    if remote is not None:
        return _validate_remote_input(remote, spec, path, unit, kind, artifact_id)
    if kind == "directory":
        if not os.path.isdir(path):
            return {"artifact_id": artifact_id, "status": "MISSING", "reason": "input path is not a directory", "physical_location": path, "unit_id": unit}
        try:
            populated = any(Path(path).iterdir())
        except OSError as exc:
            return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": str(exc), "physical_location": path, "unit_id": unit}
        if not populated:
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "directory is empty", "physical_location": path, "unit_id": unit}
        return {
            "artifact_id": artifact_id,
            "status": "READY",
            "reason": "",
            "physical_location": path,
            "unit_id": unit,
            "validation_evidence": "directory exists",
        }
    if kind == "reference_bundle" and os.path.isdir(path):
        try:
            populated = any(Path(path).iterdir())
        except OSError as exc:
            return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": str(exc), "physical_location": path, "unit_id": unit}
        if not populated:
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "reference bundle is empty", "physical_location": path, "unit_id": unit}
        return {
            "artifact_id": artifact_id,
            "status": "READY",
            "reason": "",
            "physical_location": path,
            "unit_id": unit,
            "validation_evidence": "reference bundle directory checked",
        }
    if not declared_file_exists(path):
        return {"artifact_id": artifact_id, "status": "MISSING", "reason": "input path is not a file", "physical_location": path, "unit_id": unit}
    try:
        data = read_declared_bytes(path)
    except OSError as exc:
        return {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": str(exc), "physical_location": path, "unit_id": unit}
    if not data:
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": "file is empty", "physical_location": path, "unit_id": unit}
    if kind == "bam":
        data = _bam_payload(data, path)
    if kind == "bam" and not data.startswith(b"BAM\x01"):
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": "bam magic is missing", "physical_location": path, "unit_id": unit}
    if kind == "bai" and not data.startswith(b"BAI\x01"):
        return {"artifact_id": artifact_id, "status": "INVALID", "reason": "index does not match bam", "physical_location": path, "unit_id": unit}
    if kind == "bed":
        error = _format_error("bed", data)
        if error:
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": error, "physical_location": path, "unit_id": unit}
    lengths = spec.get("chromosome_lengths") if isinstance(spec.get("chromosome_lengths"), dict) else {}
    if kind == "bam" and lengths:
        names = set(_bam_reference_names(data))
        declared = {str(name) for name in lengths}
        if names and declared and names.isdisjoint(declared):
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "bam references do not match chromosome metadata", "physical_location": path, "unit_id": unit}
    return {
        "artifact_id": artifact_id,
        "status": "READY",
        "reason": "",
        "physical_location": path,
        "unit_id": unit,
        "validation_evidence": f"{kind} format checked",
    }


def assess_declared_inputs(plan: dict[str, Any], step_id: str, unit_id: str | None = None) -> dict[str, Any]:
    """Block a formal step whose declared external inputs are not READY."""
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else plan
    steps = _steps(workflow if isinstance(workflow, dict) else {})
    step = steps.get(step_id) or {}
    specs = {
        str(item.get("artifact_id")): item
        for item in (workflow.get("artifacts") or [])
        if isinstance(item, dict)
    }
    locations: dict[str, str] = {}
    for artifact_id in step.get("inputs") or []:
        spec = specs.get(str(artifact_id)) or {}
        if str(artifact_id).startswith("input.") and spec.get("source_type") not in {"task_input", "external_reference"}:
            return {
                "action": "BLOCKED",
                "submit": False,
                "reason": "input provenance is not an external input",
                "artifact": artifact_id,
                "artifact_status": "INVALID",
                "step_id": step_id,
                "unit_id": unit_id or "run",
            }
        if spec.get("source_type") not in {"task_input", "external_reference"}:
            continue
        view = validate_task_input(spec, unit_id)
        if view.get("status") != "READY":
            state = "UNKNOWN" if view.get("status") == "UNKNOWN" else ("BLOCKED" if view.get("status") in {"BLOCKED", "INVALID", "MISSING"} else view.get("status"))
            action = "UNKNOWN" if state == "UNKNOWN" else "BLOCKED"
            return {
                "action": action,
                "submit": False,
                "reason": view.get("reason") or "input artifact is not ready",
                "artifact": artifact_id,
                "artifact_status": view.get("status"),
                "step_id": step_id,
                "unit_id": unit_id or "run",
            }
        if view.get("physical_location"):
            locations[str(artifact_id)] = str(view["physical_location"])
    return {"action": "RUN", "submit": True, "locations": locations, "step_id": step_id, "unit_id": unit_id or "run"}


def resolve_physical_location(plan: dict[str, Any], artifact_id: str, *, unit_id: str | None = None, executor: str | None = None) -> str:
    """Return the location recorded for this artifact. Do not search the work directory."""
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    for artifact in workflow.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("artifact_id") != artifact_id:
            continue
        locations = artifact.get("locations") if isinstance(artifact.get("locations"), dict) else {}
        if executor and locations.get(executor):
            return str(locations[executor])
        unit = unit_id or ""
        if unit and locations.get(unit):
            return str(locations[unit])
        if artifact.get("physical_location"):
            return str(artifact["physical_location"])
    paths = plan.get("artifact_paths") if isinstance(plan.get("artifact_paths"), dict) else {}
    return str(paths.get(artifact_id) or "")


def bind_executor_location(artifact: dict[str, Any], executor: str, path: str) -> dict[str, Any]:
    """Record where one executor can read an artifact. The artifact id stays the same."""
    body = dict(artifact)
    locations = dict(body.get("locations") or {})
    locations[executor] = path
    body["locations"] = locations
    body["physical_location"] = path
    return body


def relocate_artifact(view: dict[str, Any], new_path: str, *, spec: dict[str, Any], provenance: dict[str, Any], expected: dict[str, Any] | None = None, executor: str | None = None, occupied_by: dict[str, str] | None = None) -> dict[str, Any]:
    """Point an existing artifact at a new file after the file and provenance are checked again."""
    owner = (occupied_by or {}).get(new_path)
    unit = str((expected or provenance or {}).get("unit_id") or view.get("unit_id") or "")
    if owner and unit and owner not in {unit, "run"}:
        return {"artifact_id": view.get("artifact_id"), "status": "INVALID", "reason": "path belongs to another unit", "physical_location": new_path}
    checked = verify_artifact(spec, new_path, provenance, expected)
    if checked.get("status") != "READY":
        return checked
    moved = dict(view)
    moved.update(checked)
    moved["physical_location"] = new_path
    locations = dict(moved.get("locations") or {})
    if executor:
        locations[executor] = new_path
    moved["locations"] = locations
    return moved


def _format_error(kind: str, data: bytes) -> str:
    if kind == "bed":
        lines = []
        for line in data.decode("utf-8", "replace").splitlines():
            text = line.strip()
            if not text or text.startswith(("#", "track", "browser")):
                continue
            lines.append(text)
        if not lines:
            return "bed has no data rows"
        cells = lines[0].split("\t") if "\t" in lines[0] else lines[0].split()
        if len(cells) < 3:
            return "bed row does not have chrom, start, and end"
        return ""
    if kind == "image":
        if data.startswith((b"\x89PNG", b"\xff\xd8", b"%PDF", b"GIF8", b"<svg", b"<?xml")):
            return ""
        return "image bytes are not a png, jpeg, gif, pdf, or svg"
    if kind == "bam":
        if _bam_payload(data).startswith(b"BAM\x01"):
            return ""
        return "bam magic is missing"
    if kind == "bai":
        if data.startswith(b"BAI\x01"):
            return ""
        return "index does not match bam"
    if kind == "record":
        return "a record is not a file"
    if kind in {"table", "markdown", "reference_bundle", "text"}:
        text = data.decode("utf-8", "replace").strip()
        if not text:
            return "text is empty"
        if kind == "table" and "\t" not in text and "," not in text and "\n" not in text:
            return "table has no rows"
        return ""
    if not data.decode("utf-8", "replace").strip():
        return "payload is empty"
    return ""


def _steps(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(step.get("step_id")): step
        for step in workflow.get("steps") or []
        if isinstance(step, dict) and step.get("step_id")
    }


def _latest(journal: dict[str, Any], step_id: str, unit_id: str | None) -> dict[str, Any] | None:
    unit = unit_id or "run"
    rows = [
        row for row in journal.get("attempts") or []
        if isinstance(row, dict) and row.get("step_id") == step_id and (row.get("unit_id") or "run") == unit
    ]
    return rows[-1] if rows else None


def _by_key(journal: dict[str, Any], key: str) -> dict[str, Any] | None:
    rows = [row for row in journal.get("attempts") or [] if isinstance(row, dict) and row.get("operation_key") == key]
    return rows[-1] if rows else None


def decide_step(workflow: dict[str, Any], journal: dict[str, Any], step_id: str, unit_id: str | None, artifact_status: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One step decision. A recorded operation key never submits a second job."""
    steps = _steps(workflow)
    step = steps.get(step_id)
    unit = unit_id or "run"
    if not step or not step.get("top_level", True):
        return {"action": "BLOCKED", "submit": False, "reason": "step is not in the frozen plan", "step_id": step_id, "unit_id": unit}
    task_id = str(journal.get("task_id") or "")
    key = operation_key(task_id, journal.get("plan_revision"), step_id, unit)
    existing = _by_key(journal, key) or _latest(journal, step_id, unit)
    if existing:
        status = str(existing.get("status") or "")
        if existing.get("job_id") or status in _OPEN:
            if status not in _TERMINAL:
                return {"action": "UNKNOWN", "submit": False, "reason": "reconcile_no_resubmit", "attempt": existing, "operation_key": key}
        if status == "SUCCEEDED":
            return {"action": "DONE", "submit": False, "attempt": existing, "operation_key": key}
        if status == "RETRY":
            existing = None
        elif status in _TERMINAL:
            return {"action": status, "submit": False, "attempt": existing, "operation_key": key}
    for dep in step.get("depends_on") or []:
        dep_step = steps.get(str(dep), {})
        if dep_step.get("failure_policy") == "isolate_unit" and unit == "run" and step.get("failure_policy") != "isolate_unit":
            continue
        dep_unit = unit
        prior = _latest(journal, str(dep), dep_unit)
        if prior is None:
            if step.get("optional"):
                return {"action": "SKIPPED", "submit": False, "reason": "optional step predecessor has not run", "step_id": step_id, "unit_id": unit}
            return {"action": "BLOCKED", "submit": False, "reason": "predecessor has not succeeded", "depends_on": dep, "step_id": step_id, "unit_id": unit}
        status = str(prior.get("status") or "")
        if status in {"PREPARED", "RUNNING"}:
            return {"action": "WAITING", "submit": False, "reason": "predecessor is still running", "step_id": step_id, "unit_id": unit}
        if status == "UNKNOWN":
            return {"action": "UNKNOWN", "submit": False, "reason": "predecessor needs reconcile", "step_id": step_id, "unit_id": unit}
        if status == "FAILED":
            if dep_step.get("failure_policy") == "isolate_unit":
                return {"action": "SKIPPED", "submit": False, "reason": "unit-local predecessor failed", "step_id": step_id, "unit_id": unit}
            if step.get("optional"):
                return {"action": "SKIPPED", "submit": False, "reason": "optional step after a failed predecessor", "step_id": step_id, "unit_id": unit}
            return {"action": "BLOCKED", "submit": False, "reason": "predecessor failed", "depends_on": dep, "step_id": step_id, "unit_id": unit}
        if status not in {"SUCCEEDED", "SKIPPED"}:
            return {"action": "BLOCKED", "submit": False, "reason": f"predecessor is {status}", "step_id": step_id, "unit_id": unit}
    specs = {
        str(item.get("artifact_id")): item
        for item in workflow.get("artifacts") or []
        if isinstance(item, dict)
    }
    for artifact_id in step.get("inputs") or []:
        spec = specs.get(artifact_id) or {}
        if spec.get("source_type") in {"task_input", "external_reference"}:
            view = validate_task_input(spec, unit)
        else:
            view = artifact_status.get(artifact_id) or {"status": "MISSING"}
        state = str(view.get("status") or "MISSING")
        view_unit = str(view.get("unit_id") or "")
        if state == "READY" and view_unit and view_unit != unit and view_unit != "run" and unit != "run":
            state = "MISSING"
        if state == "READY":
            continue
        if step.get("optional"):
            return {"action": "SKIPPED", "submit": False, "reason": "optional step input is not ready", "artifact": artifact_id, "step_id": step_id, "unit_id": unit}
        if state == "UNKNOWN":
            return {"action": "UNKNOWN", "submit": False, "reason": view.get("reason") or "input artifact is unknown", "artifact": artifact_id, "step_id": step_id, "unit_id": unit}
        reason = view.get("reason") or ("input artifact is invalid" if state == "INVALID" else "input artifact is missing")
        producer = str(spec.get("producer") or "")
        ask = _unready_artifact_ask(artifact_id, producer, state)
        return {
            "action": "BLOCKED",
            "submit": False,
            "reason": reason,
            "artifact": artifact_id,
            "artifact_status": state,
            "step_id": step_id,
            "unit_id": unit,
            "needs_confirmation": True,
            "ask": ask,
        }
    return {"action": "RUN", "submit": True, "reason": "", "step_id": step_id, "unit_id": unit, "operation_key": key}


def _blank_journal(plan: dict[str, Any]) -> dict[str, Any]:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    return {
        "schema": JOURNAL_SCHEMA,
        "task_id": plan.get("task_id"),
        "plan_revision": plan.get("plan_revision") or workflow.get("plan_revision"),
        "authority": "remote_execution_record",
        "attempts": [],
        "artifacts": [],
        "report": None,
    }


def gate_journal(plan: dict[str, Any], journal: dict[str, Any] | None, step_id: str, unit_id: str | None, artifact_status: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Persist the decision, then allow RUN only after RUNNING is recorded."""
    classified = classify_contract(plan)
    if classified["mode"] != "frozen":
        return {"action": "BLOCKED", "submit": False, "reason": classified["reason"] or "workflow contract is not executable"}
    journal = journal if isinstance(journal, dict) else _blank_journal(plan)
    journal.setdefault("attempts", [])
    journal.setdefault("artifacts", [])
    journal["schema"] = JOURNAL_SCHEMA
    journal["task_id"] = plan.get("task_id")
    journal["plan_revision"] = plan.get("plan_revision") or (plan.get("workflow") or {}).get("plan_revision")
    views = artifact_status if artifact_status is not None else _views_from_journal(plan, journal)
    decision = decide_step(classified["workflow"], journal, step_id, unit_id, views)
    if decision.get("attempt"):
        decision["journal"] = journal
        return decision
    if not decision.get("submit") and decision.get("action") in {"WAITING", "UNKNOWN"}:
        decision["journal"] = journal
        return decision
    unit = unit_id or "run"
    key = operation_key(str(plan.get("task_id") or ""), journal.get("plan_revision"), step_id, unit)
    attempt_id = "attempt-" + key
    status = "RUNNING" if decision.get("action") == "RUN" else decision.get("action")
    attempt = {
        "attempt_id": attempt_id,
        "operation_key": key,
        "task_id": plan.get("task_id"),
        "plan_revision": journal.get("plan_revision"),
        "step_id": step_id,
        "unit_id": unit,
        "status": "PREPARED" if decision.get("action") == "RUN" else status,
        "job_id": None,
        "side_effect": False,
        "reason": decision.get("reason") or "",
    }
    journal["attempts"].append(dict(attempt))
    if decision.get("action") == "RUN":
        attempt["status"] = "RUNNING"
        journal["attempts"][-1]["status"] = "RUNNING"
    decision["attempt"] = attempt
    decision["operation_key"] = key
    decision["journal"] = journal
    return decision


def _views_from_journal(plan: dict[str, Any], journal: dict[str, Any]) -> dict[str, dict[str, Any]]:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    views: dict[str, dict[str, Any]] = {}
    recorded = [row for row in journal.get("artifacts") or [] if isinstance(row, dict)]
    for artifact in workflow.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        artifact_id = str(artifact.get("artifact_id") or "")
        rows = [row for row in recorded if row.get("artifact_id") == artifact_id]
        if not rows:
            views[artifact_id] = {"status": "MISSING", "artifact_id": artifact_id}
            continue
        last = rows[-1]
        views[artifact_id] = verify_artifact(
            artifact,
            last.get("path"),
            last,
            {"task_id": plan.get("task_id"), "step_id": artifact.get("producer"), "attempt_id": last.get("attempt_id")},
        )
    return views


def note_job(journal: dict[str, Any], step_id: str, unit_id: str | None, job_id: str) -> dict[str, Any]:
    attempt = _latest(journal, step_id, unit_id)
    if not attempt:
        return {"ok": False, "error": "attempt_missing", "submit": False}
    attempt["job_id"] = str(job_id)
    attempt["side_effect"] = True
    if attempt.get("status") == "PREPARED":
        attempt["status"] = "RUNNING"
    return {"ok": True, "submit": False, "attempt": attempt}


def complete_attempt(journal: dict[str, Any], step_id: str, unit_id: str | None, status: str, reason: str = "", artifact: dict[str, Any] | None = None, execution_status: str | None = None) -> dict[str, Any]:
    """Write step completion. A recorded execution status stays as the process result."""
    attempt = _latest(journal, step_id, unit_id)
    if not attempt:
        return {"ok": False, "error": "attempt_missing", "submit": False}
    prior = str(attempt.get("execution_status") or "")
    incoming = str(execution_status or status or "UNKNOWN")
    if prior in {"SUCCEEDED", "FAILED", "SKIPPED"} and incoming in {"SUCCEEDED", "FAILED", "SKIPPED", "UNKNOWN"} and incoming != prior:
        return {"ok": True, "submit": False, "attempt": attempt, "journal": journal}
    if prior in {"SUCCEEDED", "FAILED", "SKIPPED"}:
        execution = prior
    elif incoming == "UNKNOWN" or (attempt.get("job_id") and incoming not in _TERMINAL | {"UNKNOWN", "BLOCKED"}):
        execution = "UNKNOWN"
    else:
        execution = incoming
    attempt["execution_status"] = execution
    if execution == "SUCCEEDED":
        attempt["completion"] = str(status or "BLOCKED")
        attempt["status"] = attempt["completion"]
    else:
        attempt["completion"] = execution
        attempt["status"] = execution
    if reason:
        attempt["reason"] = reason
        attempt["completion_reason"] = reason
    if artifact and attempt.get("step_id") != "report":
        journal.setdefault("artifacts", []).append(artifact)
    return {"ok": True, "submit": False, "attempt": attempt, "journal": journal}


def defer_report(journal: dict[str, Any], status: str = "DEFERRED", reason: str = "") -> dict[str, Any]:
    """Record report delivery without changing scientific attempts."""
    science = [dict(row) for row in journal.get("attempts") or [] if row.get("step_id") != "report"]
    journal["report"] = {"step_id": "report", "status": status, "reason": reason, "task_id": journal.get("task_id")}
    journal["attempts"] = science
    return {"ok": True, "report": journal["report"], "science_statuses": {row.get("attempt_id"): row.get("status") for row in science}}


def render_blocked(reason: str) -> str:
    return "\n".join([
        "echo YETI_WORKFLOW_MODE=blocked",
        f"echo {shlex.quote(reason)}",
        "status blocked workflow",
        "exit 2",
        "",
    ])


def render_frozen_driver(plan: dict[str, Any], phases: list[str]) -> str:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    units = [str(unit.get("unit_id")) for unit in plan.get("units") or [] if isinstance(unit, dict) and unit.get("unit_id")]
    if not units:
        units = [str(unit.get("unit_id")) for unit in prepared.get("units") or [] if isinstance(unit, dict) and unit.get("unit_id")]
    steps = _steps(workflow)
    phases = [name for name in phases if name != "report"]
    local = [name for name in phases if (steps.get(name) or {}).get("failure_policy") == "isolate_unit"]
    shared = [name for name in phases if name not in local]
    if not units:
        units = ["run"]
        local, shared = [], list(phases)
    artifact_paths = {}
    for artifact in workflow.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("source_type") in {"task_input", "external_reference"}:
            continue
        artifact_id = str(artifact.get("artifact_id") or "")
        if not artifact_id:
            continue
        bound = resolve_physical_location(plan, artifact_id)
        if bound:
            artifact_paths[artifact_id] = bound
    payload = {
        "task_id": plan.get("task_id"),
        "plan_revision": plan.get("plan_revision") or workflow.get("plan_revision"),
        "workflow": workflow,
        "decision": workflow_decision(plan),
        "artifact_paths": artifact_paths,
        "preparation": {"units": [{"unit_id": unit} for unit in units if unit != "run"]},
    }
    source = Path(__file__).read_text(encoding="utf-8")
    loops = []
    if local:
        loops.append(_unit_loops(local, units))
    if shared:
        loops.append(_unit_loops(shared, ["run"]))
    return "\n".join([
        "cat > \"$ROOT/_setup/workflow_plan.json\" << 'EOF'",
        json.dumps(payload, indent=2, sort_keys=True),
        "EOF",
        "cat > \"$ROOT/_setup/workflow_gate.py\" << 'PYGATE'",
        source.rstrip("\n"),
        "PYGATE",
        "echo YETI_WORKFLOW_MODE=frozen",
        "blocked=0",
        "unknown=0",
        *loops,
        "if [ \"$unknown\" -eq 1 ]; then exit 3; fi",
        "run_report_phase",
        "if [ \"$blocked\" -eq 1 ]; then exit 2; fi",
        "",
    ])


def _unit_loops(phases: list[str], units: list[str]) -> str:
    phase_list = " ".join(shlex.quote(name) for name in phases)
    unit_list = " ".join(shlex.quote(name) for name in units)
    return "\n".join([
        "if [ \"$blocked\" -eq 0 ]; then",
        f"for unit in {unit_list}; do",
        f"  for phase in {phase_list}; do",
        "    decision=$(python3 \"$ROOT/_setup/workflow_gate.py\" gate --plan \"$ROOT/_setup/workflow_plan.json\" --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\") || decision=BLOCKED",
        "    case \"$decision\" in",
        "      RUN)",
        "        script=\"$ROOT/_setup/phases/${phase}.sbatch\"",
        "        if [ \"$phase\" = caller ] && [ -f \"$ROOT/_setup/caller.sbatch\" ]; then script=\"$ROOT/_setup/caller.sbatch\"; fi",
        "        if [ \"$unit\" != run ] && [ -f \"$ROOT/_setup/units/${unit}/${phase}.sbatch\" ]; then script=\"$ROOT/_setup/units/${unit}/${phase}.sbatch\"; fi",
        "        if [ ! -f \"$script\" ]; then",
        "          if [ \"$phase\" = figures ] || [ \"$phase\" = report ]; then",
        "            python3 \"$ROOT/_setup/workflow_gate.py\" complete --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --status SKIPPED --reason \"figures and the report wait for a later reconnect\"",
        "            status deferred \"$phase\"",
        "            continue",
        "          fi",
        "          python3 \"$ROOT/_setup/workflow_gate.py\" complete --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --status BLOCKED --reason \"execution script was not staged\"",
        "          status blocked \"$phase\"",
        "          blocked=1",
        "          break",
        "        fi",
        "        rc=0",
        "        run_phase \"$phase\" \"$script\" || rc=$?",
        "        jid=$(cat \"$ROOT/_setup/${phase}.jobid\" 2>/dev/null || true)",
        "        if [ -n \"$jid\" ]; then python3 \"$ROOT/_setup/workflow_gate.py\" note-job --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --job-id \"$jid\"; fi",
        "        if [ \"$rc\" -eq 0 ]; then",
        "          python3 \"$ROOT/_setup/workflow_gate.py\" complete --plan \"$ROOT/_setup/workflow_plan.json\" --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --status SUCCEEDED",
        "        elif [ \"$rc\" -eq 2 ]; then",
        "          python3 \"$ROOT/_setup/workflow_gate.py\" complete --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --status UNKNOWN --reason \"scheduler state was not recorded\"",
        "          status unknown \"$phase\"",
        "          unknown=1",
        "          break",
        "        else",
        "          python3 \"$ROOT/_setup/workflow_gate.py\" complete --journal \"$ROOT/_setup/workflow_journal.json\" --step \"$phase\" --unit \"$unit\" --status FAILED --reason \"slurm step failed\"",
        "          status failed \"$phase\"",
        "          blocked=1",
        "          break",
        "        fi",
        "        ;;",
        "      DONE|SKIPPED)",
        "        status skipped \"$phase\"",
        "        ;;",
        "      BLOCKED|FAILED)",
        "        status blocked \"$phase\"",
        "        blocked=1",
        "        break",
        "        ;;",
        "      UNKNOWN|WAITING)",
        "        status unknown \"$phase\"",
        "        unknown=1",
        "        break",
        "        ;;",
        "      *)",
        "        status blocked \"$phase\"",
        "        blocked=1",
        "        break",
        "        ;;",
        "    esac",
        "  done",
        "  if [ \"$unknown\" -eq 1 ] || [ \"$blocked\" -eq 1 ]; then break; fi",
        "done",
        "fi",
    ])


def frozen_report_shell() -> str:
    return "\n".join([
        "run_report_phase() {",
        "  python3 \"$ROOT/_setup/workflow_gate.py\" defer-report --journal \"$ROOT/_setup/workflow_journal.json\" --status DEFERRED --reason \"report waits for a later reconnect\"",
        "  status deferred report",
        "  return 0",
        "}",
        "",
    ])


def legacy_report_shell() -> str:
    return "\n".join([
        "report_ready() {",
        "  local found=0 dir",
        "  shopt -s nullglob",
        "  for bed in \"$ROOT\"/runs/*/footprints.bed \"$ROOT\"/runs/*/footprints_scored.bed \"$ROOT\"/runs/*/*/footprints.bed \"$ROOT\"/runs/*/*/footprints_scored.bed; do",
        "    found=1",
        "    dir=$(dirname \"$bed\")",
        "    if [ ! -f \"$dir/RUN_REPORT.md\" ] || [ ! -f \"$dir/RUN_REPORT.html\" ] || [ ! -f \"$dir/notebook/report.ipynb\" ]; then",
        "      return 1",
        "    fi",
        "  done",
        "  [ \"$found\" -eq 1 ]",
        "}",
        "run_report_phase() {",
        "  status running report",
        "  local n=0",
        "  while [ \"$n\" -lt 40 ]; do",
        "    if report_ready; then",
        "      status done report",
        "      return 0",
        "    fi",
        "    sleep 10",
        "    n=$((n+1))",
        "  done",
        "  status failed report",
        "  echo \"report step did not write RUN_REPORT.md, RUN_REPORT.html, and notebook/report.ipynb\"",
        "  return 1",
        "}",
        "",
    ])


_ATTEMPT_IDENTITY = (
    "task_id",
    "plan_revision",
    "step_id",
    "unit_id",
    "attempt_id",
    "operation_key",
    "status",
)


def inspect_journal_text(text: str | None, *, missing: bool = False) -> dict[str, Any]:
    """Classify a journal. A damaged file is not a successful terminal state."""
    if missing or text is None:
        return {"ok": False, "error": "journal_missing", "terminal": False, "state": "UNKNOWN"}
    raw = str(text)
    if not raw.strip():
        return {"ok": False, "error": "journal_empty", "terminal": False, "state": "UNKNOWN"}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        error = "journal_truncated" if raw.lstrip().startswith("{") else "journal_corrupt"
        return {"ok": False, "error": error, "terminal": False, "state": "UNKNOWN"}
    if not isinstance(body, dict):
        return {"ok": False, "error": "journal_corrupt", "terminal": False, "state": "BLOCKED"}
    if body.get("schema") != JOURNAL_SCHEMA:
        return {
            "ok": False,
            "error": "journal_unsupported",
            "terminal": False,
            "state": "BLOCKED",
            "schema": body.get("schema"),
        }
    if not body.get("task_id") or body.get("plan_revision") in (None, ""):
        return {"ok": False, "error": "journal_identity_incomplete", "terminal": False, "state": "BLOCKED"}
    attempts = body.get("attempts", [])
    if not isinstance(attempts, list):
        return {"ok": False, "error": "journal_corrupt", "terminal": False, "state": "BLOCKED"}
    for row in attempts:
        if not isinstance(row, dict) or row.get("step_id") == "report":
            if not isinstance(row, dict):
                return {"ok": False, "error": "journal_identity_incomplete", "terminal": False, "state": "BLOCKED"}
            continue
        key = str(row.get("operation_key") or "")
        parts = key.split(":")
        shared_unit = len(parts) >= 4 and parts[3] == ""
        missing_field = next(
            (
                field for field in _ATTEMPT_IDENTITY
                if row.get(field) in (None, "") and not (field == "unit_id" and shared_unit)
            ),
            "",
        )
        if missing_field:
            return {
                "ok": False,
                "error": "journal_identity_incomplete",
                "terminal": False,
                "state": "BLOCKED",
                "field": missing_field,
            }
        if str(row.get("task_id")) != str(body.get("task_id")) or str(row.get("plan_revision")) != str(body.get("plan_revision")):
            return {"ok": False, "error": "journal_identity_mismatch", "terminal": False, "state": "BLOCKED"}
        expected = operation_key(
            str(row.get("task_id")),
            row.get("plan_revision"),
            str(row.get("step_id")),
            row.get("unit_id") or None,
        )
        ledger_key = (
            len(parts) >= 4
            and parts[0] == str(row.get("task_id"))
            and parts[1] == str(row.get("plan_revision"))
            and parts[2] == str(row.get("step_id"))
            and parts[3] == str(row.get("unit_id") or "")
        )
        if key != expected and not ledger_key:
            return {"ok": False, "error": "journal_identity_mismatch", "terminal": False, "state": "BLOCKED", "field": "operation_key"}
        if str(row.get("status")) in {"SUCCEEDED", "FAILED"} and not row.get("job_id"):
            return {"ok": False, "error": "journal_identity_incomplete", "terminal": False, "state": "UNKNOWN", "field": "job_id"}
    return {"ok": True, "error": "", "terminal": False, "state": "READ", "journal": body}


def inspect_journal_file(path: str) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        return inspect_journal_text(None, missing=True)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return {"ok": False, "error": "journal_corrupt", "terminal": False, "state": "UNKNOWN"}
    return inspect_journal_text(text)


def save_journal(path: str, body: dict[str, Any]) -> None:
    """Replace the journal only after the temporary file is flushed.

    A crash before ``os.replace`` leaves the previous journal in place.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(body, indent=2, sort_keys=True) + "\n"
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _load(path: str) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _save(path: str, body: dict[str, Any]) -> None:
    save_journal(path, body)


def _output_specs(plan: dict[str, Any], step_id: str) -> list[dict[str, Any]]:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    specs = {str(row.get("artifact_id")): row for row in workflow.get("artifacts") or [] if isinstance(row, dict)}
    step = _steps(workflow).get(step_id) or {}
    return [specs[name] for name in step.get("outputs") or [] if name in specs]


def _contract(plan: dict[str, Any]) -> dict[str, Any]:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if workflow.get("steps") or workflow.get("artifacts"):
        return workflow
    if plan.get("steps") or plan.get("artifacts"):
        return plan
    return workflow


def _same_identity(left: Any, right: Any) -> bool:
    def norm(value: Any) -> str:
        text = "" if value in (None, "") else str(value)
        return "run" if text in {"", "run"} else text

    return norm(left) == norm(right)


def required_output_specs(plan: dict[str, Any], step_id: str) -> list[dict[str, Any]]:
    """Outputs the frozen contract marks as required. Optional outputs are not a completion gate."""
    workflow = _contract(plan)
    specs = {
        str(row.get("artifact_id")): row
        for row in workflow.get("artifacts") or []
        if isinstance(row, dict) and row.get("artifact_id")
    }
    step = _steps(workflow).get(step_id) or {}
    required: list[dict[str, Any]] = []
    for name in step.get("outputs") or []:
        spec = specs.get(str(name))
        if spec is None or spec.get("required") is False:
            continue
        required.append(spec)
    return required


def judge_step_completion(
    plan: dict[str, Any],
    attempt: dict[str, Any],
    execution_status: str,
    output_views: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Separate a finished process from a finished scientific step.

    ``execution_status`` is returned unchanged. A step is scientifically complete
    only when that execution succeeded and every required output is READY.
    """
    execution = str(execution_status or "UNKNOWN")
    if execution not in {"SUCCEEDED", "FAILED", "UNKNOWN", "SKIPPED", "RUNNING", "BLOCKED"}:
        execution = "UNKNOWN"
    body = attempt if isinstance(attempt, dict) else {}
    plan_revision = plan.get("plan_revision")
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if plan_revision in (None, ""):
        plan_revision = workflow.get("plan_revision")
    if plan_revision not in (None, "") and body.get("plan_revision") not in (None, "") and str(plan_revision) != str(body.get("plan_revision")):
        return {
            "execution_status": execution,
            "completion": "BLOCKED",
            "reason": "plan revision does not match the attempt",
            "artifacts": list(output_views or []),
        }
    if execution != "SUCCEEDED":
        return {"execution_status": execution, "completion": execution, "reason": "", "artifacts": list(output_views or [])}
    required = required_output_specs(plan, str(body.get("step_id") or ""))
    if not required:
        return {"execution_status": "SUCCEEDED", "completion": "SUCCEEDED", "reason": "", "artifacts": list(output_views or [])}
    views = {str(row.get("artifact_id")): row for row in output_views or [] if isinstance(row, dict)}
    pending: list[str] = []
    for spec in required:
        artifact_id = str(spec.get("artifact_id") or "")
        view = views.get(artifact_id) or {"artifact_id": artifact_id, "status": "MISSING", "reason": "required output is not registered"}
        state = str(view.get("status") or "MISSING")
        if state == "UNKNOWN":
            return {
                "execution_status": "SUCCEEDED",
                "completion": "UNKNOWN",
                "reason": view.get("reason") or f"{artifact_id} could not be verified",
                "artifact": artifact_id,
                "artifacts": list(views.values()),
            }
        if state != "READY":
            pending.append(artifact_id)
            continue
        for field in ("task_id", "plan_revision", "step_id", "attempt_id", "operation_key"):
            if view.get(field) in (None, "") or body.get(field) in (None, ""):
                continue
            if str(view.get(field)) != str(body.get(field)):
                return {
                    "execution_status": "SUCCEEDED",
                    "completion": "BLOCKED",
                    "reason": f"provenance {field} does not match this attempt",
                    "artifact": artifact_id,
                    "artifacts": list(views.values()),
                }
        if view.get("unit_id") not in (None, "") and not _same_identity(view.get("unit_id"), body.get("unit_id")):
            return {
                "execution_status": "SUCCEEDED",
                "completion": "BLOCKED",
                "reason": "provenance unit_id does not match this attempt",
                "artifact": artifact_id,
                "artifacts": list(views.values()),
            }
    if pending:
        return {
            "execution_status": "SUCCEEDED",
            "completion": "BLOCKED",
            "reason": "required output is not ready: " + ", ".join(pending),
            "artifacts": list(views.values()),
        }
    return {"execution_status": "SUCCEEDED", "completion": "SUCCEEDED", "reason": "", "artifacts": list(views.values())}


def apply_completion(attempt: dict[str, Any], plan: dict[str, Any], execution_status: str, output_views: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Record execution and step completion. A terminal execution status is not replaced."""
    body = dict(attempt or {})
    prior = str(body.get("execution_status") or "")
    execution = prior if prior in {"SUCCEEDED", "FAILED", "SKIPPED"} else str(execution_status or "UNKNOWN")
    judgment = judge_step_completion(plan, body, execution, output_views)
    body["execution_status"] = execution
    if execution == "SUCCEEDED":
        body["completion"] = judgment["completion"]
        body["status"] = judgment["completion"]
        body["completion_reason"] = judgment.get("reason") or ""
    else:
        body["completion"] = execution
        body["status"] = execution
        body["completion_reason"] = judgment.get("reason") or ""
    return body


def register_outputs(plan: dict[str, Any], journal: dict[str, Any], step_id: str, unit_id: str | None, root: Path) -> dict[str, Any]:
    """Validate declared outputs. Exit 0 does not make a missing or invalid file READY."""
    attempt = dict(_latest(journal, step_id, unit_id) or {})
    attempt.setdefault("task_id", journal.get("task_id"))
    attempt.setdefault("plan_revision", journal.get("plan_revision"))
    attempt.setdefault("step_id", step_id)
    attempt.setdefault("unit_id", unit_id or "run")
    paths = plan.get("artifact_paths") if isinstance(plan.get("artifact_paths"), dict) else {}
    views: list[dict[str, Any]] = []
    for spec in required_output_specs(plan, step_id):
        artifact_id = str(spec.get("artifact_id") or "")
        relative = paths.get(artifact_id)
        if not relative:
            views.append({"artifact_id": artifact_id, "status": "MISSING", "reason": f"{artifact_id} has no physical location"})
            continue
        provenance = {
            "task_id": journal.get("task_id"),
            "plan_revision": journal.get("plan_revision"),
            "step_id": step_id,
            "unit_id": unit_id or "run",
            "attempt_id": attempt.get("attempt_id"),
            "operation_key": attempt.get("operation_key"),
            "artifact_id": artifact_id,
            "path": str(root / relative),
        }
        view = verify_artifact(
            spec,
            provenance["path"],
            provenance,
            {
                "task_id": journal.get("task_id"),
                "plan_revision": journal.get("plan_revision"),
                "step_id": spec.get("producer") or step_id,
                "unit_id": unit_id or "run",
                "attempt_id": attempt.get("attempt_id"),
                "operation_key": attempt.get("operation_key"),
            },
        )
        view.update(provenance)
        journal.setdefault("artifacts", []).append(view)
        views.append(view)
    judgment = judge_step_completion(plan, attempt, "SUCCEEDED", views)
    return {
        "status": judgment["completion"],
        "execution_status": "SUCCEEDED",
        "completion": judgment["completion"],
        "reason": judgment.get("reason") or "",
    }


def _setup_progress_done(plan: dict[str, Any], journal_path: str) -> bool:
    """Setup already finished on this work directory. The progress job starts after that."""
    if not journal_path:
        return False
    root = Path(journal_path).resolve().parent.parent
    task_id = str(plan.get("task_id") or "")
    candidates = [
        root / "_setup" / "tasks" / task_id / "setup_progress.json" if task_id else None,
        root / "_setup" / "setup_progress.json",
        Path(journal_path).resolve().parent / "setup_progress.json",
    ]
    finished = {"done", "skipped"}
    for path in candidates:
        if path is None or not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        if str(doc.get("status") or "").lower() == "done":
            return True
        rows = [row for row in (doc.get("steps") or []) if isinstance(row, dict) and row.get("tool")]
        if rows and all(str(row.get("status") or "").lower() in finished for row in rows):
            return True
    return False


def retry_failed_step(plan: dict[str, Any], journal: dict[str, Any], step_id: str, unit_id: str | None, reason: str = "") -> dict[str, Any]:
    """Open one new attempt after a failed step. The failed attempt stays in the journal."""
    classified = classify_contract(plan)
    if classified["mode"] != "frozen":
        return {"ok": False, "error": classified.get("reason") or "workflow contract is not executable"}
    steps = _steps(classified["workflow"])
    step = steps.get(step_id) or {}
    if not step.get("retry_allowed", True):
        return {"ok": False, "error": "retry is not allowed for this step"}
    unit = unit_id or "run"
    latest = _latest(journal, step_id, unit)
    if not latest or str(latest.get("status") or "") != "FAILED":
        return {"ok": False, "error": "only a failed step can be retried"}
    key = operation_key(str(plan.get("task_id") or journal.get("task_id") or ""), journal.get("plan_revision") or plan.get("plan_revision"), step_id, unit)
    journal.setdefault("attempts", []).append({
        "attempt_id": "attempt-" + key + "-retry-" + str(len(journal.get("attempts") or [])),
        "operation_key": key,
        "task_id": plan.get("task_id") or journal.get("task_id"),
        "plan_revision": journal.get("plan_revision") or plan.get("plan_revision"),
        "step_id": step_id,
        "unit_id": unit,
        "status": "RETRY",
        "job_id": None,
        "side_effect": False,
        "reason": reason or "retry requested",
    })
    return {"ok": True, "journal": journal, "attempt": journal["attempts"][-1]}


def seed_finished_setup(plan: dict[str, Any], journal: dict[str, Any], journal_path: str) -> dict[str, Any]:
    """Record setup as skipped when it already finished and the journal has no setup row.

    The progress job does not rerun setup. Caller still depends on that step.
    """
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else plan
    known = {
        str(step.get("step_id"))
        for step in (workflow.get("steps") or [])
        if isinstance(step, dict) and step.get("step_id")
    }
    if "setup" not in known:
        return journal
    if _latest(journal, "setup", "run") is not None:
        return journal
    if not _setup_progress_done(plan, journal_path):
        return journal
    task_id = str(plan.get("task_id") or journal.get("task_id") or "")
    revision = journal.get("plan_revision") or plan.get("plan_revision") or (workflow.get("plan_revision") if isinstance(workflow, dict) else 1)
    key = operation_key(task_id, revision, "setup", "run")
    journal.setdefault("attempts", []).append({
        "attempt_id": "attempt-" + key,
        "operation_key": key,
        "task_id": task_id,
        "plan_revision": revision,
        "step_id": "setup",
        "unit_id": "run",
        "status": "SKIPPED",
        "job_id": None,
        "side_effect": False,
        "reason": "setup finished before this progress job",
    })
    return journal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="workflow_gate")
    parser.add_argument("command")
    parser.add_argument("--plan", default="")
    parser.add_argument("--journal", default="")
    parser.add_argument("--step", default="")
    parser.add_argument("--unit", default="run")
    parser.add_argument("--status", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--job-id", default="")
    args = parser.parse_args(argv)
    plan = _load(args.plan)
    if args.journal and os.path.isfile(args.journal):
        inspected = inspect_journal_file(args.journal)
        if not inspected.get("ok"):
            print(inspected.get("state") or "UNKNOWN")
            return 3
        journal = inspected["journal"]
    else:
        journal = _blank_journal(plan)
    if args.command == "gate":
        journal = seed_finished_setup(plan, journal, args.journal)
        decision = gate_journal(plan, journal, args.step, args.unit)
        if args.journal:
            _save(args.journal, decision.get("journal") or journal)
        print(decision.get("action") or "BLOCKED")
        return 0
    if args.command == "note-job":
        result = note_job(journal, args.step, args.unit, args.job_id)
        if args.journal:
            _save(args.journal, journal)
        print("UNKNOWN" if not result.get("ok") else "NOTED")
        return 0
    if args.command == "complete":
        status = args.status or "UNKNOWN"
        reason = args.reason
        execution = status
        if status == "SUCCEEDED" and args.plan:
            checked = register_outputs(plan, journal, args.step, args.unit, Path(args.journal).resolve().parent.parent)
            status = checked["status"]
            reason = checked.get("reason") or reason
        result = complete_attempt(journal, args.step, args.unit, status, reason, execution_status=execution)
        if args.journal:
            _save(args.journal, result.get("journal") or journal)
        print(result.get("attempt", {}).get("status") or "UNKNOWN")
        return 0
    if args.command == "defer-report":
        result = defer_report(journal, args.status or "DEFERRED", args.reason)
        if args.journal:
            _save(args.journal, journal)
        print(result["report"]["status"])
        return 0
    if args.command == "retry":
        result = retry_failed_step(plan, journal, args.step, args.unit, args.reason)
        if result.get("ok") and args.journal:
            _save(args.journal, result.get("journal") or journal)
        print("RETRY" if result.get("ok") else (result.get("error") or "BLOCKED"))
        return 0 if result.get("ok") else 2
    print("BLOCKED")
    return 2


if __name__ == "__main__":
    sys.exit(main())
