"""Execution record for one autopilot run, and the only run-report publisher.

``autopilot_state.json`` is the only persisted workflow file. The record lives
under its ``execution_record`` key.

Schema 2 stores each unit's phases, clocks, and delivery on ``units``.
Schema 1 records remain readable through ``upgrade_schema1_record``; that copy
does not edit the stored object. A fresh run does not read the previous state.
``resume: true`` loads this record and keeps completed units.

Authority:
- Phase status and phase ``elapsed_s`` live on the unit that ran the phase.
- Unit ``elapsed_s`` is that unit's own boundary. The parent ``elapsed_s`` is
  the whole autopilot boundary. Unit values are not added together.
- ``phase_results`` keeps one unit's raw returns. Several units use
  ``unit_results`` so a later unit cannot replace an earlier payload.
- One unit's ``figure_delivery`` is the existing settle object. Several units
  keep separate objects; the parent index points at them and does not merge
  categories.
- ``started_at`` and ``finished_at`` on the state are the same strings as the
  record. ``elapsed_s`` is not copied onto the state and is not taken from a
  tool trace.
- Estimated resources come from a recorded recommendation or a unit
  ``resource_estimate``. Measured resources are copied only from scheduler
  fields already present on a phase return.
- ``presentation`` stays beside ``frozen_config`` and is not merged into it.
"""

from __future__ import annotations

import copy
import html
import json
import os
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 2
_CURRENT_RUN_ID: ContextVar[str | None] = ContextVar("yeti_current_run_id", default=None)
_CURRENT_EXECUTION_ID: ContextVar[str | None] = ContextVar("yeti_current_execution_id", default=None)
_CURRENT_TASK_ID: ContextVar[str | None] = ContextVar("yeti_current_task_id", default=None)


def current_run_id() -> str | None:
    return _CURRENT_RUN_ID.get()


def current_execution_id() -> str | None:
    return _CURRENT_EXECUTION_ID.get()


def bind_current_execution(record: dict[str, Any]) -> None:
    """Remember this call's run. Another call's context keeps its own value."""
    run_id = record.get("run_id")
    execution_id = record.get("execution_id")
    task_id = record.get("task_id")
    _CURRENT_RUN_ID.set(str(run_id) if run_id else None)
    _CURRENT_EXECUTION_ID.set(str(execution_id) if execution_id else None)
    _CURRENT_TASK_ID.set(str(task_id) if task_id else None)


def clear_current_execution_for_tests() -> None:
    """Drop ids left in this interpreter by an earlier test.

    A running server keeps the ids for the call that bound them. Tests share
    one process, so the next test must not inherit a run it did not start.
    """
    _CURRENT_RUN_ID.set(None)
    _CURRENT_EXECUTION_ID.set(None)
    _CURRENT_TASK_ID.set(None)


def provenance_attempt_ids() -> tuple[str | None, str | None]:
    """Run and execution ids that belong with the active task.

    A call without a context-bound task does not keep a previous attempt.
    """
    try:
        from .context_manager import bound_resolution, bound_task_id
    except Exception:
        return None, None
    found = bound_resolution() or {}
    active = bound_task_id()
    if not str(found.get("context_handle") or "").strip() or not active:
        return None, None
    if _CURRENT_TASK_ID.get() != active:
        return None, None
    return current_run_id(), current_execution_id()


_TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"
NOT_RECORDED = "not recorded"
_SUMMARY_PARTS = ("results_summary", "SUMMARY.md")
_INPUT_KEYS = (
    "assay",
    "genome",
    "caller",
    "cell_line",
    "chroms",
    "peaks_source",
    "scope_mode",
    "input_kind",
    "paths",
)
_RECOMMENDATION_KEYS = (
    "suggested_caller",
    "caller",
    "objective",
    "preference",
    "explanation",
    "resource_basis",
)


def utc_now() -> str:
    """UTC timestamp. Every stored clock field uses this format."""
    return datetime.now(timezone.utc).strftime(_TIME_FMT)


def parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.strptime(value.strip(), _TIME_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def not_recorded_measured() -> dict[str, Any]:
    return {"status": "not_recorded", "wall_hours": None, "peak_mem_gb": None, "source": None}


def not_recorded_estimated() -> dict[str, Any]:
    return {"status": "not_recorded", "wall": None, "memory": None, "source": None}


def blank_phase(name: str) -> dict[str, Any]:
    return {
        "phase": name,
        "status": "not_recorded",
        "started_at": None,
        "finished_at": None,
        "elapsed_s": None,
        "elapsed_source": None,
        "run_dir": None,
        "job_id": None,
        "error": None,
        "measured_resources": not_recorded_measured(),
    }


def _elapsed_since(started_mono: float | None) -> tuple[float | None, str | None]:
    if started_mono is None:
        return None, None
    delta = time.monotonic() - float(started_mono)
    if delta < 0:
        return None, None
    return round(delta, 3), "monotonic"


def _elapsed_between(started_at: Any, finished_at: Any) -> float | None:
    start = parse_utc(started_at)
    end = parse_utc(finished_at)
    if start is None or end is None:
        return None
    delta = (end - start).total_seconds()
    if delta < 0:
        return None
    return round(delta, 3)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _execution_id(manifest: dict[str, Any], started_at: str | None) -> str | None:
    session = str(manifest.get("session_dir") or "").rstrip("/").split("/")[-1]
    if session and started_at:
        return f"{session}:{started_at}"
    return session or None


def _recommendation(manifest: dict[str, Any]) -> dict[str, Any] | None:
    found = manifest.get("recommendation")
    if isinstance(found, dict):
        return copy.deepcopy(found)
    plan = manifest.get("request_plan")
    if isinstance(plan, dict) and isinstance(plan.get("recommendation"), dict):
        return copy.deepcopy(plan["recommendation"])
    return None


def estimated_from_recommendation(recommendation: dict[str, Any] | None) -> dict[str, Any]:
    """Copy an explicit resource estimate. Do not read other recommendation text."""
    if not isinstance(recommendation, dict):
        return not_recorded_estimated()
    estimate = recommendation.get("resource_estimate")
    if not isinstance(estimate, dict):
        return not_recorded_estimated()
    wall = estimate.get("wall")
    memory = estimate.get("memory")
    if wall is None and memory is None:
        return not_recorded_estimated()
    copied = {
        "status": "recorded",
        "wall": copy.deepcopy(wall),
        "memory": copy.deepcopy(memory),
        "source": "recommendation.resource_estimate",
    }
    decision = estimate.get("resource_decision")
    if isinstance(decision, dict):
        copied["resource_decision"] = copy.deepcopy(decision)
    return copied


def _remember_purpose(record: dict[str, Any], delivery: Any, manifest: dict[str, Any] | None) -> None:
    purpose = None
    if isinstance(delivery, dict):
        raw = delivery.get("purpose")
        if isinstance(raw, str) and raw.strip():
            purpose = raw.strip()
    if purpose is None and isinstance(manifest, dict):
        plan = manifest.get("request_plan")
        if isinstance(plan, dict):
            goal = plan.get("goal")
            if isinstance(goal, str) and goal.strip():
                purpose = goal.strip()
    if purpose is not None:
        record["purpose"] = purpose
    else:
        record.setdefault("purpose", None)


def _sync_units(record: dict[str, Any]) -> None:
    """Schema 2 keeps phases on each unit. Nothing is rebuilt from a parent list."""
    return


def _add_result_path(
    record: dict[str, Any],
    kind: str,
    path: str | None,
    unit_id: str | None = None,
) -> None:
    text = _text(path)
    if not text:
        return
    rows = record.setdefault("result_paths", [])
    for row in rows:
        if (
            isinstance(row, dict)
            and row.get("kind") == kind
            and row.get("path") == text
            and row.get("unit_id") == unit_id
        ):
            return
    item: dict[str, Any] = {"kind": kind, "path": text}
    if unit_id:
        item["unit_id"] = unit_id
    rows.append(item)


def _explicit_run_dirs(result: dict[str, Any]) -> list[str]:
    found: list[str] = []
    top = _text(result.get("run_dir"))
    if top:
        found.append(top)
    for job in result.get("jobs") or []:
        if isinstance(job, dict):
            path = _text(job.get("run_dir"))
            if path and path not in found:
                found.append(path)
    return found


def _phase_run_dir(result: dict[str, Any]) -> str | None:
    top = _text(result.get("run_dir"))
    if top:
        return top
    found = _explicit_run_dirs(result)
    if len(found) == 1:
        return found[0]
    return None


def _phase_job_id(result: dict[str, Any]) -> str | None:
    top = _text(result.get("job_id"))
    if top:
        return top
    wait = result.get("wait") if isinstance(result.get("wait"), dict) else {}
    waited = _text(wait.get("job_id"))
    if waited:
        return waited
    jobs = [
        _text(job.get("job_id"))
        for job in (result.get("jobs") or [])
        if isinstance(job, dict) and _text(job.get("job_id"))
    ]
    if len(jobs) == 1:
        return jobs[0]
    return None


def _phase_error(result: dict[str, Any]) -> str | None:
    wait = result.get("wait") if isinstance(result.get("wait"), dict) else {}
    for source in (result, wait):
        error = source.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return None


def measured_from_result(result: dict[str, Any] | None) -> dict[str, Any]:
    """Copy scheduler metrics already on the phase return. Ignore traces."""
    if not isinstance(result, dict):
        return not_recorded_measured()
    sources: list[dict[str, Any]] = []
    block = result.get("measured_resources")
    if isinstance(block, dict):
        sources.append(block)
    wait = result.get("wait") if isinstance(result.get("wait"), dict) else None
    if wait is not None:
        sources.append(wait)
    sources.append(result)
    wall = None
    memory = None
    source = None
    for item in sources:
        if wall is None and item.get("wall_hours") is not None:
            wall = item.get("wall_hours")
        if memory is None and item.get("peak_mem_gb") is not None:
            memory = item.get("peak_mem_gb")
        if source is None:
            raw = item.get("source") or item.get("wall_source") or item.get("memory_source")
            if isinstance(raw, str) and raw.strip():
                source = raw.strip()
    if wall is None and memory is None:
        return not_recorded_measured()
    return {"status": "recorded", "wall_hours": wall, "peak_mem_gb": memory, "source": source}


def status_from_result(result: dict[str, Any] | None, *, forced: str | None = None) -> str:
    if forced:
        return forced
    if not isinstance(result, dict):
        return "not_recorded"
    if result.get("dry_run"):
        return "dry_run"
    if result.get("timeout") or result.get("timed_out"):
        return "timeout"
    if result.get("cancelled") or result.get("canceled"):
        return "cancelled"
    if result.get("skipped") and result.get("ok") is not False:
        return "skipped"
    if result.get("ok") is True:
        return "complete"
    if result.get("ok") is False:
        return "failed"
    return "not_recorded"


def _execution_units(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        unit for unit in (record.get("units") or [])
        if isinstance(unit, dict) and isinstance(unit.get("phases"), list)
    ]


def _unit_for(record: dict[str, Any], unit_id: str | None) -> dict[str, Any] | None:
    units = _execution_units(record)
    if unit_id is None:
        return units[0] if len(units) == 1 else None
    for unit in units:
        if unit.get("unit_id") == unit_id:
            return unit
    return None


def _phase_rows(record: dict[str, Any], unit_id: str | None) -> list[dict[str, Any]]:
    units = _execution_units(record)
    if unit_id is None and len(units) == 1:
        return units[0].setdefault("phases", [])
    if unit_id is not None:
        unit = _unit_for(record, unit_id)
        if unit is None:
            return []
        return unit.setdefault("phases", [])
    if units:
        return []
    return record.setdefault("phases", [])


def _row_for(phases: list[dict[str, Any]], phase: str, status: str) -> dict[str, Any] | None:
    for row in phases:
        if isinstance(row, dict) and row.get("phase") == phase and row.get("status") == status:
            return row
    return None


def _blank_execution_unit(spec: dict[str, Any], phase_names: list[str]) -> dict[str, Any]:
    estimate = spec.get("resource_estimate") if isinstance(spec.get("resource_estimate"), dict) else None
    presentation = spec.get("presentation") if isinstance(spec.get("presentation"), dict) else None
    return {
        "unit_id": spec.get("unit_id"),
        "status": "not_recorded",
        "started_at": None,
        "finished_at": None,
        "elapsed_s": None,
        "elapsed_source": None,
        "phases": [blank_phase(name) for name in phase_names],
        "run_dir": None,
        "job_id": None,
        "result_paths": [],
        "estimated_resources": (
            estimated_from_recommendation({"resource_estimate": estimate})
            if estimate is not None
            else not_recorded_estimated()
        ),
        "measured_resources": not_recorded_measured(),
        "errors": [],
        "figure_delivery": None,
        "presentation": copy.deepcopy(presentation) if presentation is not None else None,
        "out_name": spec.get("out_name"),
        "inputs": copy.deepcopy(spec.get("inputs")) if isinstance(spec.get("inputs"), dict) else {},
        "config": {
            key: copy.deepcopy(spec.get(key))
            for key in ("caller", "assay", "genome", "dataset", "out_name", "cell_types")
            if spec.get(key) is not None
        },
    }


def remember_executor(record: dict[str, Any], executor: Any) -> None:
    """Store the executor selected for this run. The value is not inferred later.

    An ``executor_id`` already recorded on the execution result is kept when the
    live config omits it. Mode stays empty when it was never confirmed.
    """
    cfg = getattr(executor, "cfg", None)
    mode = str(getattr(cfg, "mode", "") or "").strip()
    scheduler = str(getattr(cfg, "scheduler", "") or "").strip()
    from .executor import remote_executor_id

    previous = record.get("execution") if isinstance(record.get("execution"), dict) else {}
    if mode == "ssh":
        eid = str(remote_executor_id(cfg) or getattr(cfg, "executor_id", "") or "").strip()
    elif mode == "local":
        eid = str(getattr(cfg, "executor_id", "") or "").strip() or "local"
    else:
        eid = str(getattr(cfg, "executor_id", "") or remote_executor_id(cfg) or "").strip()
    if not eid:
        eid = str(previous.get("executor_id") or "").strip()
    record["execution"] = {
        "mode": mode or previous.get("mode") or None,
        "executor_id": eid,
        "scheduler": scheduler or previous.get("scheduler") or None,
    }


def _identity_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def apply_execution_identity(
    record: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    task_id: str | None = None,
    run_id: str | None = None,
    context_id: str | None = None,
) -> None:
    """Attach attempt identity. ``execution_id`` stays the autopilot id.

    ``task_id`` is the scientific task. ``run_id`` is this attempt.
    ``execution_id`` is the existing autopilot identity. A scheduler
    ``job_id`` is not assigned here. Missing task identity stays absent.
    """
    source = manifest if isinstance(manifest, dict) else {}
    task = _identity_text(task_id if task_id is not None else source.get("task_id"))
    context = _identity_text(context_id if context_id is not None else source.get("context_id"))
    if task is None or context is None:
        try:
            from .context_manager import bound_resolution, bound_task_id

            if task is None:
                task = _identity_text(bound_task_id())
            resolved = bound_resolution() or {}
            if context is None:
                context = _identity_text(resolved.get("context_handle"))
        except Exception:
            pass
    run = _identity_text(run_id if run_id is not None else source.get("run_id"))
    if run is None:
        run = "run-" + uuid.uuid4().hex
    record["run_id"] = run
    if task:
        record["task_id"] = task
    if context:
        record["context_id"] = context
    revision = source.get("frozen_plan_revision")
    if revision not in (None, ""):
        record["plan_revision"] = revision
    runtime = source.get("runtime_identity")
    if isinstance(runtime, dict):
        record["runtime_identity"] = copy.deepcopy(runtime)
    bind_current_execution(record)
    _persist_run_once(record)


def _persist_run_once(record: dict[str, Any]) -> None:
    """Write one run file. An existing file is not replaced."""
    task_id = _identity_text(record.get("task_id"))
    run_id = _identity_text(record.get("run_id"))
    if not task_id or not run_id:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("YETI_CONTEXT_RECORDS_ROOT"):
        return
    try:
        from .context_manager import default_manager, require_task_id
        from .context_store import SCHEMA_VERSION

        manager = default_manager()
        safe_task = require_task_id(task_id)
        if not (manager.store.directory / "tasks" / safe_task / "task.json").is_file():
            return
        path = manager.store.directory / "tasks" / safe_task / "runs" / run_id / "run.json"
        if path.is_file():
            return
        manager.store.ensure()
        body = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "task_id": safe_task,
            "context_id": record.get("context_id"),
            "execution_id": record.get("execution_id"),
            "execution_status": record.get("status") or "running",
            "started_at": record.get("started_at"),
            "completed_at": None,
            "configuration_snapshot": copy.deepcopy(record.get("frozen_config")),
            "report_reference": None,
        }
        manager.store.write_json(path, body)
        from .task_archive import snapshot_run_parameters

        snapshot_run_parameters(
            safe_task,
            run_id,
            configuration=record.get("frozen_config") if isinstance(record.get("frozen_config"), dict) else None,
        )
    except Exception:
        return


def _sync_persisted_run_status(record: dict[str, Any]) -> None:
    """Write the terminal attempt status onto the existing run file.

    The first write stays ``running``. A later finish updates that status and
    ``completed_at``. It does not replace the configuration snapshot, and it
    does not change the task's own status.
    """
    task_id = _identity_text(record.get("task_id"))
    run_id = _identity_text(record.get("run_id"))
    if not task_id or not run_id:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("YETI_CONTEXT_RECORDS_ROOT"):
        return
    try:
        from .context_manager import default_manager, require_task_id

        manager = default_manager()
        safe_task = require_task_id(task_id)
        path = manager.store.directory / "tasks" / safe_task / "runs" / run_id / "run.json"
        if not path.is_file():
            return
        body = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(body, dict):
            return
        body["execution_status"] = record.get("status") or body.get("execution_status")
        body["completed_at"] = record.get("finished_at")
        manager.store.write_json(path, body)
    except Exception:
        return


