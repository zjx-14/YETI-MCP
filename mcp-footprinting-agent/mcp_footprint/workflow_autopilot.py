"""Local Autopilot orchestration.

After ``plan_request`` is confirmed, ``run_autonomous_workflow`` keeps the
phase loop in this process:

  setup → catalog preprocess OR user prep_chain → caller / external evaluate → downstream

Remote commands, files, and scientific jobs go through the selected executor.
The remote host does not need Footprint or an MCP server installed. Progress:
``{session_dir}/autopilot.log`` and ``autopilot_state.json``. The execution
record is the ``execution_record`` object inside that state file.
"""

from __future__ import annotations

import argparse
import copy
import json
import shlex
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

from .benchmark_auto_prep import (
    _output_paths,
    build_prep_submission,
    execution_summary,
    mark_step_submitted,
    next_auto_step,
    plan_benchmark_preprocess,
    resolve_plan_for_run,
    sync_step_statuses_from_disk,
)
from .benchmark_data import collect_probe_paths
from .benchmark_preprocess_progress import persist_preprocess_artifacts
from .config import Config, load_config
from .executor import CommandResult, Executor
from .job_submit import submit_prep_spec
from .runs import build_prep_spec

MANIFEST_VERSION = 2
_DEFAULT_POLL_SEC = 120
_DEFAULT_MAX_WAIT_HOURS = 168

