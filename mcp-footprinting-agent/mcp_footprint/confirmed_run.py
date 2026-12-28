"""Keep one confirmed run moving until it errors or its report is written.

An image install returns before the file is on disk. This driver waits for that
install, starts the next missing image, finishes setup, then runs the rest of
the confirmed plan. A second start is not required.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from typing import Any, Callable

from .config import Config
from .executor import Executor

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_POLL_SECONDS = 30


def continuation_running() -> bool:
    thread = _THREAD
    return thread is not None and thread.is_alive()


def _pull_images(doc: dict[str, Any]) -> list[dict[str, Any]]:
    for row in list(doc.get("orchestrated") or []) + list(doc.get("steps") or []):
        if not isinstance(row, dict) or row.get("tool") != "pull_container_images":
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        images = detail.get("images")
        if isinstance(images, list) and images:
            return [item for item in images if isinstance(item, dict)]
    return []


def classify_pull(doc: dict[str, Any] | None) -> str:
    """``wait`` while an install is alive, ``failed`` after a bad exit, else ``ready``.

    A setup record already marked failed does not hide a download that is
    still running. Later steps wait for that download.
    """
    doc = doc or {}
    images = _pull_images(doc)
    if any(str(image.get("state") or "") == "installing" for image in images):
        return "wait"
    if any(str(image.get("state") or "") == "stalled" for image in images):
        return "wait"
    if any(str(image.get("state") or "") == "failed" for image in images):
        return "failed"
    status = str(doc.get("status") or "")
    if status in {"done", "failed"}:
        return "idle"
    return "ready"


def _failure_message(doc: dict[str, Any]) -> str:
    failed = [str(image.get("key")) for image in _pull_images(doc) if image.get("state") == "failed"]
    if failed:
        return f"{', '.join(failed)} failed to install. This run stopped."
    for row in list(doc.get("orchestrated") or []) + list(doc.get("steps") or []):
        if isinstance(row, dict) and row.get("status") == "failed":
            return str(row.get("message") or f"{row.get('tool')} failed")
    return "This run stopped on a failed step."


def drive_confirmed_run(
    *,
    read_progress: Callable[[], dict[str, Any]],
    run_setup: Callable[[], dict[str, Any]],
    run_remaining: Callable[[], dict[str, Any]],
    sleep: Callable[[], None],
    max_rounds: int = 10000,
) -> dict[str, Any]:
    """Advance until setup is done, then run the rest of the plan."""
    for _ in range(max_rounds):
        doc = read_progress() or {}
        status = str(doc.get("status") or "")
        kind = classify_pull(doc)
        if kind == "wait":
            sleep()
            continue
        if kind == "failed":
            return {"ok": False, "error": _failure_message(doc)}
        if status != "done":
            out = run_setup()
            if out.get("in_progress"):
                sleep()
                continue
            if not out.get("complete"):
                return {
                    "ok": False,
                    "error": str(out.get("error") or out.get("stopped_error") or "setup did not finish"),
                }
        remaining = run_remaining()
        if not remaining.get("ok"):
            return {
                "ok": False,
                "error": str(remaining.get("error") or "the confirmed run did not write a report"),
                "setup_complete": True,
            }
        return {"ok": True, "report": remaining.get("run_report") or remaining.get("state_path")}
    return {"ok": False, "error": "the confirmed run exceeded its resume limit"}


def _record_path(cfg: Config) -> str:
    from .task_continuation import bound_task_id, confirmed_run_path

    root = str(cfg.runs_root or "").rstrip("/")
    stamped = str(getattr(cfg, "_context_task_id", "") or "").strip()
    chosen = stamped or bound_task_id()
    if chosen:
        return confirmed_run_path(root, chosen)
    return confirmed_run_path(root)


def _read_record(cfg: Config) -> dict[str, Any]:
    path = _record_path(cfg)
    if not path:
        return {}
    res = Executor(cfg.execution).read_file(path, max_bytes=None)
    if not res.ok or not (res.stdout or "").strip():
        return {}
    try:
        body = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}
    return body if isinstance(body, dict) else {}


def _write_record(cfg: Config, body: dict[str, Any]) -> None:
    path = _record_path(cfg)
    if not path or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    ex = Executor(cfg.execution)
    ex.mkdirs(path.rsplit("/", 1)[0])
    ex.write_file(path, json.dumps(body, indent=2) + "\n")


def _plan_from_progress(doc: dict[str, Any]) -> dict[str, Any]:
    plan = dict(doc.get("plan") or {}) if isinstance(doc.get("plan"), dict) else {}
    tools = [
        str(row.get("tool"))
        for row in (doc.get("steps") or [])
        if isinstance(row, dict) and row.get("tool")
    ]
    if tools:
        plan["setup_tools"] = tools
        plan["setup_steps"] = [{"tool": tool, "reason": "orchestrated"} for tool in tools]
    plan["confirmed"] = True
    return plan


def _load_plan(cfg: Config) -> dict[str, Any]:
    from .request_plan import current_request_plan

    live = current_request_plan()
    if isinstance(live, dict) and live.get("confirmed"):
        return live
    saved = _read_record(cfg).get("plan")
    if isinstance(saved, dict) and saved:
        return {**saved, "confirmed": True}
    return {}


def _thread_main(cfg: Config, task_id: str | None = None, context_handle: str | None = None) -> None:
    from .context_manager import bind_call_context, reset_call_context
    from .execution_session import end_tool_scope, open_worker_scope

    token = None
    if task_id or context_handle:
        token = bind_call_context({
            "active_task_id": task_id,
            "context_handle": context_handle,
        })
    scope = open_worker_scope(cfg)
    try:
        _thread_body(cfg)
    finally:
        end_tool_scope(scope)
        reset_call_context(token)


def _thread_body(cfg: Config) -> None:
    from .request_plan import inject_plan_for_autopilot
    from .setup_progress import read_setup_progress
    from .workflow_autopilot import build_manifest, start_autopilot

    plan = _load_plan(cfg)
    inject_plan_for_autopilot(plan)
    existing = _read_record(cfg)
    running = {"status": "running", "plan": plan, "updated_at": time.time()}
    if existing.get("driver_job_id"):
        running["driver"] = existing.get("driver") or "slurm"
        running["driver_job_id"] = existing.get("driver_job_id")
        running["partition"] = existing.get("partition")
    _write_record(cfg, running)

    def read_progress() -> dict[str, Any]:
        loaded = read_setup_progress(cfg)
        doc = loaded.get("progress") if isinstance(loaded.get("progress"), dict) else {}
        return doc

    def run_setup() -> dict[str, Any]:
        from .server import run_setup_environment

        inject_plan_for_autopilot(_load_plan(cfg))
        return run_setup_environment(
            confirm_setup=True,
            confirm_workdir=True,
            confirm_create_dirs=True,
            confirm_pull=True,
            confirm_download=True,
            skip_workdir_check=True,
        )

    def run_remaining() -> dict[str, Any]:
        record = _read_record(cfg)
        if record.get("driver_job_id"):
            from .progress_driver import follow_driver_until_report

            return follow_driver_until_report(cfg)
        current = _load_plan(cfg)
        inject_plan_for_autopilot(current)
        name = str(current.get("caller") or "confirmed")
        manifest = build_manifest(
            cfg,
            request_plan=current,
            user_inputs=current.get("user_inputs") if isinstance(current.get("user_inputs"), dict) else {},
            session_name=f"{name}_confirmed",
            skip_setup=True,
        )
        result = start_autopilot(cfg, manifest, submit=True)
        if not isinstance(result, dict):
            result = {"ok": False, "error": "the follow-on run returned no result"}
        accepted = (
            result.get("ok")
            and not result.get("needs_confirmation")
            and not result.get("needs_resolution")
            and not result.get("in_progress")
            and str(result.get("status") or "") not in {"needs_resolution", "needs_confirmation", "failed"}
            and bool(
                result.get("submitted")
                or result.get("executed")
                or result.get("run_report")
                or result.get("job_id")
            )
        )
        if accepted:
            from .execution_session import finish_active_execution

            finish_active_execution("complete")
            _write_record(cfg, {"status": "complete", "plan": current, "updated_at": time.time(), "result": {
                "run_report": result.get("run_report"),
                "state_path": result.get("state_path"),
            }})
            return result
        reason = str(
            result.get("error")
            or result.get("reason")
            or result.get("question")
            or "the follow-on run did not submit"
        )
        from .execution_session import finish_active_execution

        finish_active_execution("failed")
        _write_record(cfg, {
            "status": "failed",
            "plan": current,
            "updated_at": time.time(),
            "error": reason,
            "result": {
                "run_report": result.get("run_report"),
                "state_path": result.get("state_path"),
            },
        })
        return {**result, "ok": False, "error": reason}

    outcome = drive_confirmed_run(
        read_progress=read_progress,
        run_setup=run_setup,
        run_remaining=run_remaining,
        sleep=lambda: time.sleep(_POLL_SECONDS),
    )
    if not outcome.get("ok"):
        from .execution_session import finish_active_execution

        finish_active_execution("failed")
        _write_record(cfg, {
            "status": "failed",
            "plan": plan,
            "updated_at": time.time(),
            "error": outcome.get("error"),
        })


def remember_confirmed_run(cfg: Config, plan: dict[str, Any]) -> None:
    """Remember the plan that was confirmed so a restarted process can continue it.

    A bound task writes its own file and records a run attempt. The historical
    singleton is not updated, and startup does not resume that task file.
    """
    from .task_continuation import bound_task_id

    task_id = bound_task_id()
    body: dict[str, Any] = {"status": "running", "plan": plan, "updated_at": time.time()}
    if task_id:
        body["task_id"] = task_id
    _write_record(cfg, body)
    if task_id and not os.environ.get("PYTEST_CURRENT_TEST"):
        from .context_manager import bound_resolution, default_manager

        bound = bound_resolution() or {}
        default_manager().create_run(
            task_id,
            context_id=str(bound.get("context_handle") or "") or None,
            configuration_snapshot=plan if isinstance(plan, dict) else None,
        )


def schedule_confirmed_run(cfg: Config, plan: dict | None = None, *, formal: bool = False) -> bool:
    """Continue the confirmed plan one step at a time.

    On Slurm, one progress job submits later phases after setup is finished.
    This process keeps advancing the current setup step and returns the two
    progress bars. A recorded job is not submitted again.
    """
    from .config import unwrap_config
    from .workflow_gate import classify_contract

    global _THREAD
    if formal and isinstance(plan, dict) and classify_contract(plan)["mode"] != "frozen":
        return False
    cfg = unwrap_config(cfg)
    chosen = plan if isinstance(plan, dict) else None
    if formal:
        body = chosen if chosen is not None else _load_plan(cfg)
        if classify_contract(body)["mode"] != "frozen":
            return False
        chosen = body
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        record = _read_record(cfg)
        already = bool(record.get("driver_job_id")) and str(record.get("status") or "") == "running"
        partition = str(cfg.execution.slurm.partition or "").strip()
        if cfg.execution.scheduler == "slurm" and partition and not already:
            plan = chosen if chosen is not None else _load_plan(cfg)
            from .progress_driver import submit_progress_driver

            from .execution_entry import auxiliary_authorization

            try:
                with auxiliary_authorization("setup"):
                    submitted = submit_progress_driver(cfg, plan)
            except Exception as exc:
                submitted = {"ok": False, "error": str(exc)}
            if submitted.get("job_id"):
                _write_record(cfg, {
                    "status": "running",
                    "plan": plan,
                    "updated_at": time.time(),
                    "driver": "slurm",
                    "driver_job_id": submitted["job_id"],
                    "partition": partition,
                })
            elif submitted.get("ok") is False:
                _write_record(cfg, {
                    "status": "failed",
                    "plan": plan,
                    "updated_at": time.time(),
                    "error": str(submitted.get("error") or "the progress job was not accepted"),
                })
                if formal:
                    return False
        from .task_continuation import bound_task_id

        from .context_manager import bound_resolution

        bound = bound_resolution() or {}
        handle = str(bound.get("context_handle") or "").strip() or None
        thread = threading.Thread(
            target=_thread_main,
            args=(copy.deepcopy(cfg), bound_task_id(), handle),
            name="confirmed-run",
            daemon=True,
        )
        _THREAD = thread
        thread.start()
        return True


def formal_plan_owns_resume(record: dict[str, Any] | None) -> bool:
    """A frozen task is resumed from its ledger, not from this process thread."""
    plan = record.get("plan") if isinstance(record, dict) and isinstance(record.get("plan"), dict) else {}
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    return bool(plan.get("task_id") or plan.get("frozen") or workflow.get("frozen"))


def resume_confirmed_run_if_needed(cfg: Config) -> bool:
    """A restarted process continues a confirmed run that has not finished.

    A frozen task stays with its ledger. This process does not start a second
    progress job for it. A Slurm job that was already submitted keeps running
    without this process.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    record = _read_record(cfg)
    if formal_plan_owns_resume(record):
        return False
    if str(record.get("status") or "") in {"complete", "failed"}:
        return False
    from .setup_progress import read_setup_progress

    doc = read_setup_progress(cfg).get("progress") or {}
    status = str(doc.get("status") or "") if isinstance(doc, dict) else ""
    if str(record.get("status") or "") == "running" or status == "in_progress":
        return schedule_confirmed_run(cfg)
    return False