def begin_execution(
    manifest: dict[str, Any],
    *,
    state_path: str | None = None,
    log_path: str | None = None,
    units: list[dict[str, Any]] | None = None,
    phases: list[str] | None = None,
    task_id: str | None = None,
    run_id: str | None = None,
    context_id: str | None = None,
) -> tuple[dict[str, Any], float]:
    """Open an autopilot record. The returned float is the whole-run clock."""
    from .execution_units import resolve_execution_units

    manifest = manifest or {}
    started = utc_now()
    run_mono = time.monotonic()
    if units is None:
        units, _error = resolve_execution_units(manifest)
    if phases is None:
        names = [str(item) for item in (manifest.get("phases") or []) if str(item).strip()]
    else:
        names = [str(item) for item in phases if str(item).strip()]
    frozen = manifest.get("frozen_config")
    recommendation = _recommendation(manifest)
    presentation = manifest.get("presentation")
    delivery = manifest.get("figure_delivery")
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_id": _execution_id(manifest, started),
        "mode": "autopilot",
        "status": "running",
        "started_at": started,
        "finished_at": None,
        "elapsed_s": None,
        "elapsed_source": None,
        "unit_failure_policy": "skip_remaining",
        "frozen_config": copy.deepcopy(frozen) if isinstance(frozen, dict) else None,
        "recommendation": recommendation,
        "units": [_blank_execution_unit(spec, names) for spec in units],
        "figure_plan": manifest.get("figure_plan") if isinstance(manifest.get("figure_plan"), dict) else None,
        "figure_delivery": delivery if isinstance(delivery, dict) else None,
        "result_paths": [],
        "estimated_resources": estimated_from_recommendation(recommendation),
        "measured_resources": not_recorded_measured(),
        "presentation": copy.deepcopy(presentation) if isinstance(presentation, dict) else None,
        "report_paths": None,
        "errors": [],
        "purpose": None,
    }
    _remember_purpose(record, record.get("figure_delivery"), manifest)
    _add_result_path(record, "autopilot_state", state_path)
    _add_result_path(record, "autopilot_log", log_path)
    apply_execution_identity(
        record, manifest, task_id=task_id, run_id=run_id, context_id=context_id,
    )
    return record, run_mono


def open_phase(record: dict[str, Any], phase: str, unit_id: str | None = None) -> float:
    """Mark one planned phase running and return its monotonic start."""
    phases = _phase_rows(record, unit_id)
    row = _row_for(phases, phase, "not_recorded")
    if row is None:
        row = blank_phase(phase)
        phases.append(row)
    row["status"] = "running"
    row["started_at"] = utc_now()
    row["finished_at"] = None
    row["elapsed_s"] = None
    row["elapsed_source"] = None
    return time.monotonic()


def _close_clock(row: dict[str, Any], started_mono: float | None) -> None:
    row["finished_at"] = utc_now()
    elapsed, source = _elapsed_since(started_mono)
    row["elapsed_s"] = elapsed
    row["elapsed_source"] = source


def _remember_unit_outputs(
    record: dict[str, Any],
    unit: dict[str, Any],
    payload: dict[str, Any],
    phase: str,
) -> None:
    unit_id = _text(unit.get("unit_id"))
    for path in _explicit_run_dirs(payload):
        _add_result_path(unit, "run_dir", path, unit_id)
        summary = str(Path(path) / "results_summary" / "SUMMARY.md")
        _add_result_path(unit, "summary", summary, unit_id)
        _add_result_path(record, "run_dir", path, unit_id)
        _add_result_path(record, "summary", summary, unit_id)
    primary_phase = phase in {"caller", "benchmark", "external_evaluate", "preprocess"}
    primary = _phase_run_dir(payload)
    if primary and (not unit.get("run_dir") or primary_phase):
        unit["run_dir"] = primary
    job_id = _phase_job_id(payload)
    if job_id and (not unit.get("job_id") or primary_phase):
        unit["job_id"] = job_id


def commit_phase(
    state: dict[str, Any],
    phase: str,
    result: dict[str, Any],
    started_mono: float | None,
    *,
    status: str | None = None,
    unit_id: str | None = None,
) -> None:
    """Store the raw return and the boundary timing from the same completion."""
    record = state["execution_record"]
    unit = _unit_for(record, unit_id)
    phases = _phase_rows(record, unit_id if unit is not None else None)
    row = _row_for(phases, phase, "running") or _row_for(phases, phase, "not_recorded")
    if row is None:
        row = blank_phase(phase)
        phases.append(row)
    payload = result if isinstance(result, dict) else {}
    row["status"] = status_from_result(payload, forced=status)
    _close_clock(row, started_mono)
    row["run_dir"] = _phase_run_dir(payload)
    row["job_id"] = _phase_job_id(payload)
    row["error"] = _phase_error(payload)
    row["measured_resources"] = measured_from_result(payload)
    prepared = payload.get("dataset_preparation")
    if isinstance(prepared, dict):
        row["dataset_preparation"] = {
            "bam": prepared.get("bam") or "",
            "peaks": prepared.get("peaks") or "",
            "fetched": [str(item) for item in prepared.get("fetched") or []],
            "notes": [str(item) for item in prepared.get("notes") or []],
            "executor_id": str(prepared.get("executor_id") or ""),
        }
    if isinstance(result, dict):
        units = _execution_units(record)
        if len(units) <= 1:
            state.setdefault("phase_results", {})[phase] = result
        else:
            key = str((unit or {}).get("unit_id") or unit_id or "")
            state.setdefault("unit_results", {}).setdefault(key, {})[phase] = result
        if unit is not None:
            _remember_unit_outputs(record, unit, result, phase)
        else:
            for path in _explicit_run_dirs(result):
                _add_result_path(record, "run_dir", path)


def fail_open_phase(
    record: dict[str, Any],
    phase: str | None,
    message: str,
    started_mono: float | None,
    unit_id: str | None = None,
) -> None:
    """Close a phase that raised. A phase that already finished is left as it was."""
    if not phase:
        return
    phases = _phase_rows(record, unit_id)
    row = _row_for(phases, phase, "running")
    if row is None:
        return
    row["status"] = "error"
    row["error"] = message
    _close_clock(row, started_mono)


def open_unit(record: dict[str, Any], unit_id: str) -> float | None:
    """Start one unit clock. A unit that already started keeps its original timestamp."""
    unit = _unit_for(record, unit_id)
    if unit is None or unit.get("status") == "complete":
        return None
    continuing = bool(unit.get("started_at")) and unit.get("status") in {
        "running", "failed", "error", "interrupted",
    }
    unit["status"] = "running"
    unit["finished_at"] = None
    unit["elapsed_s"] = None
    unit["elapsed_source"] = None
    if continuing:
        return None
    unit["started_at"] = utc_now()
    return time.monotonic()


def close_unit(
    record: dict[str, Any],
    unit_id: str,
    started_mono: float | None,
    *,
    status: str,
    error: str | None = None,
) -> None:
    """Close one unit from its own boundary. Completed units are left unchanged."""
    unit = _unit_for(record, unit_id)
    if unit is None or unit.get("status") == "complete":
        return
    if status == "skipped":
        return
    unit["status"] = status
    if error:
        message = error.strip()
        if message:
            unit.setdefault("errors", []).append({"kind": "unit", "message": message})
    if started_mono is None and parse_utc(unit.get("started_at")):
        unit["finished_at"] = utc_now()
        elapsed = _elapsed_between(unit.get("started_at"), unit["finished_at"])
        unit["elapsed_s"] = elapsed
        unit["elapsed_source"] = "timestamps" if elapsed is not None else None
        return
    _close_clock(unit, started_mono)


def skip_unit(record: dict[str, Any], unit_id: str, reason: str) -> None:
    """Mark a unit skipped. No clock is started and no elapsed value is stored."""
    unit = _unit_for(record, unit_id)
    if unit is None or unit.get("status") == "complete":
        return
    unit["status"] = "skipped"
    unit["started_at"] = None
    unit["finished_at"] = None
    unit["elapsed_s"] = None
    unit["elapsed_source"] = None
    message = reason.strip()
    if not message:
        return
    errors = unit.setdefault("errors", [])
    if not any(isinstance(item, dict) and item.get("message") == message for item in errors):
        errors.append({"kind": "unit", "message": message})


def skip_following_units(record: dict[str, Any], unit_id: str, reason: str) -> None:
    """Skip units after ``unit_id``. Independent BMMC units do not use this for a local phase."""
    seen = False
    for unit in _execution_units(record):
        if unit.get("unit_id") == unit_id:
            seen = True
            continue
        if seen:
            skip_unit(record, str(unit.get("unit_id") or ""), reason)


