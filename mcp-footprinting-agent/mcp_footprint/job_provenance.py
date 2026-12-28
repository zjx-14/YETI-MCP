"""Durable job provenance beside the work directory.

The HPC transport records the job it submitted. It does not choose the
scientific task. Missing optional fields stay ``None``.

``status`` and ``last_known_status`` are the last status written at record
time. ``scheduler_status`` stays null until a caller queries the scheduler.
Recovery loads files into memory and does not submit anything.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_MEMORY: dict[tuple[str, str, str], dict[str, Any]] = {}
_LOCK = threading.Lock()


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _safe(value: str | None, fallback: str) -> str:
    text = _text(value) or fallback
    return re.sub(r"[^A-Za-z0-9._-]", "-", text)


def job_record_path(
    runs_root: str,
    *,
    job_id: str,
    task_id: str | None = None,
    executor_id: str | None = None,
) -> Path:
    name = f"{_safe(task_id, 'legacy')}__{_safe(executor_id, 'none')}__{_safe(job_id, 'job')}.json"
    return Path(runs_root) / "_workspace" / "jobs" / name


def record_job_provenance(
    runs_root: str,
    *,
    job_id: str | None,
    task_id: str | None = None,
    run_id: str | None = None,
    execution_id: str | None = None,
    executor_id: str | None = None,
    scheduler: str | None = None,
    runtime_identity: Any = None,
    work_dir: str | None = None,
    status: str | None = None,
    stdout_log: str | None = None,
    stderr_log: str | None = None,
    submitted_at: str | None = None,
    runtime_role: str | None = None,
    remote_execution: dict[str, Any] | None = None,
    caller_source: str | None = None,
    execution_code_dir: str | None = None,
    sync_ok: bool | None = None,
    code_source: str | None = None,
) -> dict[str, Any]:
    """Write one job file. A second owner does not replace it."""
    root = str(runs_root or "").strip()
    job = _text(job_id)
    if not root or not job:
        return {"ok": False, "error": "job_identity_missing", "record": None}
    body = {
        "task_id": _text(task_id),
        "run_id": _text(run_id),
        "execution_id": _text(execution_id),
        "executor_id": _text(executor_id),
        "job_id": job,
        "scheduler": _text(scheduler),
        "submitted_at": _text(submitted_at) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "runtime_identity": runtime_identity if isinstance(runtime_identity, dict) else None,
        "remote_execution": remote_execution if isinstance(remote_execution, dict) else None,
        "work_dir": _text(work_dir),
        "status": _text(status),
        "last_known_status": _text(status),
        "scheduler_status": None,
        "status_source": "persisted",
        "stdout_log": _text(stdout_log),
        "stderr_log": _text(stderr_log),
        "caller_source": _text(caller_source),
        "execution_code_dir": _text(execution_code_dir),
        "sync_ok": None if sync_ok is None else bool(sync_ok),
        "code_source": _text(code_source),
    }
    if runtime_role and isinstance(body["runtime_identity"], dict):
        body["runtime_identity"] = {**body["runtime_identity"], "role": runtime_role}
    path = job_record_path(root, job_id=job, task_id=body["task_id"], executor_id=body["executor_id"])
    remote = _remote_job_store(root)
    if remote is not None:
        existing = _remote_read(remote, str(path))
        if existing:
            if _same_owner(existing, body):
                _remember(existing)
                return {"ok": True, "path": str(path), "record": existing, "unchanged": True}
            return {
                "ok": False,
                "error": "job_owner_conflict",
                "path": str(path),
                "record": existing,
            }
        written = _remote_write(remote, str(path), body)
        if not written.get("ok"):
            return {"ok": False, "error": written.get("error") or "remote_job_write_failed", "path": str(path), "record": None}
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            existing = _read(path)
            if _same_owner(existing, body):
                _remember(existing)
                return {"ok": True, "path": str(path), "record": existing, "unchanged": True}
            return {
                "ok": False,
                "error": "job_owner_conflict",
                "path": str(path),
                "record": existing,
            }
        path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    _remember(body)
    archived: dict[str, Any] = {"ok": True}
    try:
        from .task_archive import note_job

        archived = note_job(body, str(path))
    except Exception as exc:
        archived = {"ok": False, "error": "archive_failed", "detail": str(exc)}
    result = {"ok": True, "path": str(path), "record": body, "unchanged": False}
    if not archived.get("ok", True):
        result["record_archive"] = archived
    return result


def load_job_provenance(
    runs_root: str,
    job_id: str,
    *,
    task_id: str | None = None,
    executor_id: str | None = None,
) -> dict[str, Any] | None:
    path = job_record_path(runs_root, job_id=job_id, task_id=task_id, executor_id=executor_id)
    if path.is_file():
        return _read(path)
    remote = _remote_job_store(str(runs_root or "").strip())
    if remote is None:
        return None
    return _remote_read(remote, str(path))


def _remote_job_store(runs_root: str):
    """SSH executor when the work directory is on the execution host, not this disk."""
    if not runs_root or Path(runs_root).exists():
        return None
    try:
        from .workflow_gate import _bound_ssh_executor
    except Exception:
        return None
    return _bound_ssh_executor()


def _remote_read(executor: Any, path: str) -> dict[str, Any] | None:
    import shlex

    quoted = shlex.quote(path)
    result = executor.run(f"if test -f {quoted}; then cat {quoted}; fi", timeout=60, effect=False)
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def _remote_write(executor: Any, path: str, body: dict[str, Any]) -> dict[str, Any]:
    import base64
    import shlex

    payload = base64.b64encode((json.dumps(body, indent=2) + "\n").encode("utf-8")).decode("ascii")
    parent = str(Path(path).parent)
    command = (
        f"mkdir -p {shlex.quote(parent)} && "
        f"printf '%s' {shlex.quote(payload)} | base64 -d > {shlex.quote(path)}"
    )
    result = executor.run(command, timeout=60)
    if not result.ok:
        return {"ok": False, "error": (result.stderr or result.stdout or "remote write failed").strip()}
    return {"ok": True}


def _same_owner(existing: dict[str, Any], body: dict[str, Any]) -> bool:
    return (
        existing.get("task_id") == body.get("task_id")
        and existing.get("run_id") == body.get("run_id")
        and existing.get("job_id") == body.get("job_id")
    )


def reset_job_registry_for_tests() -> None:
    with _LOCK:
        _MEMORY.clear()


def registered_jobs() -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(item) for item in _MEMORY.values()]


def recover_job_registry(runs_root: str) -> dict[str, Any]:
    """Load job files into memory. Does not query a scheduler or submit."""
    root = Path(str(runs_root or "").strip())
    directory = root / "_workspace" / "jobs"
    loaded = 0
    skipped = 0
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            body = _read(path)
            if not body or not _text(body.get("job_id")):
                skipped += 1
                continue
            normalized = _normalize_recovered(body)
            if _remember(normalized):
                loaded += 1
    return {
        "ok": True,
        "loaded": loaded,
        "skipped": skipped,
        "jobs": registered_jobs(),
        "resubmitted": False,
    }


def _normalize_recovered(body: dict[str, Any]) -> dict[str, Any]:
    record = dict(body)
    record["job_id"] = _text(record.get("job_id"))
    record["task_id"] = _text(record.get("task_id"))
    record["run_id"] = _text(record.get("run_id"))
    record["execution_id"] = _text(record.get("execution_id"))
    record["executor_id"] = _text(record.get("executor_id"))
    record["last_known_status"] = _text(record.get("last_known_status") or record.get("status"))
    record["scheduler_status"] = None
    record["status_source"] = "persisted"
    if not isinstance(record.get("runtime_identity"), dict):
        record["runtime_identity"] = None
    if not isinstance(record.get("remote_execution"), dict):
        record["remote_execution"] = None
    return record


def _stamp(record: dict[str, Any]) -> str:
    return str(record.get("submitted_at") or "")


def _remember(record: dict[str, Any]) -> bool:
    """Store one job. An equal or older stamp does not replace memory."""
    job_id = _text(record.get("job_id"))
    if not job_id:
        return False
    key = (
        _text(record.get("task_id")) or "",
        _text(record.get("executor_id")) or "",
        job_id,
    )
    with _LOCK:
        current = _MEMORY.get(key)
        if current is not None and _stamp(current) >= _stamp(record):
            return False
        _MEMORY[key] = dict(record)
    return True


def _read(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}
