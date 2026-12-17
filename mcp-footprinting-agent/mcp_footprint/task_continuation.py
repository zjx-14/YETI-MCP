"""Task-keyed copies of the confirmed plan and confirmed-run files.

Read priority:

1. In-memory ``request_plan`` for this call.
2. Task-scoped file under ``_autopilot/tasks/<task_id>/`` when a task id is known.

A call with no task id does not read or write the historical files
``{runs_root}/_autopilot/confirmed_request_plan.json`` or
``{runs_root}/_setup/confirmed_run.json``. ``legacy_continuation`` can
report that those files exist. It does not assign them to a task.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_PLAN = "confirmed_request_plan.json"
_RUN = "confirmed_run.json"


def bound_task_id() -> str | None:
    from .context_manager import bound_task_id as current

    return current()


def context_bound_without_task() -> bool:
    """A call named a context, and that context has no active task.

    Continuation files are not read. A call with no context handle is the
    same: it also does not read a historical file.
    """
    from .context_manager import bound_resolution

    if bound_task_id():
        return False
    found = bound_resolution()
    if not isinstance(found, dict):
        return False
    return bool(str(found.get("context_handle") or "").strip())


def _safe_task(task_id: str) -> str:
    from .context_manager import require_task_id

    return require_task_id(task_id)


def confirmed_plan_path(runs_root: str, task_id: str | None = None) -> str:
    base = str(runs_root or "").rstrip("/")
    if not base:
        return ""
    chosen = task_id if task_id is not None else bound_task_id()
    if not chosen:
        return ""
    return f"{base}/_autopilot/tasks/{_safe_task(chosen)}/{_PLAN}"


def confirmed_run_path(runs_root: str, task_id: str | None = None) -> str:
    base = str(runs_root or "").rstrip("/")
    if not base:
        return ""
    chosen = task_id if task_id is not None else bound_task_id()
    if not chosen:
        return ""
    return f"{base}/_setup/tasks/{_safe_task(chosen)}/{_RUN}"


def legacy_plan_path(runs_root: str) -> str:
    """Historical file location. Tool calls do not read it as the current plan."""
    base = str(runs_root or "").rstrip("/")
    if not base:
        return ""
    return f"{base}/_autopilot/{_PLAN}"


def legacy_run_path(runs_root: str) -> str:
    """Historical file location. Tool calls do not read it as the current run."""
    base = str(runs_root or "").rstrip("/")
    if not base:
        return ""
    return f"{base}/_setup/{_RUN}"


def save_json(path: str, body: dict[str, Any]) -> str:
    """Atomic local write. Callers that need the execution host use their own writer."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return str(target)


def read_json(path: str) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def legacy_continuation(runs_root: str) -> dict[str, Any]:
    """Report the historical singleton files without assigning them to a task."""
    plan = legacy_plan_path(runs_root)
    run = legacy_run_path(runs_root)
    plan_body = read_json(plan)
    run_body = read_json(run)
    present = bool(plan_body or run_body)
    return {
        "present": present,
        "attributed": False,
        "task_id": None,
        "plan_path": plan if plan_body else None,
        "run_path": run if run_body else None,
        "limitation": (
            "These files predate task identity. They were not copied onto a task."
            if present else None
        ),
    }
