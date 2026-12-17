"""Resume a benchmark workflow at annotation without rerunning the caller.

This uses the job scope and execution identity already written for the run.
It does not submit a job and it does not start a second workflow type.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

IDENTITY_NAME = "execution_identity.json"
RESUME_NAME = "annotation_resume.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _reject(reason: str) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": reason,
        "resume_from": "annotation",
        "caller_rerun": False,
        "stages": [],
    }


def plan_annotation_resume(
    run_dir: Path,
    *,
    task_id: str | None,
    caller: str,
    executor_id: str | None,
    input_fingerprint: str | None,
    write: bool = True,
    scope: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
    caller_bed_ready: bool | None = None,
    footprint_bed: str | None = None,
) -> dict[str, Any]:
    """Decide whether annotation and the original downstream stages can continue.

    The caller stage is never included. A missing or mismatched task, executor,
    or input fingerprint is a rejection. Valid annotation products are reused;
    invalid ones are marked for regeneration.
    """
    run_dir = Path(run_dir)
    if scope is None:
        scope = _read_json(run_dir / "job_scope.json")
    if identity is None:
        identity = _read_json(run_dir / IDENTITY_NAME)
    if not scope or not identity:
        return _reject("original task identity cannot be verified")
    return _plan(run_dir, scope, identity, task_id=task_id, caller=caller,
                 executor_id=executor_id, input_fingerprint=input_fingerprint,
                 write=write, caller_bed_ready=caller_bed_ready, footprint_bed=footprint_bed)


def _plan(
    run_dir: Path,
    scope: dict[str, Any],
    identity: dict[str, Any],
    *,
    task_id: str | None,
    caller: str,
    executor_id: str | None,
    input_fingerprint: str | None,
    write: bool,
    caller_bed_ready: bool | None = None,
    footprint_bed: str | None = None,
) -> dict[str, Any]:
    import sys

    lib = Path(__file__).resolve().parent.parent / "drivers" / "_lib"
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    import motif_annotation

    row = motif_annotation.capability_for(caller)
    if row is None:
        return _reject("unknown caller")
    if str(scope.get("caller") or "") != row["caller"]:
        return _reject("caller does not match the original job scope")
    if str(identity.get("caller") or "") != row["caller"]:
        return _reject("caller does not match the original execution identity")
    stored_task = str(identity.get("task_id") or "").strip()
    if not stored_task or stored_task != str(task_id or "").strip():
        return _reject("original task_id cannot be verified")
    stored_executor = str(identity.get("executor_id") or "").strip()
    if not stored_executor or stored_executor != str(executor_id or "").strip():
        return _reject("original executor cannot be verified")
    stored_inputs = str(identity.get("input_fingerprint") or "").strip()
    if not stored_inputs or stored_inputs != str(input_fingerprint or "").strip():
        return _reject("original caller inputs cannot be verified")
    ready_bed = _explicit_resume_bed(footprint_bed, caller_bed_ready)
    if not ready_bed.get("ok"):
        return _reject(str(ready_bed.get("reason") or "explicit footprint_bed is required"))
    caller_bed_ready = True
    stages = [str(item) for item in (scope.get("workflow_stages") or []) if str(item).strip()]
    if "annotation" not in stages:
        return _reject("original job scope has no annotation stage")
    resumed = stages[stages.index("annotation"):]
    if "caller" in resumed:
        return _reject("annotation resume must not include the caller stage")
    action = "reuse" if motif_annotation.annotation_is_complete(run_dir) else "regenerate"
    record = {
        "resumed_stage": "annotation",
        "relationship": "continues",
        "original_task_id": stored_task,
        "original_executor_id": stored_executor,
        "caller": row["caller"],
        "input_fingerprint": stored_inputs,
        "stages": resumed,
        "annotation_action": action,
        "caller_rerun": False,
        "footprint_bed": ready_bed.get("path"),
        "input_source": ready_bed.get("source"),
        "scientific_attempt": False,
        "executes": False,
    }
    if write:
        (run_dir / RESUME_NAME).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "reason": "", "resume_from": "annotation", **record}


def _explicit_resume_bed(footprint_bed: str | None, caller_bed_ready: bool | None) -> dict[str, Any]:
    """A resume input is an explicit file, or a READY artifact when a task is bound.

    The run directory is not searched for footprints.bed.
    """
    from .context_manager import require_bound_task
    from .execution_entry import _LEASE
    from .task_plan import consume_registered_artifact, load_plan

    plan = None
    lease = _LEASE.get()
    if lease is not None:
        loaded = load_plan(lease.task_id, manager=lease.manager, revision=lease.plan_revision)
        plan = loaded.get("plan") if loaded.get("ok") else None
    else:
        ident = require_bound_task()
        if ident.get("ok"):
            loaded = load_plan(str(ident["task_id"]))
            candidate = loaded.get("plan") if loaded.get("ok") else None
            if isinstance(candidate, dict) and candidate.get("frozen"):
                plan = candidate
    if isinstance(plan, dict) and isinstance(plan.get("workflow"), dict) and consume_registered_artifact is not None:
        ready = consume_registered_artifact(plan, "caller.footprints")
        if not ready.get("ok"):
            return {"ok": False, "reason": "caller.footprints is not ready"}
        path = str(ready["path"])
        if footprint_bed and str(Path(footprint_bed)) != path:
            return {"ok": False, "reason": "footprint_bed does not match the ready artifact"}
        return {"ok": True, "path": path, "source": "artifact"}
    named = str(footprint_bed or "").strip()
    if named:
        file = Path(named)
        if caller_bed_ready is False:
            return {"ok": False, "reason": "required caller output footprints.bed is missing"}
        if caller_bed_ready is None and (not file.is_file() or file.stat().st_size <= 0):
            return {"ok": False, "reason": "explicit footprint file is missing"}
        return {"ok": True, "path": str(file), "source": "explicit_file"}
    return {"ok": False, "reason": "explicit footprint_bed is required"}


def slice_from_annotation(labels: list[str]) -> list[str]:
    """Stages a resumed command runs. The caller stage is not among them."""
    if "annotation" not in labels:
        return []
    return labels[labels.index("annotation"):]