def finish_execution(
    state: dict[str, Any],
    *,
    ok: bool,
    run_mono: float | None,
    failed_phase: str | None = None,
    error: str | None = None,
    workflow_error: bool = False,
    resumed: bool = False,
) -> None:
    """Close the run clock. Phase rows and unit elapsed values are not rewritten."""
    record = state["execution_record"]
    record["status"] = "complete" if ok else "failed"
    if resumed:
        record["finished_at"] = utc_now()
        elapsed = _elapsed_between(record.get("started_at"), record["finished_at"])
        record["elapsed_s"] = elapsed
        record["elapsed_source"] = "timestamps" if elapsed is not None else None
    else:
        elapsed, source = _elapsed_since(run_mono)
        record["finished_at"] = utc_now()
        record["elapsed_s"] = elapsed
        record["elapsed_source"] = source
    state["ok"] = ok
    state["started_at"] = record["started_at"]
    state["finished_at"] = record["finished_at"]
    if failed_phase:
        state["failed_phase"] = failed_phase
    if workflow_error and error:
        state["error"] = error
        errors = record.setdefault("errors", [])
        errors.append({"kind": "workflow", "message": error})
    _sync_persisted_run_status(record)


def attach_delivery(state: dict[str, Any], manifest: dict[str, Any], delivery: dict[str, Any]) -> None:
    """Point every holder at the delivery settle just returned."""
    if not isinstance(delivery, dict):
        return
    state["figure_delivery"] = delivery
    if isinstance(manifest, dict):
        manifest["figure_delivery"] = delivery
    record = state.get("execution_record")
    if isinstance(record, dict):
        record["figure_delivery"] = delivery
        if isinstance(manifest, dict) and isinstance(manifest.get("figure_plan"), dict):
            record["figure_plan"] = manifest["figure_plan"]
        _remember_purpose(record, delivery, manifest if isinstance(manifest, dict) else None)


def _unit_delivery_index(record: dict[str, Any]) -> dict[str, Any]:
    """Point at each unit delivery. Categories are not merged across units."""
    rows = []
    analysis_ok = True
    seen = False
    for unit in _execution_units(record):
        delivery = unit.get("figure_delivery")
        if not isinstance(delivery, dict):
            continue
        seen = True
        if delivery.get("analysis_ok", True) is False:
            analysis_ok = False
        rows.append({"unit_id": unit.get("unit_id"), "figure_delivery": delivery})
    return {
        "unit_scoped": True,
        "analysis_ok": analysis_ok if seen else True,
        "figures": [],
        "calls": [],
        "units": rows,
    }


def assign_unit_delivery(
    state: dict[str, Any],
    manifest: dict[str, Any],
    unit_id: str,
    delivery: dict[str, Any],
) -> None:
    """Store one unit's settled delivery without replacing another unit's figures."""
    if not isinstance(delivery, dict):
        return
    delivery["unit_id"] = unit_id
    for row in delivery.get("figures") or []:
        if isinstance(row, dict):
            row["unit_id"] = unit_id
    if isinstance(manifest, dict):
        manifest["figure_delivery"] = delivery
    record = state.get("execution_record")
    if not isinstance(record, dict):
        return
    unit = _unit_for(record, unit_id)
    if unit is not None:
        unit["figure_delivery"] = delivery
    units = _execution_units(record)
    if len(units) <= 1:
        attach_delivery(state, manifest, delivery)
        return
    record["figure_delivery"] = _unit_delivery_index(record)
    state["figure_delivery"] = record["figure_delivery"]
    _remember_purpose(record, delivery, manifest if isinstance(manifest, dict) else None)


def upgrade_schema1_record(record: dict[str, Any]) -> dict[str, Any]:
    """Copy a schema 1 record into schema 2. The input object is not edited."""
    cloned = copy.deepcopy(record)
    if isinstance(record.get("figure_delivery"), dict):
        cloned["figure_delivery"] = record["figure_delivery"]
    phases = cloned.pop("phases", []) or []
    old_units = record.get("units") if isinstance(record.get("units"), list) else []
    old = old_units[0] if old_units and isinstance(old_units[0], dict) else {}
    unit_id = old.get("unit_id")
    parent_status = cloned.get("status") if cloned.get("status") in {
        "running", "complete", "failed", "interrupted", "not_recorded", "error",
    } else "not_recorded"
    run_dirs = [
        row.get("path") for row in (cloned.get("result_paths") or [])
        if isinstance(row, dict) and row.get("kind") == "run_dir" and row.get("path")
    ]
    cloned["schema_version"] = SCHEMA_VERSION
    cloned["unit_failure_policy"] = "skip_remaining"
    cloned["units"] = [{
        "unit_id": unit_id,
        "status": parent_status,
        "started_at": None,
        "finished_at": None,
        "elapsed_s": None,
        "elapsed_source": None,
        "phases": phases,
        "run_dir": run_dirs[0] if len(run_dirs) == 1 else None,
        "job_id": None,
        "result_paths": [
            {"kind": "run_dir", "path": path, "unit_id": unit_id} for path in run_dirs
        ],
        "estimated_resources": not_recorded_estimated(),
        "measured_resources": not_recorded_measured(),
        "errors": [],
        "figure_delivery": cloned.get("figure_delivery"),
        "presentation": copy.deepcopy(cloned.get("presentation")) if isinstance(cloned.get("presentation"), dict) else None,
        "out_name": unit_id,
        "inputs": {},
        "config": {},
    }]
    return cloned


def _reset_phase(phase: dict[str, Any]) -> None:
    name = str(phase.get("phase") or "")
    phase.clear()
    phase.update(blank_phase(name))


