"""Close the Footprint → execution → task archive loop without a remote hop.

Mock and dry-run entries live here so tests can exercise success, failure,
timeout, and cancel mapping without SSH or Slurm. Real job files still come
from ``job_provenance.record_job_provenance``.
"""

from __future__ import annotations

import uuid
from typing import Any

from .context_store import utc_now

_STATUS_ALIASES = {
    "success": "complete",
    "ok": "complete",
    "completed": "complete",
    "complete": "complete",
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "timeout": "timeout",
    "timed_out": "timeout",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "interrupted": "cancelled",
    "interrupt": "cancelled",
    "dry_run": "dry_run",
    "preview": "dry_run",
}

_TERMINAL = frozenset({"complete", "failed", "timeout", "cancelled"})
_SUCCESS = frozenset({"complete"})


def normalize_execution_status(
    status: str | None = None,
    *,
    result: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> str:
    """Map caller language onto the archived execution statuses."""
    if dry_run or (isinstance(result, dict) and result.get("dry_run")):
        return "dry_run"
    if isinstance(result, dict):
        if result.get("timeout") or result.get("timed_out"):
            return "timeout"
        if result.get("cancelled") or result.get("canceled") or result.get("interrupted"):
            return "cancelled"
        if result.get("ok") is False:
            return "failed"
        if result.get("ok") is True and not result.get("dry_run"):
            text = str(status or result.get("status") or "complete").strip().lower()
            return _STATUS_ALIASES.get(text, "complete")
    text = str(status or "").strip().lower()
    return _STATUS_ALIASES.get(text, "failed" if text else "not_recorded")


def record_execution_result(
    *,
    task_id: str,
    run_id: str | None = None,
    execution_id: str | None = None,
    executor_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    result: dict[str, Any] | None = None,
    dry_run: bool = False,
    diagnostic: str | None = None,
    client_request_id: str | None = None,
    mock: bool = False,
    runs_root: str | None = None,
) -> dict[str, Any]:
    """Write one terminal execution result onto the named task/run.

    Dry-run previews are indexed as ``dry_run`` and never as ``complete``.
    Repeating the same ``client_request_id`` returns the prior write.
    Failures and timeouts keep ``diagnostic``. Other tasks are untouched.
    """
    from .context_manager import default_manager, require_task_id
    from .job_provenance import record_job_provenance
    from .task_archive import append_paired_execution_event, note_job

    try:
        safe_task = require_task_id(task_id)
    except Exception as exc:
        return {"ok": False, "error": "task_invalid", "detail": str(exc)}

    mapped = normalize_execution_status(status, result=result, dry_run=dry_run)
    if mapped == "dry_run":
        return {
            "ok": True,
            "recorded": False,
            "dry_run": True,
            "status": "dry_run",
            "task_id": safe_task,
            "run_id": run_id,
            "execution_id": execution_id,
            "executor_id": executor_id,
            "detail": "Dry-run previews are not recorded as execution success.",
        }
    if mapped not in _TERMINAL:
        return {
            "ok": False,
            "error": "status_invalid",
            "detail": mapped,
            "task_id": safe_task,
        }

    manager = default_manager()
    lock = manager.store.lock()
    try:
        manager.store.ensure()
        task_path = manager.store.directory / "tasks" / safe_task / "task.json"
        if not task_path.is_file():
            return {"ok": False, "error": "task_not_found", "detail": safe_task}
        task = manager.store.read_json(task_path)
        chosen_run = str(run_id or task.get("last_run_id") or "").strip()
        if not chosen_run:
            return {
                "ok": False,
                "error": "run_required",
                "detail": "record_execution_result needs run_id or a task last_run_id",
                "task_id": safe_task,
            }
        run_path = manager.store.directory / "tasks" / safe_task / "runs" / chosen_run / "run.json"
        if not run_path.is_file():
            return {
                "ok": False,
                "error": "run_not_found",
                "detail": chosen_run,
                "task_id": safe_task,
            }
        run_body = manager.store.read_json(run_path)
        if run_body.get("task_id") not in {None, safe_task}:
            return {
                "ok": False,
                "error": "task_run_mismatch",
                "detail": "run.json task_id does not match the requested task",
                "task_id": safe_task,
                "run_id": chosen_run,
            }

        request_key = str(client_request_id or "").strip()
        idem_path = run_path.parent / "execution" / "result_requests.jsonl"
        if request_key and idem_path.is_file():
            for row in manager.store.read_jsonl(idem_path):
                if row.get("client_request_id") == request_key:
                    return {
                        "ok": True,
                        "recorded": False,
                        "idempotent": True,
                        "status": row.get("status"),
                        "task_id": safe_task,
                        "run_id": chosen_run,
                        "execution_id": row.get("execution_id"),
                        "executor_id": row.get("executor_id"),
                        "result_id": row.get("result_id"),
                    }

        now = utc_now()
        exec_id = str(execution_id or run_body.get("execution_id") or f"exec-{uuid.uuid4().hex}")
        exec_actor = str(executor_id or ("mock" if mock else "local"))
        diag = str(diagnostic or "").strip() or None
        if not diag and isinstance(result, dict):
            diag = str(result.get("error") or result.get("diagnostic") or "").strip() or None
        if mapped in {"failed", "timeout"} and not diag:
            diag = f"execution {mapped}"

        previous = str(run_body.get("execution_status") or "")
        # A finished successful run is not rewritten by a later mock failure for
        # the same identity unless the caller supplies a new request id path.
        if previous in _SUCCESS and mapped not in _SUCCESS and not request_key:
            return {
                "ok": False,
                "error": "execution_already_complete",
                "detail": "Refusing to overwrite a completed run without client_request_id",
                "task_id": safe_task,
                "run_id": chosen_run,
                "execution_status": previous,
            }

        result_id = "result-" + uuid.uuid4().hex
        payload = {
            "schema_version": 1,
            "result_id": result_id,
            "task_id": safe_task,
            "run_id": chosen_run,
            "execution_id": exec_id,
            "executor_id": exec_actor,
            "job_id": str(job_id).strip() if job_id else None,
            "status": mapped,
            "success": mapped in _SUCCESS,
            "dry_run": False,
            "mock": bool(mock),
            "diagnostic": diag,
            "recorded_at": now,
            "result": result if isinstance(result, dict) else None,
        }
        result_path = run_path.parent / "execution" / "results" / f"{result_id}.json"
        manager.store.write_json(result_path, payload)
        message = f"execution_result status={mapped} result_id={result_id}"
        if diag:
            message = f"{message} diagnostic={diag}"
        paired = append_paired_execution_event(
            safe_task,
            chosen_run,
            {
                "event_id": "evt-" + uuid.uuid4().hex,
                "event": "execution_result",
                "at": now,
                "task_id": safe_task,
                "run_id": chosen_run,
                "execution_id": exec_id,
                "status": mapped,
                "result_id": result_id,
                "diagnostic": diag,
                "mock": bool(mock),
                "message": message,
            },
            status=mapped,
            session_log_name="execution.log",
            source_note="record_execution_result paired event and log",
        )
        if not paired.get("ok"):
            return {
                "ok": False,
                "error": paired.get("error") or "archive_failed",
                "detail": paired.get("detail"),
                "task_id": safe_task,
                "run_id": chosen_run,
                "events_written": paired.get("events_written"),
                "log_written": paired.get("log_written"),
                "consistent": paired.get("consistent"),
            }
        if request_key:
            manager.store.append_jsonl(
                idem_path,
                {
                    "client_request_id": request_key,
                    "result_id": result_id,
                    "status": mapped,
                    "execution_id": exec_id,
                    "executor_id": exec_actor,
                    "recorded_at": now,
                },
            )

        run_body["execution_status"] = mapped
        run_body["execution_id"] = exec_id
        run_body["completed_at"] = now
        if diag:
            run_body["diagnostic"] = diag
        manager.store.write_json(run_path, run_body)

        job_record = None
        if job_id and runs_root:
            job_record = record_job_provenance(
                str(runs_root),
                job_id=str(job_id),
                task_id=safe_task,
                run_id=chosen_run,
                execution_id=exec_id,
                executor_id=exec_actor,
                status=mapped,
                submitted_at=now,
            )
        elif job_id:
            note_job(
                {
                    "task_id": safe_task,
                    "run_id": chosen_run,
                    "execution_id": exec_id,
                    "executor_id": exec_actor,
                    "job_id": str(job_id),
                },
                path=f"mock://{safe_task}/{chosen_run}/{job_id}",
            )

        manager.store.append_jsonl(
            manager.store.directory / "tasks" / safe_task / "events.jsonl",
            {
                "event_id": "evt-" + uuid.uuid4().hex,
                "event": "run_completed" if mapped in _SUCCESS else "run_failed",
                "at": now,
                "task_id": safe_task,
                "run_id": chosen_run,
                "detail": {
                    "execution_id": exec_id,
                    "executor_id": exec_actor,
                    "status": mapped,
                    "result_id": result_id,
                    "diagnostic": diag,
                    "mock": bool(mock),
                },
            },
        )
        return {
            "ok": True,
            "recorded": True,
            "status": mapped,
            "success": mapped in _SUCCESS,
            "task_id": safe_task,
            "run_id": chosen_run,
            "execution_id": exec_id,
            "executor_id": exec_actor,
            "result_id": result_id,
            "path": str(result_path),
            "diagnostic": diag,
            "mock": bool(mock),
            "job_record": job_record,
        }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc), "task_id": safe_task}
    finally:
        manager.store.unlock(lock)