_SLURM_FAILURE = frozenset({
    "FAILED",
    "CANCELLED",
    "TIMEOUT",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "BOOT_FAIL",
    "DEADLINE",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _exit_code_text(status: dict[str, Any] | None, run_dir: str | None, ex: Executor) -> str | None:
    """Exit code text from a status payload or ``job.exitcode``. Blank means missing."""
    status = status if isinstance(status, dict) else {}
    for raw in (status.get("exit_code"), status.get("detail")):
        if raw in (None, ""):
            continue
        head = str(raw).strip().split(":", 1)[0].strip()
        if head.lstrip("-").isdigit():
            return head
    if not run_dir:
        return None
    rc = ex.run(f"cat {shlex.quote(run_dir)}/job.exitcode 2>/dev/null", effect=False)
    text = rc.stdout if isinstance(getattr(rc, "stdout", None), str) else ""
    code = text.strip().split(":", 1)[0].strip() if getattr(rc, "ok", False) else ""
    return code if code.lstrip("-").isdigit() else None


def _terminal_success(state: str, run_dir: str | None, ex: Executor, status: dict[str, Any] | None = None) -> bool:
    """Success requires exit code 0. ``COMPLETED`` without an exit code is not success."""
    if state in _SLURM_FAILURE or str(state).startswith(tuple(_SLURM_FAILURE)):
        return False
    code = _exit_code_text(status, run_dir, ex)
    if state in {"COMPLETED", "DONE_OR_GONE"}:
        return code == "0"
    return False


def _terminal_failure(state: str, run_dir: str | None, ex: Executor, status: dict[str, Any] | None = None) -> bool:
    if state in _SLURM_FAILURE or str(state).startswith(tuple(_SLURM_FAILURE)):
        return True
    code = _exit_code_text(status, run_dir, ex)
    if state in {"COMPLETED", "DONE_OR_GONE"} and code not in (None, "") and code != "0":
        return True
    return False


def wait_for_job(
    ex: Executor,
    job_id: str,
    run_dir: str | None,
    *,
    poll_interval_sec: int = _DEFAULT_POLL_SEC,
    max_wait_sec: int,
) -> dict[str, Any]:
    """Block until the job reaches a terminal state or timeout."""
    started = time.time()
    last: dict[str, Any] = {}
    while True:
        last = ex.status(job_id, run_dir=run_dir)
        state = str(last.get("state") or "UNKNOWN")
        if _terminal_success(state, run_dir, ex, last):
            return {"ok": True, "state": state, **last}
        if _terminal_failure(state, run_dir, ex, last):
            return {"ok": False, "state": state, **last}
        if state in {"COMPLETED", "DONE_OR_GONE"}:
            return {
                "ok": False,
                "incomplete": True,
                "unverified": True,
                "state": state,
                "error": "exit code was not recorded",
                **last,
            }
        if time.time() - started > max_wait_sec:
            return {
                "ok": False,
                "error": "autopilot wait timeout",
                "waited_sec": int(time.time() - started),
                **last,
            }
        time.sleep(max(5, int(poll_interval_sec)))


def session_dir(cfg: Config, session_name: str, *, task_id: str | None = None) -> str:
    """Autopilot directory for one session name.

    A bound task writes under ``_autopilot/tasks/<task_id>/``. Two tasks that
    reuse the same session name do not share that directory. A call with no
    task keeps the historical ``_autopilot/<name>`` path.
    """
    root = str(cfg.runs_root or "").rstrip("/")
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in session_name)[:80] or "session"
    chosen = task_id
    if chosen is None:
        from .context_manager import bound_task_id

        chosen = bound_task_id()
    if chosen:
        from .context_manager import require_task_id

        return f"{root}/_autopilot/tasks/{require_task_id(chosen)}/{safe}"
    return f"{root}/_autopilot/{safe}"


def build_manifest(
    cfg: Config,
    *,
    request_plan: dict[str, Any],
    session_name: str,
    user_inputs: dict[str, Any] | None = None,
    phases: list[str] | None = None,
    dataset: str | None = None,
    caller: str | None = None,
    out_name: str | None = None,
    run_evaluate: bool = True,
    use_pipeline: bool | None = None,
    poll_interval_sec: int = _DEFAULT_POLL_SEC,
    max_wait_hours: float = _DEFAULT_MAX_WAIT_HOURS,
    skip_setup: bool = False,
    units: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from .autopilot_config import freeze_autopilot_config
    from .user_autopilot import resolve_phases

    plan = dict(request_plan)
    snap = dict(user_inputs or {})
    ds = dataset or plan.get("dataset")
    cal = caller or plan.get("caller")
    planned_name = str(plan.get("out_name") or "").strip()
    oname = out_name or planned_name or (f"{cal}_{ds}".replace("/", "_") if cal and ds else session_name)
    from .context_manager import bound_resolution, bound_task_id

    task = bound_task_id()
    resolved = bound_resolution() or {}
    sess = session_dir(cfg, session_name, task_id=task)
    phase_list = phases or resolve_phases(plan, snap)
    from .remediation import autopilot_remediate_enabled

    body = {
        "version": MANIFEST_VERSION,
        "created_at": _utc_now(),
        "session_dir": sess,
        "manifest_path": f"{sess}/manifest.json",
        "log_path": f"{sess}/autopilot.log",
        "state_path": f"{sess}/autopilot_state.json",
        "request_plan": plan,
        "user_inputs": snap,
        "frozen_config": freeze_autopilot_config(plan, snap),
        "phases": phase_list,
        "dataset": ds,
        "caller": cal,
        "out_name": oname,
        "run_evaluate": run_evaluate,
        "use_pipeline": use_pipeline,
        "poll_interval_sec": poll_interval_sec,
        "max_wait_sec": int(max_wait_hours * 3600),
        "skip_setup": skip_setup,
        "prep_out_name": f"prep_{ds}" if ds else None,
        "auto_remediate_probe": autopilot_remediate_enabled(snap),
    }
    if task:
        body["task_id"] = task
    handle = str(resolved.get("context_handle") or "").strip()
    if handle:
        body["context_id"] = handle
    declared = units if units is not None else plan.get("units")
    if declared is not None:
        body["units"] = copy.deepcopy(declared)
    return body


def _append_log(ex: Executor, path: str, line: str) -> None:
    msg = f"[{_utc_now()}] {line}\n"
    parent = str(path).rsplit("/", 1)[0]
    ex.mkdirs(parent)
    ex.append_file(path, msg)
    from .task_archive import append_execution_line

    note = append_execution_line(line)
    if note.get("repaired") or (not note.get("ok", True) and not note.get("skipped")):
        _ARCHIVE_ERROR.append(note)


_ARCHIVE_ERROR: list[dict] = []


def _write_state(ex: Executor, path: str, body: dict[str, Any]) -> CommandResult:
    """Replace the state file. The previous JSON stays until this returns ok."""
    parent = str(path).rsplit("/", 1)[0]
    try:
        made = ex.mkdirs(parent)
    except Exception as exc:
        return CommandResult(False, 1, "", str(exc), f"mkdir {parent}")
    if not getattr(made, "ok", False):
        detail = str(
            getattr(made, "stderr", "") or getattr(made, "stdout", "")
            or "could not create the state directory"
        )
        return CommandResult(
            False,
            int(getattr(made, "returncode", 1) or 1),
            str(getattr(made, "stdout", "") or ""),
            detail,
            str(getattr(made, "command", "") or f"mkdir {parent}"),
        )
    try:
        payload = json.dumps(body, indent=2) + "\n"
        written = ex.replace_file(path, payload)
    except Exception as exc:
        return CommandResult(False, 1, "", str(exc), f"replace {path}")
    if isinstance(written, CommandResult):
        return written
    if getattr(written, "ok", False):
        return CommandResult(True, 0, str(getattr(written, "stdout", "") or ""), "", f"replace {path}")
    detail = str(getattr(written, "stderr", "") or getattr(written, "stdout", "") or "replace failed")
    return CommandResult(
        False,
        int(getattr(written, "returncode", 1) or 1),
        str(getattr(written, "stdout", "") or ""),
        detail,
        str(getattr(written, "command", "") or f"replace {path}"),
    )


def _state_write_error(result: Any) -> str:
    detail = str(getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
    return "execution state was not saved: " + (detail or "replace failed")


def _discard_unpersisted(
    state: dict[str, Any],
    persisted: dict[str, Any] | None,
    message: str,
) -> None:
    """Drop status that never replaced the previous state file."""
    if persisted is not None:
        state.clear()
        state.update(copy.deepcopy(persisted))
    state["ok"] = False
    state["error"] = message
    record = state.get("execution_record")
    if not isinstance(record, dict):
        return
    if persisted is None or record.get("status") == "complete":
        record["status"] = "failed"
    errors = record.setdefault("errors", [])
    if not any(isinstance(item, dict) and item.get("message") == message for item in errors):
        errors.append({"kind": "workflow", "message": message})


def _running_phase_jobs(prior_state: dict[str, Any] | None) -> dict[tuple[str, str], str]:
    """Job ids stored on phases whose completion was never committed."""
    found: dict[tuple[str, str], str] = {}
    if not isinstance(prior_state, dict):
        return found
    record = prior_state.get("execution_record")
    if not isinstance(record, dict):
        return found
    for unit in record.get("units") or []:
        if not isinstance(unit, dict):
            continue
        unit_id = str(unit.get("unit_id") or "")
        unit_job = str(unit.get("job_id") or "").strip()
        for phase in unit.get("phases") or []:
            if not isinstance(phase, dict) or phase.get("status") != "running":
                continue
            job_id = str(phase.get("job_id") or unit_job or "").strip()
            if job_id:
                found[(unit_id, str(phase.get("phase") or ""))] = job_id
    return found


def probe_interrupted_phase(
    attempt: dict[str, Any],
    *,
    journal: dict[str, Any] | None,
    execution_job_id: str | None,
    job_file: dict[str, Any] | None,
    status: dict[str, Any] | None,
    status_ok: bool,
    interrupted: bool,
) -> dict[str, Any]:
    """Reconcile one interrupted phase. Does not submit and does not infer success.

    ``job.json`` is only one source. A missing file stays unresolved when the
    journal, the attempt, and the execution record also have no job id.
    """
    from .task_plan import judge_outcome, resolve_submission_record

    resolved = resolve_submission_record(
        attempt,
        journal,
        execution_job_id=execution_job_id,
        job_file=job_file,
    )
    prior = str(attempt.get("prior_status") or "")
    if not resolved.get("found"):
        if interrupted and prior != "PREPARED":
            return {
                "query_ok": False,
                "found": False,
                "submit": False,
                "reason": "job record is missing",
            }
        return {"query_ok": True, "found": False, "submit": False}
    job_id = str(resolved["job_id"])
    if not status_ok or not isinstance(status, dict):
        return {"query_ok": False, "found": True, "job_id": job_id, "state": "UNKNOWN", "submit": False}
    state = str(status.get("state") or "UNKNOWN")
    recorded_exit = status.get("exit_code") not in (None, "")
    kind = judge_outcome(
        {
            "exit_code": status.get("exit_code"),
            "job_state": state,
            "verified": recorded_exit,
            "products_verified": True if recorded_exit else None,
            "business_ok": True,
        },
        {"state": state, "exit_code": status.get("exit_code"), "query_ok": True},
    )
    return {
        "query_ok": True,
        "found": True,
        "submit": False,
        "job_id": job_id,
        "state": state,
        "exit_code": status.get("exit_code"),
        "products_verified": kind == "SUCCEEDED",
        "business_ok": kind == "SUCCEEDED",
        "verified": kind == "SUCCEEDED",
        "source": resolved.get("source"),
    }


def _phases_left_running(prior_state: dict[str, Any] | None) -> set[tuple[str, str]]:
    """Phases still marked running in the autopilot execution record.

    This is the in-process phase record, not the workflow cursor at
    ``lifecycle/cursor.json``.
    """
    found: set[tuple[str, str]] = set()
    if not isinstance(prior_state, dict):
        return found
    record = prior_state.get("execution_record")
    if not isinstance(record, dict):
        return found
    for unit in record.get("units") or []:
        if not isinstance(unit, dict):
            continue
        unit_id = str(unit.get("unit_id") or "")
        for phase in unit.get("phases") or []:
            if isinstance(phase, dict) and phase.get("status") == "running":
                found.add((unit_id, str(phase.get("phase") or "")))
    return found


def _read_remote_journal(ex: Executor, cfg: Config, manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Read a remote journal without creating a task or submitting a job."""
    from .workflow_gate import JOURNAL_SCHEMA

    bodies: list[dict[str, Any]] = []
    root = str(getattr(cfg, "runs_root", "") or "").rstrip("/")
    if root:
        raw = ex.read_file(f"{root}/_setup/workflow_journal.json", max_bytes=None)
        if getattr(raw, "ok", False) and str(getattr(raw, "stdout", "") or "").strip():
            try:
                parsed = json.loads(raw.stdout)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("schema") == JOURNAL_SCHEMA:
                bodies.append(parsed)
    task_id = str(manifest.get("task_id") or "").strip()
    if task_id:
        try:
            from .task_plan import _manager, _read, _root

            manager = _manager(None)
            stored = _read(manager, _root(manager, task_id) / "lifecycle" / "remote_journal.json")
        except Exception:
            stored = None
        if isinstance(stored, dict) and stored.get("schema") == JOURNAL_SCHEMA:
            bodies.append(stored)
    if not bodies:
        return None
    merged = dict(bodies[0])
    attempts: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, Any]] = set()
    for body in bodies:
        for row in body.get("attempts") or []:
            if not isinstance(row, dict):
                continue
            marker = (row.get("operation_key"), row.get("job_id"), row.get("attempt_id"))
            if marker in seen:
                continue
            seen.add(marker)
            attempts.append(row)
    merged["attempts"] = attempts
    return merged


def _read_submitted_job(ex: Executor, run_dir: str) -> dict[str, Any] | None:
    """The job record ``submit_job`` writes. A product file is not a submission."""
    raw = ex.read_file(f"{run_dir}/job.json", max_bytes=None)
    if not getattr(raw, "ok", False) or not str(getattr(raw, "stdout", "") or "").strip():
        return None
    try:
        body = json.loads(raw.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or not str(body.get("job_id") or "").strip():
        return None
    return body


_IN_FLIGHT = frozenset({
    "RUNNING",
    "PENDING",
    "CONFIGURING",
    "COMPLETING",
    "SUSPENDED",
    "STOPPED",
    "REQUEUED",
    "RESIZING",
})


def _adopt_uncommitted_job(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    phase: str,
) -> dict[str, Any] | None:
    """Reuse a job already submitted for a phase whose completion was not saved.

    ``None`` means this phase has no submission record, so the phase runs.
    A footprints file is not a completed phase. Terminal success and failure
    use the same job status rules as ``wait_for_job``.
    """
    if phase != "caller":
        return None
    from .user_autopilot import _run_dir_name

    run_dir = _run_dir_name(cfg, str(manifest.get("out_name") or "run"))
    body = _read_submitted_job(ex, run_dir)
    if body is None:
        return None
    job_id = str(body["job_id"]).strip()
    status_fn = getattr(ex, "status", None)
    if not callable(status_fn):
        return {
            "ok": False,
            "incomplete": True,
            "submitted": True,
            "job_id": job_id,
            "run_dir": run_dir,
            "error": f"submitted job {job_id} could not be queried",
        }
    try:
        status = status_fn(job_id, run_dir=run_dir)
    except Exception as exc:
        return {
            "ok": False,
            "incomplete": True,
            "submitted": True,
            "job_id": job_id,
            "run_dir": run_dir,
            "error": f"submitted job {job_id} could not be queried: {exc}",
        }
    if not isinstance(status, dict):
        status = {}
    state = str(status.get("state") or "UNKNOWN")
    base = {
        "job_id": job_id,
        "run_dir": run_dir,
        "submitted": True,
        "adopted": True,
        "wait": status,
    }
    if _terminal_success(state, run_dir, ex, status):
        return {"ok": True, **base}
    if _terminal_failure(state, run_dir, ex, status):
        detail = str(status.get("detail") or status.get("error") or "").strip()
        return {"ok": False, **base, "error": detail or f"job ended in {state}"}
    if state in _IN_FLIGHT:
        return {
            "ok": False,
            "in_progress": True,
            **base,
            "error": f"job {job_id} is still {state}",
        }
    return {
        "ok": False,
        "incomplete": True,
        **base,
        "error": f"job {job_id} has no valid completion record ({state})",
    }


def _execution_stopped(
    state: dict[str, Any],
    state_path: str,
    log_path: str,
    message: str,
) -> dict[str, Any]:
    stopped = {
        **state,
        "ok": False,
        "error": message,
        "state_path": state_path,
        "log_path": log_path,
    }
    if _ARCHIVE_ERROR:
        stopped["record_archive"] = _ARCHIVE_ERROR[-1]
    return stopped


_CONFIRM_STOPS = frozenset({
    "task_required",
    "frozen_plan_required",
    "workflow_decision_required",
    "context_required",
    "managed_context_required",
})
_RESOLVE_STOPS = frozenset({
    "plan_revision_mismatch",
    "cursor_conflict",
    "journal_ledger_conflict",
    "UNKNOWN",
    "BLOCKED",
    "dependency_blocked",
    "dispatch_persist_failed",
    "attempt_open",
})


def _resolution_for(phase: str, reason: str) -> dict[str, Any]:
    """Say whether this failure has a remediation plan. Does not retry the phase."""
    try:
        from .remediation import build_remediation_plan
    except Exception as exc:
        return {"resolvable": False, "failure_reason": reason, "note": str(exc)}
    planned = build_remediation_plan(
        phase or "workflow",
        {"ok": False, "error": reason},
        setup_tools=[],
        plan_confirmed=True,
    )
    steps = []
    for step in planned.get("steps") or []:
        if isinstance(step, dict):
            steps.append(str(step.get("tool") or step.get("id") or step.get("action") or ""))
    return {
        "resolvable": bool(planned.get("eligible")),
        "category": planned.get("category"),
        "failure_reason": reason,
        "next": planned.get("next") or planned.get("blocked_reason") or "",
        "steps": [item for item in steps if item][:5],
    }


def _diagnose_stop(message: str, *, phase: str = "", detail: str = "") -> dict[str, Any]:
    """Classify a stop. A hold asks or explains. A phase failure keeps its reason."""
    text = str(message or "").strip()
    if text == "RUNNING":
        return {
            "kind": "running",
            "status": "running",
            "question": "This step is still running. Later steps have not started.",
        }
    if text in _CONFIRM_STOPS or "frozen_plan_required" in text or "context_required" in text:
        return {
            "kind": "confirm",
            "status": "needs_confirmation",
            "question": (
                "The run does not have a frozen plan or a task context yet. "
                "Confirm the plan and the task, then start again. This is not a failed run."
            ),
            "reason": text,
        }
    if (
        text in _RESOLVE_STOPS
        or text.startswith("execution state was not saved")
        or "already consumed" in text
        or "lease" in text.lower()
    ):
        questions = {
            "plan_revision_mismatch": "The manifest revision does not match the frozen plan. Rebuild the manifest from that revision. Do not open a second plan.",
            "cursor_conflict": "The task cursor was written by two callers. Read it again after the other writer finishes. Do not start another attempt.",
            "journal_ledger_conflict": "The attempt ledger disagrees with itself. Reconcile that ledger before another submit.",
            "UNKNOWN": "This attempt has no confirmed outcome. Query the existing job. Do not submit it again.",
            "BLOCKED": "This step is blocked on an input or a predecessor. Fix that input. Do not mark the task failed.",
            "dependency_blocked": "A predecessor has not succeeded or been skipped. Later steps wait for it.",
            "dispatch_persist_failed": "The dispatch record was not saved. Retry the save. Do not submit the job.",
            "attempt_open": "An attempt is already open for this step. Reconcile that attempt. Do not submit it again.",
        }
        if text.startswith("execution state was not saved"):
            question = "The execution state file was not replaced. The previous state is still the record. Retry the save."
        else:
            question = questions.get(text, f"Resolve {text} before continuing. Do not submit the step again.")
        if detail and detail not in question:
            question = f"{question} Detail: {detail}"
        return {
            "kind": "resolve",
            "status": "needs_resolution",
            "question": question,
            "reason": text,
            "resolvable": True,
            "phase": phase,
        }
    reason = detail or text or "the phase failed"
    resolution = _resolution_for(phase, reason)
    return {
        "kind": "failure",
        "status": "failed",
        "failure_reason": reason,
        "resolution": resolution,
        "question": f"Phase {phase or 'workflow'} failed: {reason}",
    }


def _stop_or_hold(
    state: dict[str, Any],
    state_path: str,
    log_path: str,
    message: str,
    *,
    phase: str = "",
    detail: str = "",
) -> dict[str, Any]:
    """Return a hold, a still-running step, or a failure that names its reason."""
    diagnosis = _diagnose_stop(message, phase=phase, detail=detail)
    kind = diagnosis["kind"]
    record = state.get("execution_record")
    if kind == "failure":
        state["ok"] = False
        state["failed"] = True
        state["status"] = "failed"
        state["failure_reason"] = diagnosis["failure_reason"]
        state["resolution"] = diagnosis["resolution"]
        state["error"] = diagnosis["failure_reason"]
        if isinstance(record, dict):
            record.setdefault("errors", []).append({
                "kind": "workflow",
                "message": diagnosis["failure_reason"],
                "phase": phase,
                "resolution": diagnosis["resolution"],
            })
        return _execution_stopped(state, state_path, log_path, diagnosis["failure_reason"])
    state["ok"] = True
    state["failed"] = False
    state["error"] = None
    state["status"] = diagnosis["status"]
    state["question"] = diagnosis["question"]
    state["message"] = diagnosis["question"]
    state["reason"] = diagnosis.get("reason") or message
    state["diagnosis"] = diagnosis
    state["needs_confirmation"] = kind == "confirm"
    state["needs_resolution"] = kind == "resolve"
    state["in_progress"] = kind == "running"
    if isinstance(record, dict):
        record["status"] = "running" if kind == "running" else diagnosis["status"]
    return {
        **state,
        "state_path": state_path,
        "log_path": log_path,
        **({"record_archive": _ARCHIVE_ERROR[-1]} if _ARCHIVE_ERROR else {}),
    }


def _load_resume_state(ex: Executor, state_path: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read a stored execution record. This is separate from ``restore_session``."""
    raw = ex.read_file(state_path, max_bytes=None)
    if not raw.ok or not (raw.stdout or "").strip():
        return None, "resume requested but the execution record could not be read"
    try:
        body = json.loads(raw.stdout)
    except json.JSONDecodeError:
        return None, "resume requested but the stored state is not valid JSON"
    if not isinstance(body, dict) or not isinstance(body.get("execution_record"), dict):
        return None, "resume requested but the stored state has no execution record"
    return body, None


def _plan_output_paths(plan: dict[str, Any]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for step in plan.get("steps") or []:
        for path in _output_paths(step):
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _probe_outputs(ex: Executor, paths: list[str]) -> tuple[dict[str, bool], str]:
    """Presence of preprocess outputs on the selected executor.

    SSH mode uses the executor probe. A transport failure is returned as text
    and is not treated as a missing file.
    """
    if not paths:
        return {}, ""
    if ex.cfg.mode == "ssh":
        probed = ex.probe_paths(paths)
        details = [
            item.detail for item in probed.values()
            if getattr(item, "state", "") == "transport_error"
        ]
        if details:
            return {}, str(details[0])
        return {path: item.state == "present" for path, item in probed.items()}, ""
    return dict(ex.paths_exist(paths)), ""


def _step_row(plan: dict[str, Any], step_id: Any) -> dict[str, Any] | None:
    for step in plan.get("steps") or []:
        if step.get("step_id") == step_id:
            return step
    return None


def run_preprocess_phase(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    *,
    user_inputs: dict[str, Any],
    log_path: str,
) -> dict[str, Any]:
    dataset = manifest.get("dataset")
    if not dataset:
        return {"ok": True, "skipped": True, "reason": "no dataset in manifest"}
    prep_name = manifest.get("prep_out_name") or f"prep_{dataset}"
    run_dir = f"{str(cfg.runs_root).rstrip('/')}/{prep_name}"
    from .server import _exec_exists_map  # local import: needs server helpers

    exists_map = _exec_exists_map(collect_probe_paths(cfg))
    plan, source = resolve_plan_for_run(
        cfg,
        dataset,
        prep_run_dir=run_dir,
        exists=exists_map,
        caller=manifest.get("caller"),
        replan=False,
        ex=ex,
        out_name=prep_name,
    )
    if source == "fresh":
        if not plan.get("ok", True):
            return {"ok": False, "error": "preprocess plan failed", "plan": plan}
        persist_preprocess_artifacts(ex, run_dir, plan, checkpoint_event="planned")

    poll = int(manifest.get("poll_interval_sec") or _DEFAULT_POLL_SEC)
    max_wait = int(manifest.get("max_wait_sec") or _DEFAULT_MAX_WAIT_HOURS * 3600)
    jobs: list[dict[str, Any]] = []

    while True:
        found, probe_error = _probe_outputs(ex, _plan_output_paths(plan))
        if probe_error:
            return {
                "ok": False,
                "error": probe_error,
                "jobs": jobs,
                "run_dir": run_dir,
            }
        exists_map.update(found)
        sync_step_statuses_from_disk(plan, exists_map)
        ex_summary = execution_summary(plan, prep_run_dir=run_dir)
        if ex_summary.get("prep_complete"):
            persist_preprocess_artifacts(ex, run_dir, plan, checkpoint_event="complete")
            return {"ok": True, "prep_complete": True, "jobs": jobs, "run_dir": run_dir}

        step = next_auto_step(plan)
        if not step:
            if ex_summary.get("next_step"):
                _append_log(ex, log_path, f"preprocess waiting for outputs: {ex_summary.get('next_step')}")
                time.sleep(poll)
                continue
            return {
                "ok": False,
                "error": "preprocess stalled — no eligible step",
                "execution": ex_summary,
                "jobs": jobs,
            }

        try:
            reg_stage, kwargs, artifacts = build_prep_submission(
                cfg, step, run_dir=run_dir, dataset=dataset,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "jobs": jobs}

        spec = build_prep_spec(cfg, reg_stage, **kwargs)
        _append_log(ex, log_path, f"preprocess submit step={step.get('step_id')} stage={step.get('stage')}")
        res = submit_prep_spec(
            cfg, ex, spec, run_dir, stage=reg_stage, submit=True,
            ensure_image=True, request_plan=plan, artifacts=artifacts,
        )
        jobs.append({"step": step, **res})
        if not res.get("ok"):
            return {"ok": False, "jobs": jobs, **res}

        job_id = res.get("job_id")
        mark_step_submitted(plan, int(step["step_id"]), job_id)
        persist_preprocess_artifacts(
            ex, run_dir, plan,
            checkpoint_event="submitted",
            checkpoint_step=step,
        )
        if job_id:
            waited = wait_for_job(
                ex, str(job_id), run_dir,
                poll_interval_sec=poll, max_wait_sec=max_wait,
            )
            jobs[-1]["wait"] = waited
            row = _step_row(plan, step.get("step_id"))
            if not waited.get("ok"):
                if row is not None:
                    row["status"] = "failed"
                return {"ok": False, "jobs": jobs, "wait": waited, "run_dir": run_dir}
            concrete = _output_paths(step)
            found, probe_error = _probe_outputs(ex, concrete)
            if probe_error:
                if row is not None:
                    row["status"] = "failed"
                return {
                    "ok": False,
                    "error": probe_error,
                    "jobs": jobs,
                    "run_dir": run_dir,
                }
            exists_map.update(found)
            if row is not None and concrete and not all(found.get(path) for path in concrete):
                row["status"] = "failed"
                return {
                    "ok": False,
                    "error": "preprocess job finished but its outputs are absent on the executor",
                    "jobs": jobs,
                    "run_dir": run_dir,
                }
            if row is not None and not concrete:
                row["status"] = "done"
        sync_step_statuses_from_disk(plan, exists_map)
        persist_preprocess_artifacts(ex, run_dir, plan)


def run_benchmark_phase(cfg: Config, ex: Executor, manifest: dict[str, Any], log_path: str) -> dict[str, Any]:
    from .server import _benchmark_on_resolved, _resolve_dataset

    dataset = manifest.get("dataset")
    caller = manifest.get("caller")
    if not dataset or not caller:
        return {"ok": True, "skipped": True, "reason": "benchmark needs dataset and caller"}

    ds = _resolve_dataset(dataset, fetch=False)
    if not ds.ok:
        fetch = _resolve_dataset(dataset, fetch=True)
        if not fetch.ok:
            failed = {"ok": False, "error": "dataset not ready", **fetch.as_dict()}
            failed["dataset_preparation"] = fetch.as_dict()
            return failed
        ds = fetch
    prepared = ds.as_dict()

    _append_log(ex, log_path, f"benchmark submit caller={caller} dataset={dataset}")
    res = _benchmark_on_resolved(
        caller=caller,
        ds=ds,
        dataset=dataset,
        out_name=manifest.get("out_name"),
        run_evaluate=bool(manifest.get("run_evaluate", True)),
        run_gwas=False,
        sumstats=None,
        gwas_n=None,
        trait_id=None,
        pip_bed=None,
        footprint_dir=None,
        submit=True,
        extra=None,
        ensure_image=True,
        confirm_workdir=True,
        skip_workdir_check=True,
        use_pipeline=manifest.get("use_pipeline"),
    )
    if not res.get("ok"):
        return {**res, "dataset_preparation": prepared}

    job_id = res.get("job_id")
    run_dir = res.get("run_dir") or res.get("meta_dir")
    if not job_id:
        return {**res, "ok": True, "note": "no job_id (preview only?)",
                "dataset_preparation": prepared}

    poll = int(manifest.get("poll_interval_sec") or _DEFAULT_POLL_SEC)
    max_wait = int(manifest.get("max_wait_sec") or _DEFAULT_MAX_WAIT_HOURS * 3600)
    waited = wait_for_job(
        ex, str(job_id), str(run_dir) if run_dir else None,
        poll_interval_sec=poll, max_wait_sec=max_wait,
    )
    return {**res, "wait": waited, "ok": bool(waited.get("ok")),
            "dataset_preparation": prepared}


def run_setup_phase(cfg: Config, ex: Executor, manifest: dict[str, Any], log_path: str) -> dict[str, Any]:
    if manifest.get("skip_setup"):
        return {"ok": True, "skipped": True}
    from .server import run_setup_environment

    _append_log(ex, log_path, "setup run_setup_environment")
    return run_setup_environment(
        confirm_setup=True,
        confirm_workdir=True,
        confirm_create_dirs=True,
        confirm_pull=True,
        confirm_download=True,
        skip_workdir_check=True,
        benchmark_dataset=manifest.get("dataset"),
    )


def _figure_inputs(cfg: Config, manifest: dict[str, Any], phase: str,
                   out: dict[str, Any]) -> dict[str, Any]:
    """Copy paths the phase result actually recorded.

    A conventional sibling such as ``{out_name}_evaluate`` or ``{out_name}_motif``
    is not invented. ``cfg`` is unused; the runs root is not a substitute for a
    path the phase returned.
    """
    del cfg, manifest
    inputs: dict[str, Any] = {}
    run_dir = str(out.get("run_dir") or "").strip()
    for job in out.get("jobs") or []:
        if not isinstance(job, dict):
            continue
        job_dir = str(job.get("run_dir") or "").strip()
        stage = str(job.get("stage") or job.get("out_name") or "")
        if job_dir and (stage in {"evaluate", "mpbs_peak"} or stage.endswith("_evaluate")):
            inputs["evaluate_run_dir"] = job_dir
        if phase == "caller" and job_dir and not run_dir:
            run_dir = job_dir
    if run_dir:
        inputs["run_dir"] = run_dir
        if phase in {"benchmark", "external_evaluate"}:
            inputs["evaluate_run_dir"] = run_dir
    for key in (
        "footprint_bed", "bed", "bam", "enrichment", "enrichment_table",
        "bindetect_results", "motif_dir", "motif_profile", "evaluate_run_dir",
        "group_beds", "caller_beds", "group_jaccard_matrix", "length_hist",
        "class_table", "specificity_table", "mds_coordinates",
    ):
        value = out.get(key)
        if isinstance(value, str) and value.strip():
            inputs[key] = value.strip()
        elif isinstance(value, (list, tuple)) and any(str(item).strip() for item in value):
            inputs[key] = [str(item).strip() for item in value if str(item).strip()]
    count = out.get("n_groups")
    if isinstance(count, int) and count > 0:
        inputs["n_groups"] = count
    outputs = out.get("outputs") if isinstance(out.get("outputs"), dict) else {}
    for key, value in outputs.items():
        if isinstance(value, str) and value.strip():
            inputs[str(key)] = value.strip()
    return inputs


def _figure_log(delivery: dict[str, Any]) -> str:
    calls = [row["tool"] for row in delivery.get("calls") or [] if row.get("called")]
    return (
        "figures "
        f"calls={','.join(calls) or '-'} "
        f"generated={','.join(delivery.get('generated') or []) or '-'} "
        f"reused={','.join(delivery.get('reused') or []) or '-'} "
        f"failed={','.join(delivery.get('failed') or []) or '-'} "
        f"pending={','.join(delivery.get('pending') or []) or '-'}"
    )


def _settle_phase_figures(cfg: Config, manifest: dict[str, Any], phase: str,
                          out: dict[str, Any]) -> dict[str, Any]:
    """Draw figures that this phase made ready. Drawing never changes the phase result."""
    from .figure_plan import bind_figure_execution_context, settle_figures

    previous = manifest.get("figure_delivery") if isinstance(manifest.get("figure_delivery"), dict) else None
    try:
        # Restore Executor / runs_root from the task execution record + registry.
        # Do not let execution_session.local.json alone redefine the task host.
        bound_cfg, bound_executor, bind_error = bind_figure_execution_context(cfg, manifest)
        return settle_figures(
            manifest,
            phase,
            bool(out.get("ok")),
            run_planned_figure,
            previous,
            _figure_inputs(cfg, manifest, phase, out),
            executor=None if bind_error else bound_executor,
            cfg=None if bind_error else bound_cfg,
        )
    except Exception as exc:
        return {
            "ok": True,
            "draws": False,
            "analysis_ok": True,
            "phase": phase,
            "phase_ok": bool(out.get("ok")),
            "execution_error": str(exc),
            "figures": list((previous or {}).get("figures") or []),
            "calls": [],
        }


def _publish_run_report(ex: Executor, manifest: dict[str, Any], state: dict[str, Any]) -> None:
    """Publish the execution record. A report error stays off the workflow result."""
    try:
        from .execution_record import publish_execution_report, record_for_publish

        session = str(manifest.get("session_dir") or "")
        if not session:
            return
        record = record_for_publish(manifest, state)
        published = publish_execution_report(record, session, writer=ex.write_file)
        if published.get("ok"):
            state["run_report"] = published["report_paths"]["markdown"]
            state.pop("run_report_error", None)
        else:
            state["run_report_error"] = published.get("error") or "report write failed"
    except Exception as exc:
        state["run_report_error"] = str(exc)


def run_planned_figure(tool: str, request: dict[str, Any]) -> dict[str, Any]:
    """Call one existing figure tool inline. This does not submit a Slurm job.

    Paper-figure scripts stay out of the workflow so a user run cannot redraw
    Figure 4, Figure 5, or a supplementary page.
    """
    if tool in {"plot_gwas_enrichment", "plot_method_overview", "plot_accuracy_robustness_scalability"}:
        return {"ok": False, "error": "paper figure scripts are not called by the workflow"}
    from .server import (
        plot_benchmark,
        plot_data,
        plot_interval_jaccard,
        plot_length_ridges,
        summarize_run,
    )

    if tool == "summarize_run":
        kwargs: dict[str, Any] = {"run_dir": request["run_dir"]}
        for key in (
            "motif_dir", "footprint_dir", "enrichment", "bed", "bam",
            "motif_footprint_contrast_tsv", "motif_db", "outdir",
        ):
            if request.get(key):
                kwargs[key] = request[key]
        return summarize_run(**kwargs)
    if tool == "plot_benchmark":
        from .figure_artifacts import draw_evaluate_figures, driver_route

        route = driver_route(tool, str(request.get("figure_host") or ""))
        outdir = str(request.get("outdir") or "").strip() or None
        if route == "local_process":
            return draw_evaluate_figures(list(request.get("run_dirs") or []), outdir=outdir)
        if route != "remote_executor":
            return {"ok": False, "error": "figure execution host is not configured", "figures": []}
        result = plot_benchmark(
            run_dirs=list(request.get("run_dirs") or []),
            outdir=str(request.get("outdir") or "") or None,
        )
        if isinstance(result, dict) and result.get("ok") and not result.get("figures"):
            plots = result.get("plots") if isinstance(result.get("plots"), dict) else {}
            result = dict(result)
            result["figures"] = [str(item) for item in plots.get("figures") or [] if item]
        return result
    if tool == "plot_data":
        return plot_data(
            input=str(request.get("input") or ""),
            out_name=str(request.get("out_name") or "figures"),
            kind=str(request.get("kind") or "auto"),
            mask_diagonal=bool(request.get("mask_diagonal")),
            vmax_percentile=request.get("vmax_percentile"),
            outdir=str(request.get("outdir") or "") or None,
        )
    if tool == "plot_length_ridges":
        return plot_length_ridges(
            hist=request.get("hist"),
            outdir=str(request.get("outdir") or "") or None,
        )
    if tool == "plot_interval_jaccard":
        return plot_interval_jaccard(
            matrices=list(request.get("matrices") or []),
            classes=request.get("classes"),
            outdir=str(request.get("outdir") or "") or None,
        )
    if tool in {"plot_upset", "plot_lineage_composition"}:
        return _draw_set_figure(tool, request)
    return {"ok": False, "error": f"no workflow runner for {tool}"}


def _draw_set_figure(tool: str, request: dict[str, Any]) -> dict[str, Any]:
    """Run set_figures.py in biotools. This process does not import it."""
    from .server import run_set_figure

    kind = "upset" if tool == "plot_upset" else "lineage"
    specs = request.get("beds") if kind == "upset" else request.get("annotations")
    outdir = str(request.get("outdir") or "")
    if not outdir:
        return {"ok": False, "error": "output directory is not recorded"}
    return run_set_figure(
        kind,
        str(specs or ""),
        outdir,
        mode=str(request.get("mode") or "fraction"),
    )


_SHARED_STOP_PHASES = frozenset({"setup", "preprocess", "benchmark"})
_UNIT_LOCAL_PHASES = frozenset({"prep_chain", "caller", "downstream", "external_evaluate"})


def _independent_bmmc_units(manifest: dict[str, Any]) -> bool:
    """Frozen plans use their stored units. Legacy plans still read preparation."""
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if plan.get("frozen") or workflow.get("frozen") is True:
        units = [unit for unit in (plan.get("units") or []) if isinstance(unit, dict) and unit.get("unit_id")]
        return bool(plan.get("units_independent")) and len(units) >= 2
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    if str(prepared.get("aggregation_mode") or "") != "by-celltype":
        return False
    units = [unit for unit in (prepared.get("units") or []) if isinstance(unit, dict)]
    return len(units) >= 2


def _skip_later_phases(unit: dict[str, Any], failed_phase: str, reason: str) -> None:
    seen = False
    for phase in unit.get("phases") or []:
        if not isinstance(phase, dict):
            continue
        if phase.get("phase") == failed_phase:
            seen = True
            continue
        if not seen or phase.get("status") in {"complete", "failed", "error"}:
            continue
        phase["status"] = "skipped"
        phase["error"] = reason


def run_autopilot_from_manifest(manifest_path: str) -> dict[str, Any]:
    cfg = load_config()
    ex = Executor(cfg.execution)
    raw = ex.read_file(manifest_path, max_bytes=None)
    if not raw.ok or not (raw.stdout or "").strip():
        return {"ok": False, "error": f"cannot read manifest: {manifest_path}"}
    manifest = json.loads(raw.stdout)
    log_path = str(manifest.get("log_path") or f"{manifest.get('session_dir')}/autopilot.log")
    state_path = str(manifest.get("state_path") or f"{manifest.get('session_dir')}/autopilot_state.json")

    from .user_autopilot import (
        restore_session,
        run_caller_phase,
        run_downstream_phase,
        run_external_evaluate_phase,
        run_ledger_step,
        run_prep_chain_phase,
    )

    from .execution_record import (
        assign_unit_delivery,
        begin_execution,
        close_unit,
        commit_phase,
        fail_open_phase,
        finish_execution,
        open_phase,
        open_unit,
        remember_executor,
        resume_recorded_units,
        skip_following_units,
        skip_unit,
    )
    from .execution_units import materialize_unit, resolve_execution_units

    restore_session(manifest)
    plan = manifest.get("request_plan") or {}
    specs, unit_error = resolve_execution_units(manifest)
    if unit_error:
        return {"ok": False, "error": unit_error}
    phase_names = list(manifest.get("phases") or ["setup", "preprocess", "benchmark"])
    if manifest.get("frozen_plan_revision") and manifest.get("task_id"):
        from .task_plan import phases_for_execution

        ordered = phases_for_execution(manifest)
        if ordered:
            phase_names = ordered
    resumed = False
    prior_state: dict[str, Any] | None = None
    from .context_manager import bound_task_id

    bound = bound_task_id()
    recorded_task = str(manifest.get("task_id") or "")
    if bound and recorded_task and bound != recorded_task:
        return {
            "ok": False,
            "error": "task_mismatch",
            "detail": "the active task does not own this execution",
        }
    frozen_task = bool(manifest.get("frozen_plan_revision") and manifest.get("task_id"))
    if manifest.get("resume") is True and not frozen_task:
        prior_state, load_error = _load_resume_state(ex, state_path)
        if load_error:
            return {"ok": False, "error": load_error}
        record, resume_error = resume_recorded_units(manifest, prior_state, specs)
        if resume_error or record is None:
            return {"ok": False, "error": resume_error or "resume failed"}
        stored_task = str(record.get("task_id") or "")
        if bound and stored_task and bound != stored_task:
            return {
                "ok": False,
                "error": "task_mismatch",
                "detail": "the running execution belongs to another task",
            }
        run_mono = None
        resumed = True
        interrupted_phases = _phases_left_running(prior_state)
        interrupted_jobs = _running_phase_jobs(prior_state)
    else:
        if bound and not recorded_task:
            manifest = {**manifest, "task_id": bound}
            from .context_manager import bound_resolution

            resolved = bound_resolution() or {}
            if resolved.get("context_handle"):
                manifest = {**manifest, "context_id": resolved["context_handle"]}
        record, run_mono = begin_execution(
            manifest, state_path=state_path, log_path=log_path,
            units=specs, phases=phase_names,
        )
        remember_executor(record, ex)
        interrupted_phases = set()
        interrupted_jobs = {}
    from .task_archive import bind_execution_archive, reset_execution_archive

    archive_token = bind_execution_archive(record)
    try:
        state: dict[str, Any] = {
            "started_at": record["started_at"],
            "manifest_path": manifest_path,
            "phases": phase_names,
            "phase_results": {},
            "ok": False,
            "state_path": state_path,
            "log_path": log_path,
            "execution_record": record,
        }
        if resumed and isinstance(prior_state, dict):
            if isinstance(prior_state.get("phase_results"), dict):
                state["phase_results"] = prior_state["phase_results"]
            if isinstance(prior_state.get("unit_results"), dict):
                state["unit_results"] = copy.deepcopy(prior_state["unit_results"])
        saved_state: dict[str, Any] | None = None
        saved = _write_state(ex, state_path, state)
        if not getattr(saved, "ok", False):
            message = _state_write_error(saved)
            _discard_unpersisted(state, saved_state, message)
            return _stop_or_hold(state, state_path, log_path, message)
        saved_state = copy.deepcopy(state)
        _append_log(ex, log_path, "autopilot started")
        active = {"manifest": manifest}

        def _phase_runner(phase_name: str) -> dict[str, Any]:
            target = active["manifest"]
            if phase_name == "setup":
                return run_setup_phase(cfg, ex, target, log_path)
            if phase_name == "preprocess":
                return run_preprocess_phase(
                    cfg, ex, target, user_inputs=plan, log_path=log_path,
                )
            if phase_name == "prep_chain":
                result = run_prep_chain_phase(
                    cfg, ex, target, log_path,
                    append_log=_append_log, wait_for_job=wait_for_job,
                )
                if result.get("workflow_state"):
                    target["workflow_state"] = result["workflow_state"]
                return result
            if phase_name == "caller":
                return run_caller_phase(
                    cfg, ex, target, log_path,
                    append_log=_append_log, wait_for_job=wait_for_job,
                )
            if phase_name == "downstream":
                return run_downstream_phase(
                    cfg, ex, target, log_path,
                    append_log=_append_log, wait_for_job=wait_for_job,
                )
            if phase_name == "external_evaluate":
                return run_external_evaluate_phase(
                    cfg, ex, target, log_path,
                    append_log=_append_log, wait_for_job=wait_for_job,
                )
            if phase_name == "benchmark":
                return run_benchmark_phase(cfg, ex, target, log_path)
            if phase_name == "figures":
                delivery = _settle_phase_figures(cfg, target, phase_name, {"ok": True})
                calls = list(delivery.get("calls") or [])
                if not calls and not delivery.get("draws"):
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "no figure was scheduled for this frozen plan",
                    }
                failed = [item for item in calls if isinstance(item, dict) and item.get("ok") is False]
                return {
                    "ok": not failed,
                    "exit_code": 0 if not failed else 1,
                    "products_verified": not failed,
                    "verified": True,
                    "figures": delivery.get("figures"),
                    "calls": calls,
                    "error": None if not failed else "figure call failed",
                }
            if phase_name == "report":
                published: dict[str, Any] = {}
                _publish_run_report(ex, target, published)
                path = published.get("run_report")
                if path:
                    return {
                        "ok": True,
                        "exit_code": 0,
                        "products_verified": True,
                        "verified": True,
                        "report": path,
                    }
                return {
                    "ok": False,
                    "exit_code": 1,
                    "products_verified": False,
                    "verified": True,
                    "error": published.get("run_report_error") or "report was not written",
                }
            if phase_name in {
                "prep_chain", "caller", "downstream", "external_evaluate",
                "motif", "evaluate", "genetic",
            }:
                return run_ledger_step(
                    phase_name, cfg, ex, target, log_path,
                    append_log=_append_log, wait_for_job=wait_for_job,
                )
            return {"ok": False, "error": f"unknown phase {phase_name!r}", "exit_code": 1}

        open_name: str | None = None
        open_mono: float | None = None
        open_unit_id: str | None = None
        unit_mono: float | None = None
        isolate_units = _independent_bmmc_units(manifest)
        if isolate_units:
            record["unit_failure_policy"] = "isolate_independent_units"
        first_failed_phase: str | None = None
        remote_journal = _read_remote_journal(ex, cfg, manifest)
        try:
            for spec in specs:
                unit_id = str(spec["unit_id"])
                unit = next(row for row in record["units"] if row.get("unit_id") == unit_id)
                if unit.get("status") == "complete":
                    continue
                active["manifest"] = materialize_unit(manifest, spec)
                recorded_delivery = unit.get("figure_delivery")
                if isinstance(recorded_delivery, dict):
                    active["manifest"]["figure_delivery"] = copy.deepcopy(recorded_delivery)
                unit_mono = open_unit(record, unit_id)
                open_unit_id = unit_id
                _append_log(ex, log_path, f"unit {unit_id} start")
                unit_failed = False
                for phase in phase_names:
                    phase_row = next(
                        (row for row in unit["phases"] if row.get("phase") == phase),
                        None,
                    )
                    if phase_row is not None and phase_row.get("status") in {"complete", "skipped"}:
                        continue
                    _append_log(ex, log_path, f"phase {phase} start")
                    open_mono = open_phase(record, phase, unit_id)
                    open_name = phase
                    saved = _write_state(ex, state_path, state)
                    if not getattr(saved, "ok", False):
                        message = _state_write_error(saved)
                        _discard_unpersisted(state, saved_state, message)
                        open_name = None
                        return _stop_or_hold(state, state_path, log_path, message)
                    saved_state = copy.deepcopy(state)
                    try:
                        from .execution_entry import execution_authority

                        authority = execution_authority(manifest)
                        if authority != "frozen":
                            message = "frozen_plan_required"
                            state["ok"] = False
                            state["error"] = message
                            state["executes"] = False
                            state["lifecycle"] = authority
                            state["plan_authority"] = "task_ledger" if authority == "BLOCKED" else "LEGACY"
                            return _stop_or_hold(state, state_path, log_path, message)
                        from .task_plan import drive_frozen_phase

                        def _probe_attempt(attempt: dict[str, Any]) -> dict[str, Any]:
                            from .user_autopilot import _run_dir_name

                            run_dir = _run_dir_name(cfg, str(active["manifest"].get("out_name") or "run"))
                            job_file = _read_submitted_job(ex, run_dir)
                            status_fn = getattr(ex, "status", None)
                            preview = probe_interrupted_phase(
                                attempt,
                                journal=remote_journal,
                                execution_job_id=interrupted_jobs.get((unit_id, phase)),
                                job_file=job_file,
                                status=None,
                                status_ok=True,
                                interrupted=(unit_id, phase) in interrupted_phases,
                            )
                            if not preview.get("found"):
                                return preview
                            job_id = str(preview.get("job_id") or "")
                            if not callable(status_fn):
                                return {"query_ok": False, "found": True, "job_id": job_id, "state": "UNKNOWN", "submit": False}
                            status = status_fn(job_id)
                            return probe_interrupted_phase(
                                attempt,
                                journal=remote_journal,
                                execution_job_id=interrupted_jobs.get((unit_id, phase)),
                                job_file=job_file,
                                status=status if isinstance(status, dict) else None,
                                status_ok=isinstance(status, dict),
                                interrupted=(unit_id, phase) in interrupted_phases,
                            )

                        driven = drive_frozen_phase(
                            active["manifest"],
                            phase,
                            unit_id,
                            run=lambda: _phase_runner(phase),
                            probe=_probe_attempt,
                        )
                        if driven.get("stop"):
                            message = str(driven.get("error") or "UNKNOWN")
                            outcome = driven.get("result") if isinstance(driven.get("result"), dict) else {}
                            detail = str(
                                outcome.get("error")
                                or outcome.get("reason")
                                or driven.get("reason")
                                or ""
                            )
                            local_failure = (
                                isolate_units
                                and phase in _UNIT_LOCAL_PHASES
                                and phase not in _SHARED_STOP_PHASES
                                and message == "FAILED"
                            )
                            if not local_failure:
                                return _stop_or_hold(
                                    state, state_path, log_path, message, phase=phase, detail=detail,
                                )
                            failure_reason = detail or message
                            out = {
                                **outcome,
                                "ok": False,
                                "failed": True,
                                "error": failure_reason,
                                "failure_reason": failure_reason,
                                "resolution": _resolution_for(phase, failure_reason),
                                "exit_code": outcome.get("exit_code", 1),
                            }
                        else:
                            out = driven["result"]
                        if not out.get("ok") and manifest.get("auto_remediate_probe"):
                            from .autopilot_remediate import remediate_autopilot_failure

                            sess = str(manifest.get("session_dir") or "")
                            remed = remediate_autopilot_failure(
                                phase,
                                out,
                                active["manifest"],
                                log_append=lambda msg: _append_log(ex, log_path, msg),
                                audit_path=f"{sess}/remediation_audit.jsonl" if sess else None,
                            )
                            if len(specs) == 1:
                                state.setdefault("remediation", {})[phase] = remed
                            else:
                                state.setdefault("remediation", {}).setdefault(unit_id, {})[phase] = remed
                            if remed.get("retry"):
                                _append_log(ex, log_path, f"phase {phase} retry after probe remediation")
                                retried = drive_frozen_phase(
                                    active["manifest"],
                                    phase,
                                    unit_id,
                                    run=lambda: _phase_runner(phase),
                                    probe=_probe_attempt,
                                )
                                if retried.get("stop"):
                                    message = str(retried.get("error") or "UNKNOWN")
                                    retried_result = retried.get("result") if isinstance(retried.get("result"), dict) else {}
                                    return _stop_or_hold(
                                        state,
                                        state_path,
                                        log_path,
                                        message,
                                        phase=phase,
                                        detail=str(
                                            retried_result.get("error")
                                            or retried_result.get("reason")
                                            or retried.get("reason")
                                            or ""
                                        ),
                                    )
                                out = retried["result"]
                            if remed and not remed.get("skipped"):
                                out = {**out, "remediation": remed}
                    except Exception as exc:
                        fail_open_phase(record, open_name, str(exc), open_mono, unit_id)
                        open_name = None
                        from .workflow_gate import normalize_execution_result

                        local_failure = isolate_units and phase in _UNIT_LOCAL_PHASES and phase not in _SHARED_STOP_PHASES
                        if not local_failure:
                            raise
                        out = normalize_execution_result(exc=exc)
                    commit_phase(state, phase, out, open_mono, unit_id=unit_id)
                    open_name = None
                    delivery = _settle_phase_figures(cfg, active["manifest"], phase, out)
                    assign_unit_delivery(state, active["manifest"], unit_id, delivery)
                    _append_log(ex, log_path, _figure_log(delivery))
                    saved = _write_state(ex, state_path, state)
                    if not getattr(saved, "ok", False):
                        message = _state_write_error(saved)
                        _discard_unpersisted(state, saved_state, message)
                        return _stop_or_hold(state, state_path, log_path, message)
                    saved_state = copy.deepcopy(state)
                    if not out.get("ok"):
                        reason = str(out.get("error") or f"phase {phase} failed")
                        held = reason == "UNKNOWN"
                        close_unit(record, unit_id, unit_mono, status="unknown" if held else "failed", error=reason)
                        _skip_later_phases(
                            unit, phase, f"skipped because {unit_id} {phase} failed",
                        )
                        open_unit_id = None
                        local = isolate_units and phase in _UNIT_LOCAL_PHASES and phase not in _SHARED_STOP_PHASES
                        if local:
                            if first_failed_phase is None:
                                first_failed_phase = phase
                            unit_failed = True
                            _append_log(ex, log_path, f"phase {phase} failed; other units continue")
                            break
                        skip_following_units(
                            record, unit_id, f"skipped because unit {unit_id} failed",
                        )
                        finish_execution(
                            state, ok=False, run_mono=run_mono, failed_phase=phase,
                            resumed=resumed,
                        )
                        _publish_run_report(ex, manifest, state)
                        saved = _write_state(ex, state_path, state)
                        if not getattr(saved, "ok", False):
                            message = _state_write_error(saved)
                            _discard_unpersisted(state, saved_state, message)
                            return _stop_or_hold(state, state_path, log_path, message)
                        saved_state = copy.deepcopy(state)
                        _append_log(ex, log_path, f"phase {phase} failed")
                        resolution = out.get("resolution") if isinstance(out, dict) else None
                        if not isinstance(resolution, dict):
                            resolution = _resolution_for(phase, reason)
                        return {
                            "ok": False,
                            "failed": True,
                            "status": "failed",
                            "failure_reason": reason,
                            "resolution": resolution,
                            "state_path": state_path,
                            "log_path": log_path,
                            **state,
                            **({"record_archive": _ARCHIVE_ERROR[-1]} if _ARCHIVE_ERROR else {}),
                        }
                    _append_log(ex, log_path, f"phase {phase} done")
                if unit_failed:
                    continue
                close_unit(record, unit_id, unit_mono, status="complete")
                open_unit_id = None

            any_failed = any(
                isinstance(unit, dict) and unit.get("status") in {"failed", "error"}
                for unit in record.get("units") or []
            )
            finish_execution(
                state, ok=not any_failed, run_mono=run_mono,
                failed_phase=first_failed_phase, resumed=resumed,
            )
            _publish_run_report(ex, manifest, state)
            saved = _write_state(ex, state_path, state)
            if not getattr(saved, "ok", False):
                message = _state_write_error(saved)
                _discard_unpersisted(state, saved_state, message)
                return _stop_or_hold(state, state_path, log_path, message)
            saved_state = copy.deepcopy(state)
            _append_log(
                ex, log_path,
                "autopilot finished ok" if not any_failed else "autopilot finished with failed units",
            )
            result = {"ok": not any_failed, "state_path": state_path, "log_path": log_path, **state}
            if _ARCHIVE_ERROR:
                result["record_archive"] = _ARCHIVE_ERROR[-1]
            return result
        except Exception as exc:  # pragma: no cover
            if open_name is not None:
                fail_open_phase(record, open_name, str(exc), open_mono, open_unit_id)
            if open_unit_id is not None:
                close_unit(record, open_unit_id, unit_mono, status="error", error=str(exc))
                skip_following_units(
                    record, open_unit_id, f"skipped because unit {open_unit_id} failed",
                )
            else:
                for spec in specs:
                    pending = str(spec["unit_id"])
                    row = next(item for item in record["units"] if item.get("unit_id") == pending)
                    if row.get("status") == "not_recorded":
                        skip_unit(record, pending, "skipped because the workflow stopped before this unit")
            finish_execution(
                state, ok=False, run_mono=run_mono, error=str(exc),
                workflow_error=True, resumed=resumed,
            )
            _publish_run_report(ex, manifest, state)
            saved = _write_state(ex, state_path, state)
            if not getattr(saved, "ok", False):
                message = _state_write_error(saved)
                _discard_unpersisted(state, saved_state, message)
                state["error"] = f"{exc}; {message}"
            _append_log(ex, log_path, f"autopilot exception: {exc}")
            result = {"ok": False, "state_path": state_path, "log_path": log_path, **state}
            if _ARCHIVE_ERROR:
                result["record_archive"] = _ARCHIVE_ERROR[-1]
            return result
    finally:
        reset_execution_archive(archive_token)
        _ARCHIVE_ERROR.clear()


def start_autopilot(cfg: Config, manifest: dict[str, Any], *, submit: bool = True) -> dict[str, Any]:
    """Write the manifest and run the phase loop in this process.

    Scientific jobs still go through the selected executor. This does not start
    a remote Footprint interpreter or import ``mcp_footprint`` on that host.
    A bound task freezes the shared plan first. A missing context, a missing
    task, or a missing frozen plan returns without starting the phase loop.
    """
    from .task_plan import enter_formal_workflow

    bound = enter_formal_workflow(manifest)
    if submit and not bound.get("ok"):
        reason = str(bound.get("error") or "frozen_plan_required")
        return {
            "ok": True,
            "failed": False,
            "executed": False,
            "submitted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "reason": reason,
            "question": "The run has no frozen plan or no task context. Confirm the plan and the task, then start again.",
            "task_id": manifest.get("task_id"),
            "context_handle": bound.get("context_handle") or manifest.get("context_id"),
            "validation": bound.get("validation"),
        }
    if submit and not manifest.get("frozen_plan_revision"):
        return {
            "ok": True,
            "failed": False,
            "executed": False,
            "submitted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "reason": "frozen_plan_required",
            "question": "The run has no frozen plan revision. Confirm the plan, then start again.",
            "task_id": manifest.get("task_id"),
        }
    if not bound.get("ok"):
        manifest["lifecycle"] = {
            "status": "BLOCKED",
            "authority": None,
            "executes_on_ledger": False,
            "reason": bound.get("error") or "frozen_plan_required",
        }
    ex = Executor(cfg.execution)
    sess = str(manifest["session_dir"])
    manifest_path = f"{sess}/manifest.json"
    made = ex.mkdirs(sess)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout}
    w = ex.write_file(manifest_path, json.dumps(manifest, indent=2) + "\n")
    if not w.ok:
        return {"ok": False, "error": w.stderr or w.stdout}
    ex.chmod_group(sess)

    from .pipeline_readiness import assess_supervisor_execution, pipeline_submission_block
    from .request_plan import current_request_plan

    plan = current_request_plan() or {}
    req = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else plan
    genome_status = req.get("genome_status")
    genome_confirmed = genome_status == "confirmed"
    readiness = assess_supervisor_execution(
        cfg, ex, manifest, genome_confirmed=genome_confirmed, submit_intent=submit,
    )
    preview = {
        "plan_ready": readiness.get("plan_ready"),
        "execution_ready": readiness.get("execution_ready"),
        "execution_completed": False,
        "missing": readiness.get("missing"),
        "execution_probe": readiness.get("execution_probe") or {},
        "backend": readiness.get("backend"),
        "orchestrator": "local",
    }

    if not submit:
        ready = bool(readiness.get("plan_ready")) and bool(readiness.get("execution_ready"))
        body = {
            "ok": ready,
            "preview": True,
            "submitted": False,
            "orchestrator": "local",
            "manifest_path": manifest_path,
            "session_dir": sess,
            **preview,
        }
        if not ready:
            missing = [str(item) for item in (readiness.get("missing") or [])]
            listed = ", ".join(missing) or "workflow is not ready"
            body["ok"] = True
            body["failed"] = False
            body["needs_confirmation"] = True
            body["status"] = "needs_confirmation"
            body["reason"] = "readiness_incomplete"
            body["question"] = f"The run is not ready. Confirm or supply: {listed}."
        return body

    block = pipeline_submission_block(readiness)
    if block:
        missing = [str(item) for item in (block.get("missing") or [])]
        listed = ", ".join(missing) or str(block.get("error") or "readiness is incomplete")
        return {
            "ok": True,
            "failed": False,
            "executed": False,
            "submitted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "reason": "readiness_incomplete",
            "question": f"The run is not ready. Confirm or supply: {listed}.",
            "missing": missing,
            "orchestrator": "local",
            "manifest_path": manifest_path,
            "session_dir": sess,
            **preview,
        }

    result = run_autopilot_from_manifest(manifest_path)
    if isinstance(result, dict):
        result.setdefault("orchestrator", "local")
        result.setdefault("submitted", False)
        result.setdefault("manifest_path", manifest_path)
    return result


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a Footprint Autopilot manifest in this process")
    sub = parser.add_subparsers(dest="cmd")
    run_p = sub.add_parser("run", help="Run the phase loop in this process")
    run_p.add_argument("--manifest", required=True, help="Path to manifest.json")
    args = parser.parse_args(argv)
    if args.cmd != "run":
        parser.print_help()
        return 2
    out = run_autopilot_from_manifest(args.manifest)
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