def resume_recorded_units(
    manifest: dict[str, Any] | None,
    previous_state: dict[str, Any] | None,
    specs: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Continue a stored record. Completed units and completed phases stay."""
    if not isinstance(previous_state, dict):
        return None, "resume state is missing"
    current = previous_state.get("execution_record")
    if not isinstance(current, dict):
        return None, "resume state has no execution record"
    version = current.get("schema_version")
    if version == 1:
        record = upgrade_schema1_record(current)
    elif version == SCHEMA_VERSION:
        record = copy.deepcopy(current)
    else:
        return None, f"resume cannot read execution record schema {version!r}"
    spec_ids = [spec.get("unit_id") for spec in specs]
    record_ids = [unit.get("unit_id") for unit in _execution_units(record)]
    if spec_ids != record_ids:
        return None, "resume units do not match the recorded execution"
    phase_names = [str(item) for item in ((manifest or {}).get("phases") or []) if str(item).strip()]
    for unit in _execution_units(record):
        recorded = [str(row.get("phase") or "") for row in unit.get("phases") or [] if isinstance(row, dict)]
        if phase_names and recorded and recorded != phase_names:
            return None, f"resume phases do not match recorded unit {unit.get('unit_id')}"
        status = unit.get("status")
        if status == "complete":
            continue
        if status == "skipped":
            unit["status"] = "not_recorded"
            unit["started_at"] = None
            unit["finished_at"] = None
            unit["elapsed_s"] = None
            unit["elapsed_source"] = None
            unit["errors"] = [
                item for item in (unit.get("errors") or [])
                if not (isinstance(item, dict) and item.get("kind") == "unit")
            ]
            continue
        if status in {"failed", "error", "running", "interrupted"}:
            unit["status"] = "running"
            unit["finished_at"] = None
            unit["elapsed_s"] = None
            unit["elapsed_source"] = None
            for phase in unit.get("phases") or []:
                if not isinstance(phase, dict):
                    continue
                if phase.get("status") == "complete":
                    continue
                if phase.get("status") == "skipped" and str(phase.get("error") or "").startswith("skipped because "):
                    _reset_phase(phase)
                    continue
                if phase.get("status") in {"failed", "error", "running"}:
                    _reset_phase(phase)
    record["status"] = "running"
    record["finished_at"] = None
    record["elapsed_s"] = None
    record["elapsed_source"] = None
    record["schema_version"] = SCHEMA_VERSION
    bind_current_execution(record)
    # A resume keeps the recorded task and run. The manifest cannot retarget them.
    return record, None


def _legacy_status(state: dict[str, Any], results: dict[str, Any]) -> str:
    if state.get("ok") is True:
        return "complete"
    if state.get("failed_phase") or (isinstance(state.get("error"), str) and state.get("error")):
        return "failed"
    if any(isinstance(item, dict) and item.get("ok") is False for item in results.values()):
        return "failed"
    if state.get("started_at") and not state.get("finished_at"):
        return "interrupted" if results else "running"
    if state.get("finished_at"):
        return "failed"
    return "not_recorded"


def execution_record_from_legacy(
    manifest: dict[str, Any] | None,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Map an older state. Phase elapsed stays null unless that phase stored boundaries."""
    manifest = manifest or {}
    state = state or {}
    stored = state.get("execution_record")
    if isinstance(stored, dict) and stored.get("schema_version") == SCHEMA_VERSION:
        return stored
    if isinstance(stored, dict) and stored.get("schema_version") == 1:
        return upgrade_schema1_record(stored)
    results = state.get("phase_results") if isinstance(state.get("phase_results"), dict) else {}
    names: list[str] = []
    for source in (manifest.get("phases"), state.get("phases")):
        if names or not isinstance(source, list):
            continue
        for item in source:
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
    for key in results:
        if str(key) not in names:
            names.append(str(key))
    phases = [blank_phase(name) for name in names]
    by_name = {row["phase"]: row for row in phases}
    for name, result in results.items():
        row = by_name.get(str(name))
        if row is None or not isinstance(result, dict):
            continue
        row["status"] = status_from_result(result)
        row["run_dir"] = _phase_run_dir(result)
        row["job_id"] = _phase_job_id(result)
        row["error"] = _phase_error(result)
        row["measured_resources"] = measured_from_result(result)
        # Old phase returns have no start or end. Do not borrow the run timestamps.
        row["started_at"] = result.get("started_at") if parse_utc(result.get("started_at")) else None
        row["finished_at"] = result.get("finished_at") if parse_utc(result.get("finished_at")) else None
        if row["started_at"] and row["finished_at"]:
            row["elapsed_s"] = _elapsed_between(row["started_at"], row["finished_at"])
            row["elapsed_source"] = "timestamps" if row["elapsed_s"] is not None else None
    failed_name = state.get("failed_phase")
    if isinstance(failed_name, str) and failed_name in by_name:
        row = by_name[failed_name]
        if row["status"] == "not_recorded" and failed_name not in results:
            row["status"] = "failed"
            if isinstance(state.get("error"), str) and state["error"].strip():
                row["error"] = state["error"].strip()
    started = state.get("started_at") if parse_utc(state.get("started_at")) else None
    finished = state.get("finished_at") if parse_utc(state.get("finished_at")) else None
    elapsed = _elapsed_between(started, finished)
    recommendation = _recommendation(manifest)
    if recommendation is None and isinstance(state.get("recommendation"), dict):
        recommendation = copy.deepcopy(state["recommendation"])
    presentation = manifest.get("presentation")
    if not isinstance(presentation, dict) and isinstance(state.get("presentation"), dict):
        presentation = state.get("presentation")
    frozen = manifest.get("frozen_config")
    delivery = state.get("figure_delivery") if isinstance(state.get("figure_delivery"), dict) else None
    if delivery is None and isinstance(manifest.get("figure_delivery"), dict):
        delivery = manifest["figure_delivery"]
    plan = manifest.get("figure_plan") if isinstance(manifest.get("figure_plan"), dict) else None
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_id": _execution_id(manifest, started),
        "mode": "autopilot",
        "status": _legacy_status(state, results),
        "started_at": started,
        "finished_at": finished,
        "elapsed_s": elapsed,
        "elapsed_source": "timestamps" if elapsed is not None else None,
        "frozen_config": copy.deepcopy(frozen) if isinstance(frozen, dict) else None,
        "recommendation": recommendation,
        "unit_failure_policy": "skip_remaining",
        "units": [{
            "unit_id": manifest.get("out_name") if isinstance(manifest.get("out_name"), str) and str(manifest.get("out_name")).strip() else None,
            "status": _legacy_status(state, results),
            "started_at": None,
            "finished_at": None,
            "elapsed_s": None,
            "elapsed_source": None,
            "phases": phases,
            "run_dir": None,
            "job_id": None,
            "result_paths": [],
            "estimated_resources": not_recorded_estimated(),
            "measured_resources": not_recorded_measured(),
            "errors": [],
            "figure_delivery": delivery,
            "presentation": copy.deepcopy(presentation) if isinstance(presentation, dict) else None,
            "out_name": manifest.get("out_name") if isinstance(manifest.get("out_name"), str) else None,
            "inputs": {},
            "config": {},
        }],
        "figure_plan": plan,
        "figure_delivery": delivery,
        "result_paths": [],
        "estimated_resources": estimated_from_recommendation(recommendation),
        "measured_resources": (
            measured_from_result({"measured_resources": state.get("measured_resources")})
            if isinstance(state.get("measured_resources"), dict)
            else not_recorded_measured()
        ),
        "presentation": copy.deepcopy(presentation) if isinstance(presentation, dict) else None,
        "report_paths": state.get("report_paths") if isinstance(state.get("report_paths"), dict) else None,
        "errors": [],
        "purpose": None,
    }
    if isinstance(state.get("error"), str) and state["error"].strip():
        record["errors"].append({"kind": "workflow", "message": state["error"].strip()})
    unit = record["units"][0]
    unit_id = _text(unit.get("unit_id"))
    for path in _explicit_result_dirs(results):
        _add_result_path(record, "run_dir", path, unit_id)
        _add_result_path(unit, "run_dir", path, unit_id)
        summary = str(Path(path) / "results_summary" / "SUMMARY.md")
        _add_result_path(record, "summary", summary, unit_id)
        _add_result_path(unit, "summary", summary, unit_id)
    run_dirs = [row["path"] for row in unit["result_paths"] if row.get("kind") == "run_dir"]
    if len(run_dirs) == 1:
        unit["run_dir"] = run_dirs[0]
    job_ids = [
        str(row.get("job_id")) for row in phases
        if isinstance(row, dict) and row.get("job_id")
    ]
    if len(set(job_ids)) == 1:
        unit["job_id"] = job_ids[0]
    _add_result_path(record, "autopilot_state", _text(state.get("state_path")))
    _add_result_path(record, "autopilot_log", _text(state.get("log_path")))
    _remember_purpose(record, delivery, manifest)
    _sync_units(record)
    return record