def mock_execution_result(
    *,
    task_id: str,
    run_id: str,
    outcome: str,
    execution_id: str | None = None,
    executor_id: str = "mock-local",
    job_id: str | None = None,
    diagnostic: str | None = None,
    client_request_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Test entry that closes a run without contacting a cluster."""
    return record_execution_result(
        task_id=task_id,
        run_id=run_id,
        execution_id=execution_id or f"mock-{uuid.uuid4().hex}",
        executor_id=executor_id,
        job_id=job_id or f"mock-job-{uuid.uuid4().hex[:8]}",
        status=outcome,
        dry_run=dry_run,
        diagnostic=diagnostic,
        client_request_id=client_request_id,
        mock=True,
    )


def index_run_artifacts(
    *,
    task_id: str,
    run_id: str,
    paths: dict[str, str],
    execution_id: str | None = None,
    require_success: bool = True,
) -> dict[str, Any]:
    """Point the task run at summary / notebook artifacts from a real write."""
    from .context_manager import default_manager, require_task_id
    from .task_archive import note_report

    try:
        safe_task = require_task_id(task_id)
    except Exception as exc:
        return {"ok": False, "error": "task_invalid", "detail": str(exc)}
    manager = default_manager()
    lock = manager.store.lock()
    try:
        run_path = manager.store.directory / "tasks" / safe_task / "runs" / run_id / "run.json"
        if not run_path.is_file():
            return {"ok": False, "error": "run_not_found", "detail": run_id, "task_id": safe_task}
        body = manager.store.read_json(run_path)
        status = str(body.get("execution_status") or "")
        if require_success and status not in _SUCCESS:
            return {
                "ok": False,
                "error": "execution_not_successful",
                "detail": status or "missing",
                "task_id": safe_task,
                "run_id": run_id,
            }
        if body.get("task_id") not in {None, safe_task}:
            return {"ok": False, "error": "task_run_mismatch", "task_id": safe_task, "run_id": run_id}
        cleaned = {key: value for key, value in paths.items() if isinstance(value, str) and value.strip()}
        if not cleaned:
            return {"ok": False, "error": "paths_required", "task_id": safe_task, "run_id": run_id}
        noted = note_report(safe_task, run_id, cleaned, execution_id or body.get("execution_id"))
        index_path = run_path.parent / "results_index.json"
        if not index_path.is_file():
            manager.store.write_json(index_path, {
                "task_id": safe_task,
                "run_id": run_id,
                "execution_id": execution_id or body.get("execution_id"),
                "execution_status": status,
                "artifacts": cleaned,
                "recorded_at": utc_now(),
            })
        return {
            "ok": True,
            "task_id": safe_task,
            "run_id": run_id,
            "artifacts": cleaned,
            "report": noted,
            "results_index": str(index_path),
        }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}
    finally:
        manager.store.unlock(lock)