def _explicit_result_dirs(results: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for result in results.values():
        if not isinstance(result, dict):
            continue
        for path in _explicit_run_dirs(result):
            if path not in found:
                found.append(path)
    return found


def execution_record_from_state(
    manifest: dict[str, Any] | None,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return the canonical record. A legacy state is mapped without being edited."""
    state = state or {}
    current = state.get("execution_record")
    if isinstance(current, dict) and current.get("schema_version") == SCHEMA_VERSION:
        return current
    if isinstance(current, dict) and current.get("schema_version") == 1:
        return upgrade_schema1_record(current)
    return execution_record_from_legacy(manifest, state)


def _apply_delivery_identity(record: dict[str, Any], delivery: dict[str, Any] | None) -> None:
    """Copy confirmed executor identity from figure delivery onto the execution record."""
    if not isinstance(delivery, dict):
        return
    block = record.get("execution") if isinstance(record.get("execution"), dict) else {}
    updated = dict(block)
    eid = str(delivery.get("executor_id") or "").strip()
    if eid and not str(updated.get("executor_id") or "").strip():
        updated["executor_id"] = eid
    mode = str(delivery.get("execution_mode") or "").strip()
    if mode in {"local", "ssh"} and not str(updated.get("mode") or "").strip():
        updated["mode"] = mode
    if updated:
        record["execution"] = updated
    if delivery.get("task_id") and not record.get("task_id"):
        record["task_id"] = delivery["task_id"]
    if delivery.get("run_id") and not record.get("run_id"):
        record["run_id"] = delivery["run_id"]


def record_for_publish(manifest: dict[str, Any] | None, state: dict[str, Any]) -> dict[str, Any]:
    """Attach a record when the state predates one, then follow the settled delivery."""
    record = execution_record_from_state(manifest, state)
    if state.get("execution_record") is not record:
        state["execution_record"] = record
    delivery = state.get("figure_delivery")
    if not isinstance(delivery, dict) and isinstance(manifest, dict):
        delivery = manifest.get("figure_delivery")
    current = record.get("figure_delivery")
    scoped = isinstance(current, dict) and current.get("unit_scoped") is True
    if isinstance(delivery, dict) and not scoped and current is not delivery:
        record["figure_delivery"] = delivery
        units = _execution_units(record)
        if len(units) == 1:
            units[0]["figure_delivery"] = delivery
        _remember_purpose(record, delivery, manifest if isinstance(manifest, dict) else None)
    _apply_delivery_identity(record, record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else delivery)
    if isinstance(manifest, dict):
        identity = manifest.get("execution") if isinstance(manifest.get("execution"), dict) else {}
        result = manifest.get("execution_result") if isinstance(manifest.get("execution_result"), dict) else {}
        block = record.get("execution") if isinstance(record.get("execution"), dict) else {}
        eid = str(block.get("executor_id") or identity.get("executor_id") or result.get("executor_id") or "").strip()
        if eid:
            updated = dict(block)
            updated["executor_id"] = eid
            mode = str(updated.get("mode") or identity.get("mode") or result.get("mode") or "").strip()
            if mode in {"local", "ssh"}:
                updated["mode"] = mode
            record["execution"] = updated
    return record


def _set_report_error(record: dict[str, Any], message: str | None) -> None:
    errors = [item for item in (record.get("errors") or []) if not (isinstance(item, dict) and item.get("kind") == "report")]
    if message:
        errors.append({"kind": "report", "message": message})
    record["errors"] = errors


def _show(value: Any) -> str:
    if value is None:
        return NOT_RECORDED
    if isinstance(value, str):
        text = value.strip()
        return text or NOT_RECORDED
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    return text.replace("\n", " ").strip() or NOT_RECORDED


def _show_status(value: Any) -> str:
    if value in (None, "", "not_recorded"):
        return NOT_RECORDED
    return str(value)


def _show_elapsed(value: Any) -> str:
    if value is None:
        return NOT_RECORDED
    return f"{float(value):.3f} s"


def _show_measured(block: Any) -> str:
    if not isinstance(block, dict) or block.get("status") != "recorded":
        return NOT_RECORDED
    parts: list[str] = []
    if block.get("wall_hours") is not None:
        parts.append(f"{block['wall_hours']} h")
    if block.get("peak_mem_gb") is not None:
        parts.append(f"{block['peak_mem_gb']} GiB")
    if block.get("source"):
        parts.append(str(block["source"]))
    return "; ".join(parts) if parts else "recorded"


def _decision_text(decision: Any) -> str | None:
    """Show the stored decision. Missing fields stay visible as not recorded."""
    if not isinstance(decision, dict):
        return None
    labels = (
        ("input_unit", "input_unit"),
        ("input_scale", "input_scale"),
        ("input_scale_source", "input_scale_source"),
        ("runtime_source", "runtime_source"),
        ("runtime_value", "runtime_value"),
        ("runtime_fallback_reason", "runtime_fallback_reason"),
        ("memory_source", "memory_source"),
        ("memory_value", "memory_value"),
        ("memory_fallback_reason", "memory_fallback_reason"),
    )
    bits = []
    for key, label in labels:
        value = decision.get(key)
        bits.append(f"{label} {NOT_RECORDED if value is None else value}")
    return "decision " + "; ".join(bits)


def _show_estimated(block: Any) -> str:
    if not isinstance(block, dict) or block.get("status") != "recorded":
        return NOT_RECORDED
    parts: list[str] = []
    if block.get("wall") is not None:
        parts.append(f"wall {_show(block['wall'])}")
    if block.get("memory") is not None:
        parts.append(f"memory {_show(block['memory'])}")
    if block.get("source"):
        parts.append(str(block["source"]))
    decision = _decision_text(block.get("resource_decision"))
    if decision:
        parts.append(decision)
    return "; ".join(parts) if parts else "recorded"


def _cell(value: str) -> str:
    return value.replace("|", "/").replace("\n", " ")


def _owned_phases(record: dict[str, Any]) -> list[tuple[dict[str, Any] | None, dict[str, Any]]]:
    units = _execution_units(record)
    found: list[tuple[dict[str, Any] | None, dict[str, Any]]] = []
    if units:
        for unit in units:
            for row in unit.get("phases") or []:
                if isinstance(row, dict):
                    found.append((unit, row))
        return found
    for row in record.get("phases") or []:
        if isinstance(row, dict):
            found.append((None, row))
    return found


def _failed_phase(record: dict[str, Any]) -> str:
    multiple = len(_execution_units(record)) > 1
    names = []
    for unit, row in _owned_phases(record):
        if row.get("status") not in {"failed", "error"}:
            continue
        name = str(row.get("phase") or "")
        if multiple and unit is not None:
            name = f"{unit.get('unit_id')} {name}"
        names.append(name)
    return ", ".join(names) if names else NOT_RECORDED


def _input_rows(record: dict[str, Any]) -> list[tuple[str, str]]:
    frozen = record.get("frozen_config")
    if not isinstance(frozen, dict):
        return [("Frozen config", NOT_RECORDED)]
    rows = []
    for key in _INPUT_KEYS:
        rows.append((key, _show(frozen.get(key))))
    return rows


def _stage_runtime_rows(record: dict[str, Any]) -> list[tuple[str, str]]:
    """Estimated and observed stage time. Measured memory is not filled from the estimate."""
    rows = record.get("stage_status")
    if not isinstance(rows, list) or not rows:
        return []
    actual = record.get("actual_duration_hours")
    method = str(record.get("actual_duration_method") or "")
    actual_text = NOT_RECORDED if actual is None else f"{actual} h"
    if actual is not None and method:
        actual_text = f"{actual_text} ({method})"
    table = [
        ("Estimated duration", _show(record.get("estimated_duration_hours"))),
        ("Actual duration", actual_text),
    ]
    for row in rows:
        if not isinstance(row, dict):
            continue
        parts = [str(row.get("status") or NOT_RECORDED)]
        if row.get("estimated_hours") is not None:
            parts.append(f"estimated {row['estimated_hours']} h")
        if row.get("elapsed_hours") is not None:
            parts.append(f"actual {row['elapsed_hours']} h")
        elif row.get("actual_duration_status"):
            parts.append(str(row["actual_duration_status"]))
        if row.get("slurm_state"):
            parts.append(str(row["slurm_state"]))
        if row.get("error"):
            parts.append(str(row["error"]))
        table.append((str(row.get("stage") or "stage"), "; ".join(parts)))
    return table


def _recommendation_rows(record: dict[str, Any]) -> list[tuple[str, str]]:
    recommendation = record.get("recommendation")
    if not isinstance(recommendation, dict):
        return [("Recommendation", NOT_RECORDED)]
    rows = [("Recommendation", "recorded")]
    for key in _RECOMMENDATION_KEYS:
        rows.append((key, _show(recommendation.get(key))))
    return rows


def _summary_links(record: dict[str, Any], report_dir: Path) -> list[tuple[str, str]]:
    """Link a recorded summary file. Paths come from the record, not a directory scan."""
    from .run_report import _link

    links: list[tuple[str, str]] = []
    seen: set[str] = set()
    rows: list[Any] = list(record.get("result_paths") or [])
    for unit in _execution_units(record):
        rows.extend(unit.get("result_paths") or [])
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") not in {"run_dir", "summary"}:
            continue
        text = _text(row.get("path"))
        if not text:
            continue
        path = Path(text) if row.get("kind") == "summary" else Path(text).joinpath(*_SUMMARY_PARTS)
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            resolved = str(path.resolve())
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        label = path.name
        if row.get("unit_id"):
            label = f"{row['unit_id']} {path.name}"
        links.append((label, _link(report_dir, path)))
    return links


def _output_items(record: dict[str, Any], section: dict[str, Any], report_dir: Path) -> list[tuple[str, str | None]]:
    from .run_report import _link

    items: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for path in section.get("files") or []:
        if path in seen:
            continue
        seen.add(path)
        items.append((Path(path).name, _link(report_dir, Path(path))))
    for row in record.get("result_paths") or []:
        if not isinstance(row, dict) or row.get("kind") not in {"autopilot_state", "autopilot_log"}:
            continue
        text = _text(row.get("path"))
        if text:
            items.append((Path(text).name, None))
    return items


def _executor_label(record: dict[str, Any]) -> str:
    block = record.get("execution")
    if not isinstance(block, dict):
        delivery = record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else {}
        return str(delivery.get("executor_id") or "").strip() or NOT_RECORDED
    executor_id = str(block.get("executor_id") or "").strip()
    if not executor_id:
        delivery = record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else {}
        executor_id = str(delivery.get("executor_id") or "").strip()
    if executor_id:
        return executor_id
    mode = str(block.get("mode") or "").strip()
    if mode == "local":
        return "local"
    return NOT_RECORDED


def _scheduler_label(record: dict[str, Any]) -> str:
    block = record.get("execution")
    if not isinstance(block, dict):
        return NOT_RECORDED
    return str(block.get("scheduler") or "").strip() or NOT_RECORDED


def _preparation_rows(record: dict[str, Any]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    multiple = len(_execution_units(record)) > 1
    for unit, phase in _owned_phases(record):
        prepared = phase.get("dataset_preparation")
        if not isinstance(prepared, dict):
            continue
        name = str(phase.get("phase") or "phase")
        if multiple and unit is not None:
            name = f"{unit.get('unit_id')} {name}"
        fetched = ", ".join(str(item) for item in prepared.get("fetched") or []) or NOT_RECORDED
        notes = "; ".join(str(item) for item in prepared.get("notes") or []) or NOT_RECORDED
        rows.extend([
            (f"{name} bam", _show(prepared.get("bam"))),
            (f"{name} peaks", _show(prepared.get("peaks"))),
            (f"{name} fetched", fetched),
            (f"{name} notes", notes),
            (f"{name} executor", _show(prepared.get("executor_id"))),
        ])
    return rows


def _analysis_label(delivery: Any) -> str:
    if not isinstance(delivery, dict):
        return "ok"
    return "ok" if delivery.get("analysis_ok", True) else "failed"


def _phase_view(row: dict[str, Any]) -> dict[str, str]:
    return {
        "phase": _show(row.get("phase")),
        "status": _show_status(row.get("status")),
        "elapsed": _show_elapsed(row.get("elapsed_s")),
        "run_dir": _show(row.get("run_dir")),
        "job_id": _show(row.get("job_id")),
        "error": _show(row.get("error")),
        "measured": _show_measured(row.get("measured_resources")),
    }


def build_report_view(record: dict[str, Any] | None, report_dir: Path) -> dict[str, Any]:
    """One view for Markdown and HTML. Figure files come only from figure_delivery."""
    from .run_report import figure_section

    record = record or {}
    owned = _execution_units(record)
    multiple = len(owned) > 1
    delivery = record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else {}
    scoped = isinstance(delivery, dict) and delivery.get("unit_scoped") is True
    if scoped:
        section = {"themes": [], "notes": [], "skip_count": 0, "figures": [], "files": []}
        figure_note = "Figures are recorded on each unit."
    else:
        section = figure_section(delivery, report_dir)
        figure_note = None
    if len(owned) == 1:
        source_phases = [row for row in owned[0].get("phases") or [] if isinstance(row, dict)]
    elif not owned:
        source_phases = [row for row in record.get("phases") or [] if isinstance(row, dict)]
    else:
        source_phases = []
    phases = [_phase_view(row) for row in source_phases]
    unit_views = []
    files = list(section.get("files") or [])
    for unit in owned:
        figure = None
        if multiple and isinstance(unit.get("figure_delivery"), dict):
            figure = figure_section(unit["figure_delivery"], report_dir)
            for path in figure.get("files") or []:
                if path not in files:
                    files.append(path)
        paths = [
            f"{row.get('kind')}: {row.get('path')}"
            for row in unit.get("result_paths") or []
            if isinstance(row, dict) and row.get("path")
        ]
        unit_views.append({
            "unit_id": _show(unit.get("unit_id")),
            "status": _show_status(unit.get("status")),
            "elapsed": _show_elapsed(unit.get("elapsed_s")),
            "run_dir": _show(unit.get("run_dir")),
            "job_id": _show(unit.get("job_id")),
            "out_name": _show(unit.get("out_name")),
            "inputs": _show(unit.get("inputs")) if unit.get("inputs") else NOT_RECORDED,
            "paths": paths,
            "phases": [_phase_view(row) for row in unit.get("phases") or [] if isinstance(row, dict)],
            "figure": figure,
        })
    section = {**section, "files": files}
    errors = []
    for item in record.get("errors") or []:
        if isinstance(item, dict) and item.get("message"):
            kind = item.get("kind") or "error"
            errors.append(f"{kind}: {item['message']}")
        elif isinstance(item, str) and item.strip():
            errors.append(item.strip())
    return {
        "summary": [
            ("Task", _show(record.get("task_id"))),
            ("Run", _show(record.get("run_id"))),
            ("Execution", _show(record.get("execution_id"))),
            ("Mode", _show(record.get("mode"))),
            ("Run status", _show_status(record.get("status"))),
            ("Purpose", _show(record.get("purpose"))),
            ("Elapsed", _show_elapsed(record.get("elapsed_s"))),
            ("Analysis", _analysis_label(delivery)),
            ("Failed phase", _failed_phase(record)),
            ("Executor", _executor_label(record)),
            ("Scheduler", _scheduler_label(record)),
        ],
        "preparation": _preparation_rows(record),
        "inputs": _input_rows(record),
        "recommendation": _recommendation_rows(record),
        "estimated": [("Estimated resources", _show_estimated(record.get("estimated_resources")))],
        "measured": [("Measured resources", _show_measured(record.get("measured_resources")))],
        "stage_runtime": _stage_runtime_rows(record),
        "resource_note": (
            "Estimated resources come from a recorded recommendation. "
            "Measured resources come from scheduler fields recorded on a phase. "
            "A missing value stays not recorded. "
            "Run elapsed is the autopilot boundary and is not the sum of unit elapsed values."
        ),
        "phases": phases,
        "phase_note": "Phases are recorded on each unit." if multiple else None,
        "units": unit_views,
        "figure": section,
        "figure_note": figure_note,
        "summaries": _summary_links(record, report_dir),
        "outputs": _output_items(record, section, report_dir),
        "errors": errors,
        "presentation": record.get("presentation") if isinstance(record.get("presentation"), dict) else None,
    }


def render_execution_report(record: dict[str, Any] | None, report_dir: Path) -> dict[str, str]:
    view = build_report_view(record, report_dir)
    return {"markdown": _markdown(view), "html": _html(view)}


def _markdown_table(rows: list[tuple[str, str]]) -> list[str]:
    lines = ["| Field | Value |", "| --- | --- |"]
    for label, value in rows:
        lines.append(f"| {_cell(label)} | {_cell(value)} |")
    return lines


def _markdown_phases(rows: list[dict[str, str]], note: str | None) -> list[str]:
    if not rows:
        return [note or "No phase results were recorded.", ""]
    lines = [
        "| Phase | Status | Elapsed | Run dir | Job | Error | Measured |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_cell(row[key]) for key in (
            "phase", "status", "elapsed", "run_dir", "job_id", "error", "measured",
        )) + " |")
    lines.append("")
    return lines


def _markdown_unit(unit: dict[str, Any]) -> list[str]:
    from .run_report import render_figure_markdown

    lines = [
        f"### Unit {unit['unit_id']}",
        "",
        *_markdown_table([
            ("Status", unit["status"]),
            ("Elapsed", unit["elapsed"]),
            ("Run dir", unit["run_dir"]),
            ("Job", unit["job_id"]),
            ("Out name", unit["out_name"]),
            ("Inputs", unit["inputs"]),
        ]),
        "",
        "#### Phases",
        "",
        *_markdown_phases(unit.get("phases") or [], None),
        "#### Results",
        "",
    ]
    if unit.get("paths"):
        lines.extend(f"- {path}" for path in unit["paths"])
    else:
        lines.append("No unit result paths were recorded.")
    lines.append("")
    if unit.get("figure") is not None:
        lines.extend(["#### Figures", ""])
        lines.extend(render_figure_markdown(unit["figure"]))
        lines.append("")
    return lines


def _markdown(view: dict[str, Any]) -> str:
    from .run_report import render_figure_markdown

    lines = ["# Run Report", "", "## Run summary", "", *_markdown_table(view["summary"]), ""]
    if view.get("preparation"):
        lines.extend(["## Benchmark preparation", "", *_markdown_table(view["preparation"]), ""])
    lines.extend(["## Inputs", "", *_markdown_table(view["inputs"]), ""])
    lines.extend(["## Recommendation", "", *_markdown_table(view["recommendation"]), ""])
    lines.extend([
        "## Resources",
        "",
        view["resource_note"],
        "",
        "### Estimated",
        "",
        *_markdown_table(view["estimated"]),
        "",
        "### Measured",
        "",
        *_markdown_table(view["measured"]),
        "",
    ])
    if view.get("stage_runtime"):
        lines.extend([
            "### Stage runtime",
            "",
            *_markdown_table(view["stage_runtime"]),
            "",
        ])
    lines.extend([
        "## Phases",
        "",
    ])
    lines.extend(_markdown_phases(view["phases"], view.get("phase_note")))
    lines.extend(["## Units", ""])
    lines.append(
        "Each unit elapsed value uses that unit's own boundary. "
        "It is not added into the run elapsed."
    )
    lines.append("")
    if not view.get("units"):
        lines.extend(["No units were recorded.", ""])
    for unit in view.get("units") or []:
        lines.extend(_markdown_unit(unit))
    lines.extend(["## Figures", ""])
    if view.get("figure_note"):
        lines.extend([view["figure_note"], ""])
    else:
        lines.extend(render_figure_markdown(view["figure"]))
    lines.extend(["", "## Scientific results", ""])
    if view["summaries"]:
        for name, link in view["summaries"]:
            lines.append(f"- [{name}]({link})")
    else:
        lines.append("Scientific summary: not recorded")
    lines.extend(["", "## Output files", ""])
    if view["outputs"]:
        for name, link in view["outputs"]:
            lines.append(f"- [{name}]({link})" if link else f"- {name}")
    else:
        lines.append("No output files were recorded.")
    lines.extend(["", "## Errors", ""])
    if view["errors"]:
        lines.extend(f"- {item}" for item in view["errors"])
    else:
        lines.append("No errors were recorded.")
    if view.get("presentation"):
        lines.extend(["", "## Presentation", "", _show(view["presentation"]), ""])
    lines.append("")
    return "\n".join(lines)


def _html_table(rows: list[tuple[str, str]]) -> str:
    body = []
    for label, value in rows:
        body.append(
            "<tr><th>" + html.escape(label) + "</th><td>"
            + html.escape(value) + "</td></tr>"
        )
    return "<table><tbody>" + "".join(body) + "</tbody></table>"


def _html_unit(unit: dict[str, Any]) -> str:
    from .run_report import render_figure_html

    phase_rows = []
    rows = unit.get("phases") or []
    if not rows:
        phase_table = "<p>No phase results were recorded.</p>"
    else:
        phase_rows.append(
            "<tr><th>Phase</th><th>Status</th><th>Elapsed</th><th>Run dir</th>"
            "<th>Job</th><th>Error</th><th>Measured</th></tr>"
        )
        for row in rows:
            cells = "".join(f"<td>{html.escape(row[key])}</td>" for key in (
                "phase", "status", "elapsed", "run_dir", "job_id", "error", "measured",
            ))
            phase_rows.append(f"<tr>{cells}</tr>")
        phase_table = "<table>" + "".join(phase_rows) + "</table>"
    paths = unit.get("paths") or []
    path_list = "<ul>" + "".join(f"<li>{html.escape(path)}</li>" for path in paths) + "</ul>" if paths else "<p>No unit result paths were recorded.</p>"
    figures = ""
    if unit.get("figure") is not None:
        figures = "<h4>Figures</h4>" + render_figure_html(unit["figure"])
    return "".join([
        f"<h3>Unit {html.escape(unit['unit_id'])}</h3>",
        _html_table([
            ("Status", unit["status"]),
            ("Elapsed", unit["elapsed"]),
            ("Run dir", unit["run_dir"]),
            ("Job", unit["job_id"]),
            ("Out name", unit["out_name"]),
            ("Inputs", unit["inputs"]),
        ]),
        "<h4>Phases</h4>",
        phase_table,
        "<h4>Results</h4>",
        path_list,
        figures,
    ])


def _html(view: dict[str, Any]) -> str:
    from .run_report import render_figure_html

    phase_rows = []
    if not view["phases"]:
        phase_table = "<p>No phase results were recorded.</p>"
    else:
        phase_rows.append(
            "<tr><th>Phase</th><th>Status</th><th>Elapsed</th><th>Run dir</th>"
            "<th>Job</th><th>Error</th><th>Measured</th></tr>"
        )
        for row in view["phases"]:
            cells = "".join(f"<td>{html.escape(row[key])}</td>" for key in (
                "phase", "status", "elapsed", "run_dir", "job_id", "error", "measured",
            ))
            phase_rows.append(f"<tr>{cells}</tr>")
        phase_table = "<table>" + "".join(phase_rows) + "</table>"
    if not view["phases"] and view.get("phase_note"):
        phase_table = "<p>" + html.escape(view["phase_note"]) + "</p>"
    outputs = ["<ul>"]
    if not view["outputs"]:
        outputs.append("<li>No output files were recorded.</li>")
    for name, link in view["outputs"]:
        label = html.escape(name)
        if link:
            outputs.append(f"<li><a href=\"{html.escape(link, quote=True)}\">{label}</a></li>")
        else:
            outputs.append(f"<li>{label}</li>")
    outputs.append("</ul>")
    if view["summaries"]:
        science = "<ul>" + "".join(
            f"<li><a href=\"{html.escape(link, quote=True)}\">{html.escape(name)}</a></li>"
            for name, link in view["summaries"]
        ) + "</ul>"
    else:
        science = "<p>Scientific summary: not recorded</p>"
    if view["errors"]:
        problems = "<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in view["errors"]) + "</ul>"
    else:
        problems = "<p>No errors were recorded.</p>"
    presentation = ""
    if view.get("presentation"):
        presentation = "<h2>Presentation</h2><p>" + html.escape(_show(view["presentation"])) + "</p>"
    return "\n".join([
        "<!DOCTYPE html>",
        "<html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<title>Run Report</title>",
        "<style>body{font:17px/1.5 Georgia,serif;max-width:920px;margin:2rem auto;padding:0 1.25rem;color:#1c1c1c;background:#fff}",
        "h1,h2,h3,h4{font-family:Helvetica,Arial,sans-serif}img{max-width:100%;height:auto}",
        "table{border-collapse:collapse;width:100%}td,th{border:1px solid #d9d9d9;padding:.35rem .55rem;text-align:left;vertical-align:top}",
        "</style></head><body>",
        "<h1>Run Report</h1>",
        "<h2>Run summary</h2>",
        _html_table(view["summary"]),
        *(
            ["<h2>Benchmark preparation</h2>", _html_table(view["preparation"])]
            if view.get("preparation") else []
        ),
        "<h2>Inputs</h2>",
        _html_table(view["inputs"]),
        "<h2>Recommendation</h2>",
        _html_table(view["recommendation"]),
        "<h2>Resources</h2>",
        f"<p>{html.escape(view['resource_note'])}</p>",
        "<h3>Estimated</h3>",
        _html_table(view["estimated"]),
        "<h3>Measured</h3>",
        _html_table(view["measured"]),
        *(
            ["<h3>Stage runtime</h3>", _html_table(view["stage_runtime"])]
            if view.get("stage_runtime") else []
        ),
        "<h2>Phases</h2>",
        phase_table,
        "<h2>Units</h2>",
        "<p>Each unit elapsed value uses that unit's own boundary. It is not added into the run elapsed.</p>",
        "".join(_html_unit(unit) for unit in view.get("units") or []) or "<p>No units were recorded.</p>",
        "<h2>Figures</h2>",
        (
            "<p>" + html.escape(view["figure_note"]) + "</p>"
            if view.get("figure_note")
            else render_figure_html(view["figure"])
        ),
        "<h2>Scientific results</h2>",
        science,
        "<h2>Output files</h2>",
        "".join(outputs),
        "<h2>Errors</h2>",
        problems,
        presentation,
        "</body></html>",
        "",
    ])


def _invoke_writer(writer: Callable[..., Any], path: str, text: str) -> str | None:
    try:
        result = writer(path, text)
    except Exception as exc:
        return str(exc)
    if result is None:
        return None
    if getattr(result, "ok", None) is False:
        detail = getattr(result, "stderr", None) or getattr(result, "stdout", None) or "report write failed"
        return str(detail)
    return None


def _local_writer(path: str, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def publish_execution_report(
    execution_record: dict[str, Any] | None,
    output_dir: str | Path,
    *,
    writer: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Write ``RUN_REPORT.md``, ``RUN_REPORT.html``, and a notebook report.

    A Markdown or HTML write failure is stored as a report error. The notebook
    is written only after those two files succeed. A notebook failure is stored
    on ``notebook_report`` and leaves phase status, elapsed, and
    ``figure_delivery`` unchanged.
    """
    record = execution_record if isinstance(execution_record, dict) else {}
    report_dir = Path(output_dir)
    rendered = render_execution_report(record, report_dir)
    markdown_path = str(report_dir / "RUN_REPORT.md")
    html_path = str(report_dir / "RUN_REPORT.html")
    summary_path = str(report_dir / "summary.html")
    sink = writer or _local_writer
    error = _invoke_writer(sink, markdown_path, rendered["markdown"])
    if error is None:
        error = _invoke_writer(sink, html_path, rendered["html"])
    if error is None:
        # Same delivery and execution identity as RUN_REPORT.html. Not the
        # historical ``results_summary/summary.html`` under a caller run.
        error = _invoke_writer(sink, summary_path, rendered["html"])
    if error is not None:
        if isinstance(execution_record, dict):
            _set_report_error(execution_record, error)
        return {
            "ok": False,
            "error": error,
            "markdown": rendered["markdown"],
            "html": rendered["html"],
        }
    paths = {"markdown": markdown_path, "html": html_path, "summary": summary_path}
    notebook_report = _publish_notebook(record, report_dir, sink)
    if notebook_report.get("ok") and notebook_report.get("path"):
        paths["notebook"] = str(notebook_report["path"])
    if isinstance(execution_record, dict):
        _set_report_error(execution_record, None)
        execution_record["notebook_report"] = notebook_report
        execution_record["report_paths"] = paths
        _note_report_reference(execution_record, paths)
    return {
        "ok": True,
        "markdown": rendered["markdown"],
        "html": rendered["html"],
        "report_paths": paths,
        "notebook_report": notebook_report,
    }


def _note_report_reference(record: dict[str, Any], paths: dict[str, str]) -> None:
    """Point at the published report without rewriting the run file."""
    task_id = _identity_text(record.get("task_id"))
    run_id = _identity_text(record.get("run_id"))
    if not task_id or not run_id:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("YETI_CONTEXT_RECORDS_ROOT"):
        return
    try:
        from .context_manager import default_manager, require_task_id

        manager = default_manager()
        safe_task = require_task_id(task_id)
        run_path = manager.store.directory / "tasks" / safe_task / "runs" / run_id / "run.json"
        if not run_path.is_file():
            return
        ref_path = run_path.with_name("report_ref.json")
        if ref_path.is_file():
            return
        before = run_path.read_bytes()
        manager.store.write_json(ref_path, {
            "task_id": safe_task,
            "run_id": run_id,
            "execution_id": record.get("execution_id"),
            "report_paths": dict(paths),
        })
        from .task_archive import note_report

        note_report(safe_task, run_id, dict(paths), record.get("execution_id"))
        if run_path.read_bytes() != before:
            run_path.write_bytes(before)
    except Exception:
        return


def _publish_notebook(record: dict[str, Any], report_dir: Path, writer: Callable[..., Any]) -> dict[str, Any]:
    """Extend the existing report delivery with one notebook. Failure stays local."""
    try:
        from .notebook_report import generate_notebook_report

        result = generate_notebook_report(record, report_dir, writer=writer)
    except Exception as exc:
        return {"ok": False, "status": "failed", "error": str(exc)}
    if not isinstance(result, dict):
        return {"ok": False, "status": "failed", "error": "notebook generator returned no record"}
    return result
