"""Persist one agent session. The archive is not a server-side Q-table draft store.

Written when the agent calls ``record_agent_session`` after a run finishes, or
when the user explicitly asks to archive the conversation state. A new session
does not read or write a server-side Q-table draft store.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import time
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__ as MCP_VERSION
from .config import DEFAULT_CONFIG, Config
from .confirmation_policy import asks, view_policy
from .execution_log import (
    ExecutionLogger,
    ExecutionRecord,
    publish_server_receipt,
    utc_now,
)
from .request_plan import current_request_plan

RECORD_SCHEMA_VERSION = "1.0"

_TRACE: list[dict[str, Any]] = []
_SESSION_STARTED_MONO: float | None = None
_EXEC: dict[str, Any] = {
    "logger": None,
    "path": None,
    "task_id": None,
    "scenario": "",
    "caller": "",
    "ran": False,
    "counts_for": None,
}
_RUN_TOOLS = frozenset({"run_autonomous_workflow", "submit_job"})
_TASK_OBJECTIVE = (
    "Footprint MCP tool calls for this task. "
    "The server assigned the id because the client did not set YETI_EXEC_TASK_ID. "
    "The id is not a Slurm job id."
)
_TASK_SCOPE = "server-trace of yeti-footprint tools for this task"
_TASK_CONSTRAINTS = (
    "Does not include calls the client blocked before send, client chat text, "
    "or tool internals of yeti-hpc-slurm. A later Slurm job id does not rename this file. "
    "Another plan_request opens a new file when its scenario differs, when its caller differs "
    "from a caller already set, or when it repeats a scenario with no caller after "
    "run_autonomous_workflow or submit_job."
)
_CALL_TRACE: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "yeti_call_trace", default=None,
)
_CALL_STARTED: ContextVar[float | None] = ContextVar("yeti_call_started", default=None)

_RESULT_SUMMARY_KEYS = (
    "ok",
    "error",
    "needs_confirmation",
    "confirmed",
    "run_dir",
    "job_id",
    "blocked_slots",
    "warning",
    "next",
    "path",
    "record_path",
)


def _bind_call_trace() -> tuple[Token[list[dict[str, Any]] | None], Token[float | None]] | None:
    if _CALL_TRACE.get() is not None:
        return None
    return (_CALL_TRACE.set([]), _CALL_STARTED.set(time.monotonic()))


def _reset_call_trace(
    token: tuple[Token[list[dict[str, Any]] | None], Token[float | None]] | None,
) -> None:
    if token is None:
        return
    trace_token, started_token = token
    _CALL_STARTED.reset(started_token)
    _CALL_TRACE.reset(trace_token)


def reset_session_record_for_tests() -> None:
    global _SESSION_STARTED_MONO
    _TRACE.clear()
    _SESSION_STARTED_MONO = None
    bound = _CALL_TRACE.get()
    if bound is not None:
        bound.clear()
    _EXEC["logger"] = None
    _EXEC["path"] = None
    _EXEC["task_id"] = None
    _EXEC["scenario"] = ""
    _EXEC["caller"] = ""
    _EXEC["ran"] = False
    _EXEC["counts_for"] = None
    from .step_resource_record import reset_step_resource_record

    reset_step_resource_record()


def default_record_path() -> Path:
    """Unused shared path. A session archive is written only under the caller's run_dir."""
    from .config import outside_checkout

    raw = os.environ.get("FOOTPRINT_MCP_SESSION_RECORD", "").strip()
    directory = Path(raw) if raw else Path.home() / ".cache" / "yeti-mcp" / "unused-session-record.json"
    if raw:
        return outside_checkout(directory, what="a session record")
    return outside_checkout(directory.parent, what="a session record") / directory.name


def default_agent_session_path() -> Path:
    """Unused shared path. The server and the CLI do not read or write it."""
    from .config import outside_checkout

    raw = os.environ.get("YETI_AGENT_SESSION", "").strip()
    directory = Path(raw) if raw else Path.home() / ".cache" / "yeti-mcp" / "unused-agent-session.json"
    if raw:
        return outside_checkout(directory, what="an agent session")
    return outside_checkout(directory.parent, what="an agent session") / directory.name


def _call_signature(fn: Callable[..., Any]) -> inspect.Signature:
    """Expose per-call context arguments without storing them on the server."""
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    names = {param.name for param in params}
    extras = [
        ("request_plan", Optional[dict[str, Any]]),
        ("waived_gates", Optional[list[str]]),
        ("execution", Optional[dict[str, Any]]),
        ("context_handle", Optional[str]),
    ]
    missing = [(name, note) for name, note in extras if name not in names]
    if not missing:
        return sig
    var_pos = [param for param in params if param.kind == inspect.Parameter.VAR_POSITIONAL]
    kw_only = [param for param in params if param.kind == inspect.Parameter.KEYWORD_ONLY]
    var_kw = [param for param in params if param.kind == inspect.Parameter.VAR_KEYWORD]
    regular = [
        param for param in params
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    kind = (
        inspect.Parameter.KEYWORD_ONLY
        if kw_only or var_pos
        else inspect.Parameter.POSITIONAL_OR_KEYWORD
    )
    added = [
        inspect.Parameter(name, kind, default=None, annotation=note)
        for name, note in missing
    ]
    if kind == inspect.Parameter.KEYWORD_ONLY:
        ordered = [*regular, *var_pos, *kw_only, *added, *var_kw]
    else:
        ordered = [*regular, *added, *var_kw]
    try:
        return sig.replace(parameters=ordered)
    except ValueError:
        return sig


def _tracing_config() -> tuple[Any, bool]:
    """Return the process config and whether tool scope should copy the base.

    A normal server process has already created ``server.CFG`` and installed
    the base config. Importing that module also imports the MCP SDK. A unit
    test that only exercises this wrapper does not have that SDK. It gets a
    private ``ActiveConfig`` and does not copy an uninstalled base. Any other
    missing module still raises.
    """
    from .config import ActiveConfig

    try:
        from .server import CFG
    except ModuleNotFoundError as exc:
        if getattr(exc, "name", None) != "mcp":
            raise
        return ActiveConfig(), False
    return CFG, isinstance(CFG, ActiveConfig)


def install_tool_tracing(mcp: Any) -> None:
    """Wrap ``mcp.tool`` so each call uses only the context passed on that call."""
    orig = mcp.tool

    def tool(*t_args: Any, **t_kwargs: Any) -> Callable[..., Any]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                from .confirmation_policy import bind_call_waivers, reset_call_waivers
                from .execution_session import begin_tool_scope, clear_conversation_runtime, end_tool_scope
                from .request_plan import bind_call_plan, reset_call_plan

                started = time.time()
                live, proxy = _tracing_config()
                name = getattr(fn, "__name__", "tool")
                trace_token = None
                scope: dict[str, Any] | None = None
                plan_token = None
                waiver_token = None
                context_token = None
                archive_arguments = dict(kwargs)
                try:
                    trace_token = _bind_call_trace()
                    plan_arg = kwargs.pop("request_plan", None)
                    waived_arg = kwargs.pop("waived_gates", None)
                    execution_arg = kwargs.pop("execution", None)
                    handle_arg = kwargs.pop("context_handle", None)
                    if isinstance(handle_arg, str) and handle_arg.strip():
                        from .context_manager import bind_call_context, open_handle

                        resolved = open_handle(handle_arg.strip())
                        if not resolved.get("ok"):
                            elapsed = time.time() - started
                            _archive_exchange(
                                name, archive_arguments, resolved,
                                elapsed_s=elapsed, ok=False, error="context_invalid",
                                started=started, status="invalid",
                            )
                            return resolved
                        context_token = bind_call_context(resolved)
                        if not isinstance(plan_arg, dict) and name in _PLAN_RESTORE_TOOLS:
                            from .context_manager import load_confirmed_plan

                            saved = load_confirmed_plan(str(resolved.get("context_handle") or ""))
                            if isinstance(saved, dict) and saved.get("confirmed"):
                                plan_arg = saved
                    elif isinstance(handle_arg, str):
                        rejected = {
                            "ok": False,
                            "error": "context_invalid",
                            "detail": "Unknown context handle.",
                            "context_handle": handle_arg,
                        }
                        elapsed = time.time() - started
                        _archive_exchange(
                            name, archive_arguments, rejected,
                            elapsed_s=elapsed, ok=False, error="context_invalid",
                            started=started, status="invalid",
                        )
                        return rejected
                    scope = begin_tool_scope(
                        execution_arg if isinstance(execution_arg, dict) else None,
                        proxy=proxy,
                        live=live,
                    )
                    if isinstance(plan_arg, dict) and str(plan_arg.get("demo_scenario") or "").strip():
                        from .demo_packages import apply_declared_demo_plan

                        plan_arg = apply_declared_demo_plan(plan_arg)
                    plan_token = bind_call_plan(plan_arg if isinstance(plan_arg, dict) else None)
                    waiver_token = bind_call_waivers(waived_arg)
                    _apply_plan_confirmation(plan_arg if isinstance(plan_arg, dict) else None)
                    try:
                        if name in _EXECUTION_EFFECT_TOOLS:
                            refused = _execution_identity_refusal(name, archive_arguments)
                            if refused is not None:
                                elapsed = time.time() - started
                                _archive_exchange(
                                    name, archive_arguments, refused,
                                    elapsed_s=elapsed, ok=False, error=str(refused.get("error")),
                                    started=started,
                                )
                                return refused
                        result = fn(*args, **kwargs)
                    except Exception as exc:
                        elapsed = time.time() - started
                        payload = {"ok": False, "error": str(exc)}
                        _record_step_resources(name, kwargs, payload, elapsed)
                        _append_trace(name, kwargs, payload, elapsed_s=elapsed, ok=False)
                        _log_server_call(name, kwargs, payload, elapsed_s=elapsed, ok=False, error=str(exc))
                        _archive_exchange(
                            name, archive_arguments, payload,
                            elapsed_s=elapsed, ok=False, error=str(exc), started=started,
                        )
                        raise
                    else:
                        elapsed = time.time() - started
                        ok = not (isinstance(result, dict) and result.get("ok") is False)
                        _record_step_resources(name, kwargs, result, elapsed)
                        _append_trace(name, kwargs, result, elapsed_s=elapsed, ok=ok)
                        error = str(result.get("error")) if isinstance(result, dict) and result.get("error") else None
                        _log_server_call(name, kwargs, result, elapsed_s=elapsed, ok=ok, error=error)
                        created = _archive_created_context(name, result, already_bound=context_token is not None)
                        try:
                            _archive_exchange(
                                name, archive_arguments, result,
                                elapsed_s=elapsed, ok=ok, error=error, started=started,
                            )
                        finally:
                            if created is not None:
                                from .context_manager import reset_call_context

                                reset_call_context(created)
                        if context_token is not None and isinstance(result, dict):
                            from .context_manager import bound_resolution, resolve_tool_task_id

                            bound = bound_resolution() or {}
                            result.setdefault("context_handle", bound.get("context_handle"))
                            resolved_task = resolve_tool_task_id(archive_arguments)
                            if resolved_task.get("ok") and resolved_task.get("task_id"):
                                result.setdefault("task_id", resolved_task["task_id"])
                            else:
                                result.setdefault("task_id", bound.get("active_task_id"))
                        return result
                    finally:
                        if scope is not None:
                            end_tool_scope(scope)
                        clear_conversation_runtime()
                        if context_token is not None:
                            from .context_manager import reset_call_context

                            reset_call_context(context_token)
                        if waiver_token is not None:
                            reset_call_waivers(waiver_token)
                        if plan_token is not None:
                            reset_call_plan(plan_token)
                finally:
                    _reset_call_trace(trace_token)

            wrapper.__signature__ = _call_signature(fn)  # type: ignore[attr-defined]
            return orig(*t_args, **t_kwargs)(wrapper)

        if t_args and callable(t_args[0]) and not t_kwargs:
            return decorator(t_args[0])
        return decorator

    mcp.tool = tool  # type: ignore[method-assign]


# Tools that refuse without a confirmed plan (setup_gate / require_confirmed_plan /
# demo_switch_block). When the user confirmed on a context_handle, restore that
# saved plan instead of forcing the client to echo the full request_plan again.
_EXECUTION_EFFECT_TOOLS = frozenset({
    "prepare_demo",
    "install_demo_package",
    "run_setup_environment",
    "sync_drivers",
    "ensure_pipeline_global_config",
    "sync_bundled_pipeline",
    "ensure_references",
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "ensure_scprinter_cache",
    "bootstrap_scprinter_offline_cache",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "fetch_benchmark_data",
    "run_benchmark_preprocess",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "import_evaluate_reference_set_cache",
    "stage_benchmark_chip_unions",
    "import_chip_union_beds",
    "install_remote_apptainer",
    "pull_container_images",
    "prepare_run",
    "submit_job",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_autonomous_workflow",
    "run_peak_calling",
    "analyze_footprints",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_gwas",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_remediation",
    "run_peaks_fimo",
    "run_gwas_trait_scope",
    "publish_notebook_report",
    "summarize_run",
    "plot_benchmark",
    "plot_data",
    "plot_length_ridges",
    "plot_interval_jaccard",
    "plot_method_overview",
    "plot_accuracy_robustness_scalability",
    "plot_gwas_enrichment",
})
_FROZEN_BEFORE_RUN = _EXECUTION_EFFECT_TOOLS - {"run_autonomous_workflow"}
_EARLY_DEMO_DOWNLOAD_TOOLS = frozenset({"prepare_demo", "install_demo_package"})


def _flag_true(value: Any) -> bool:
    if value is True:
        return True
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _early_demo_input_download(tool: str, arguments: dict[str, Any] | None) -> bool:
    """Missing demo packages may be fetched before the plan is confirmed."""
    if tool not in _EARLY_DEMO_DOWNLOAD_TOOLS:
        return False
    if not isinstance(arguments, dict):
        return False
    return _flag_true(arguments.get("confirm_download"))


def _execution_identity_refusal(tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse an execution tool that has no bound task or no frozen plan.

    ``prepare_demo`` and ``install_demo_package`` with ``confirm_download=True``
    are the earlier demo-input download. That call still needs a bound task.
    It does not need a frozen plan, and it does not confirm the plan.
    """
    from .context_manager import require_bound_task

    explicit = None
    if isinstance(arguments, dict) and arguments.get("task_id") not in (None, ""):
        explicit = str(arguments.get("task_id") or "").strip() or None
    from .execution_entry import DIRECT_SCIENCE_TOOLS, direct_science_active

    if direct_science_active():
        return None
    ident = require_bound_task(explicit)
    if not ident.get("ok"):
        if ident.get("error") == "context_required" and tool in DIRECT_SCIENCE_TOOLS:
            return None
        return {**ident, "executes": False, "lifecycle": "BLOCKED"}
    if _early_demo_input_download(tool, arguments):
        return None
    if tool not in _FROZEN_BEFORE_RUN:
        return None
    from .task_plan import load_plan

    loaded = load_plan(str(ident["task_id"]))
    plan = loaded.get("plan") if isinstance(loaded, dict) else None
    if isinstance(plan, dict) and plan.get("frozen"):
        return None
    if tool in _EARLY_DEMO_DOWNLOAD_TOOLS:
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "demo_input_download_required",
            "detail": (
                "Missing demo packages are downloaded before the plan. "
                "Ask permission for that download, then call this tool with "
                "confirm_download=True. That download does not confirm the plan, "
                "directory creation, image pulls, setup, or job submission."
            ),
            "next": (
                "Ask whether to download the missing demo packages. After the "
                "user agrees, call prepare_demo or install_demo_package with "
                "confirm_download=True and the same context_handle. Then use "
                "those files for caller judgment and time estimates, and show "
                "the complete plan."
            ),
            "blocked_tool": tool,
            "task_id": ident["task_id"],
            "context_handle": ident["context_handle"],
            "executes": False,
            "lifecycle": "BLOCKED",
        }
    return {
        "ok": False,
        "error": "frozen_plan_required",
        "detail": "Confirm the plan for this task before this tool runs.",
        "task_id": ident["task_id"],
        "context_handle": ident["context_handle"],
        "executes": False,
        "lifecycle": "BLOCKED",
    }


_PLAN_RESTORE_TOOLS = frozenset({
    "prepare_demo",
    "install_demo_package",
    "plan_setup_environment",
    "run_setup_environment",
    "sync_drivers",
    "ensure_pipeline_global_config",
    "sync_bundled_pipeline",
    "ensure_references",
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "ensure_scprinter_cache",
    "bootstrap_scprinter_offline_cache",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "fetch_benchmark_data",
    "run_benchmark_preprocess",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "import_evaluate_reference_set_cache",
    "stage_benchmark_chip_unions",
    "import_chip_union_beds",
    "install_remote_apptainer",
    "pull_container_images",
    "check_run_readiness",
    "prepare_run",
    "submit_job",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "check_images",
    "setup_health",
    "workflow_health",
    "plan_autonomous_workflow",
    "run_autonomous_workflow",
})


_INVALID_RESULTS = {
    "context_invalid",
    "task_invalid",
    "task_required",
    "action_invalid",
    "context_required",
    "conversation_id_invalid",
    "run_invalid",
    "status_invalid",
    "records_limit_invalid",
}


def _exchange_status(ok: bool, error: str | None, result: Any) -> str:
    if ok:
        return "ok"
    text = str(error or "")
    if isinstance(result, dict):
        text = str(result.get("error") or text)
        if result.get("status") in {"cancelled", "canceled"} or result.get("cancelled") is True:
            return "cancelled"
    if text in {"cancelled", "canceled"}:
        return "cancelled"
    if text in _INVALID_RESULTS:
        return "invalid"
    return "error"


def _archive_exchange(
    tool: str,
    arguments: dict[str, Any],
    result: Any,
    *,
    elapsed_s: float,
    ok: bool,
    error: str | None,
    started: float,
    status: str | None = None,
) -> None:
    """Store the call that already finished. A write failure is reported, not hidden.

    The scientific result is left as the tool returned it. ``record_archive``
    is added only when the archive itself failed.
    """
    try:
        from .task_archive import record_tool_exchange

        note = record_tool_exchange(
            tool,
            arguments,
            result,
            ok=ok,
            elapsed_s=elapsed_s,
            error=error,
            started_at=_iso_utc(started),
            status=status or _exchange_status(ok, error, result),
        )
    except Exception as exc:
        note = {"ok": False, "error": "archive_failed", "detail": str(exc)}
    if (
        isinstance(result, dict)
        and not note.get("ok", True)
        and note.get("error") not in {"context_required", "task_not_bound"}
    ):
        result.setdefault("record_archive", note)


def _archive_created_context(name: str, result: Any, *, already_bound: bool):
    """Attribute this call to the context it just returned.

    The handle comes from this response. A missing handle is not filled in
    from another context or from the most recent task.
    """
    if already_bound or name != "context_resolve" or not isinstance(result, dict):
        return None
    if result.get("ok") is not True:
        return None
    handle = result.get("context_handle")
    if not isinstance(handle, str) or not handle.startswith("ctx-"):
        return None
    from .context_manager import bind_call_context

    return bind_call_context({
        "ok": True,
        "context_handle": handle,
        "active_task_id": result.get("active_task_id"),
    })


def _apply_plan_confirmation(plan: dict[str, Any] | None) -> None:
    """Honor workdir approval carried on this call's plan. Do not write it."""
    if not isinstance(plan, dict):
        return
    if not plan.get("workdir_confirmed") and not plan.get("workspace_create_confirmed"):
        return
    from .config import load_config
    from .workdir import confirm_workdir, confirm_workspace_create

    cfg = load_config()
    if plan.get("workdir_confirmed"):
        confirm_workdir(cfg, persist=False)
    if plan.get("workspace_create_confirmed"):
        confirm_workspace_create(cfg)


def _step_resources_snapshot() -> dict[str, Any] | None:
    try:
        from .step_resource_record import current_ledger

        return current_ledger()
    except Exception:
        return None


def _record_step_resources(tool: str, arguments: dict[str, Any], result: Any, elapsed_s: float) -> None:
    try:
        from .step_resource_record import record_tool_step

        record_tool_step(tool, arguments, result, elapsed_s)
    except Exception:
        return


def _append_trace(
    tool: str,
    arguments: dict[str, Any],
    result: Any,
    *,
    elapsed_s: float,
    ok: bool,
) -> None:
    row = {
        "ts": time.time(),
        "tool": tool,
        "arguments": _redact_arguments(arguments),
        "result": _summarize_result(result),
        "elapsed_s": round(elapsed_s, 4),
        "ok": ok,
    }
    _TRACE.append(row)
    call_trace = _CALL_TRACE.get()
    if call_trace is not None:
        call_trace.append(row)


def _execution_logger() -> ExecutionLogger:
    logger = _EXEC.get("logger")
    if not isinstance(logger, ExecutionLogger):
        logger = ExecutionLogger()
        _EXEC["logger"] = logger
    return logger


def _explicit_task_id() -> str | None:
    raw = os.environ.get("YETI_EXEC_TASK_ID", "").strip()
    return raw or None


def _plan_fields(arguments: dict[str, Any]) -> tuple[str, str]:
    return (
        str(arguments.get("scenario") or "").strip(),
        str(arguments.get("caller") or "").strip(),
    )


def _clear_task_identity() -> None:
    _EXEC["path"] = None
    _EXEC["task_id"] = None
    _EXEC["scenario"] = ""
    _EXEC["caller"] = ""
    _EXEC["ran"] = False


def _clear_receipt_counts(logger: ExecutionLogger) -> None:
    logger.writes = 0
    logger.logged_tools = {}
    logger.failures = []
    logger.last_error = None


def _note_task_progress(tool: str, arguments: dict[str, Any]) -> None:
    if tool in _RUN_TOOLS:
        _EXEC["ran"] = True
        return
    if tool != "plan_request":
        return
    scenario, caller = _plan_fields(arguments)
    if scenario:
        _EXEC["scenario"] = scenario
    if caller:
        _EXEC["caller"] = caller


def _begin_assigned_task(logger: ExecutionLogger) -> None:
    """Do not mint a task id. The registry is the only source."""
    del logger
    return None


def _rehome_if_workdir_changed(logger: ExecutionLogger) -> None:
    """Move later calls into the work directory once that directory is known."""
    path = _EXEC.get("path")
    if not isinstance(path, Path):
        return
    try:
        wanted = logger.directory()
    except Exception:
        return
    if path.parent == wanted:
        return
    logger.finish_log(
        path,
        status="closed",
        user_summary="Closed because the work directory now holds this task's log.",
    )
    _clear_task_identity()
    _EXEC["counts_for"] = None


def _prepare_server_log(tool: str, arguments: dict[str, Any]) -> Path | None:
    """Return this call's log file for the registry task, or None.

    The process cache ``_EXEC`` is not a task id source. ``YETI_EXEC_TASK_ID``
    is not a registry task. A call with no bound task does not open a log and
    does not mint ``task-<uuid>``.
    """
    del tool, arguments
    from .context_manager import require_bound_task

    ident = require_bound_task()
    if not ident.get("ok"):
        return None
    task_id = str(ident["task_id"])
    logger = _execution_logger()
    return logger.begin_log(
        task_id=task_id,
        title=task_id,
        host="yeti-footprint",
        objective="Footprint MCP tool calls for this context task.",
        scope="server-trace of yeti-footprint tools for the task named by context_handle",
        constraints=(
            "This file is owned by one registry task id. "
            "The process-global execution-log pointer is not a task id."
        ),
        boundary="task",
    )


def _maybe_close_session(tool: str, arguments: dict[str, Any], ok: bool) -> None:
    if _explicit_task_id():
        return
    if tool != "record_agent_session" or not bool(arguments.get("confirm")):
        return
    path = _EXEC.get("path")
    if not isinstance(path, Path):
        return
    status = str(arguments.get("status") or "complete")
    if not ok:
        status = "failed"
    _execution_logger().finish_log(
        path,
        status=status,
        user_summary="Closed by record_agent_session(confirm=True).",
    )
    _clear_task_identity()


def _log_server_call(
    tool: str,
    arguments: dict[str, Any],
    result: Any,
    *,
    elapsed_s: float,
    ok: bool,
    error: str | None,
) -> None:
    """Append the raw result to the Markdown log. Never changes the tool result."""
    from .runtime_guard import RuntimeIdentityDrift
    logger = _execution_logger()
    path = None
    try:
        path = _prepare_server_log(tool, arguments or {})
        if not isinstance(path, Path):
            return
        logger.append_event(
            path,
            ExecutionRecord(
                ts=utc_now(),
                source="server-trace",
                server="yeti-footprint",
                tool=tool,
                attempt=0,
                arguments=dict(arguments or {}),
                ok=ok,
                blocked=False,
                error=error,
                elapsed_s=round(elapsed_s, 4),
                result=result,
            ),
        )
        _record_used_config(logger, path, tool, arguments or {}, result)
        _maybe_close_session(tool, arguments or {}, ok)
    except RuntimeIdentityDrift:
        return
    except Exception as exc:
        logger._fail(exc)
        print(f"execution log: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    finally:
        if path is not None:
            try:
                active = _EXEC.get("task_id")
                if not (isinstance(active, str) and active) and path.stem.startswith("task-"):
                    active = path.stem
                publish_server_receipt(
                    path,
                    logger,
                    task_id=active if isinstance(active, str) and active else None,
                )
            except RuntimeIdentityDrift:
                return


_REFERENCE_FIELDS = (
    "genome",
    "genome_fasta",
    "chrom_sizes",
    "motif_db",
    "motif_db_meme",
    "motif_db_jaspar",
    "motif_db_transfac",
    "fimo_root",
    "blacklist",
    "rgtdata",
    "mapdir",
    "assemseqdir",
    "scprinter_data",
)


def _reference_paths(cfg: Config) -> dict[str, str]:
    return {name: str(getattr(cfg, name, "") or "") for name in _REFERENCE_FIELDS}


def _used_configurations(tool: str, arguments: dict[str, Any], result: Any) -> dict[str, Any]:
    """Settings in force for this call. The tool arguments and result stay in the other logs."""
    from .config import load_config
    from .confirmation_policy import view_policy
    from .execution_session import export_execution_spec

    cfg = load_config()
    slurm = cfg.execution.slurm
    execution = export_execution_spec(cfg)
    execution["resources"] = {
        "cpus": slurm.cpus,
        "mem": slurm.mem,
        "time": slurm.time,
        "gpu_partition": slurm.gpu_partition,
        "user_cpu_cap": slurm.user_cpu_cap,
    }
    body: dict[str, Any] = {
        "tool": tool,
        "server": config_snapshot(cfg),
        "execution": execution,
        "references": _reference_paths(cfg),
        "request_plan": current_request_plan(),
        "confirmation_policy": view_policy(),
    }
    method_config = arguments.get("method_config") if isinstance(arguments, dict) else None
    if isinstance(method_config, dict):
        body["method_config"] = method_config
    if isinstance(result, dict) and isinstance(result.get("method_config_plan"), dict):
        body["method_config_plan"] = result["method_config_plan"]
    return body


def _record_used_config(
    logger: ExecutionLogger,
    path: Path,
    tool: str,
    arguments: dict[str, Any],
    result: Any,
) -> None:
    try:
        logger.append_used_config(path, _used_configurations(tool, arguments, result))
    except Exception as exc:
        logger._fail(exc)


def _redact_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        low = str(key).lower()
        if any(token in low for token in ("password", "secret", "token", "api_key")):
            out[key] = "<redacted>"
        else:
            out[key] = value
    return out


def _summarize_result(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    try:
        if len(json.dumps(result, default=str)) <= 8000:
            return result
    except (TypeError, ValueError):
        pass
    slim = {k: result[k] for k in _RESULT_SUMMARY_KEYS if k in result}
    if "table_a" in result:
        slim["table_a"] = result["table_a"]
    if "table_b" in result:
        slim["table_b"] = result["table_b"]
    return slim


def _iso_utc(ts: float | None = None) -> str:
    when = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_git_head() -> str | None:
    root = DEFAULT_CONFIG.parent.parent
    git_dir = root / ".git"
    if not git_dir.is_dir():
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout or "").strip()
    return text or None


def config_snapshot(cfg: Config) -> dict[str, Any]:
    ex = cfg.execution
    return {
        "server_name": cfg.server_name,
        "log_level": cfg.log_level,
        "execution": {
            "mode": ex.mode,
            "ssh_host": ex.ssh_host,
            "scheduler": ex.scheduler,
            "container_runtime": ex.container_runtime,
            "containers_dir": ex.containers_dir,
            "drivers_mount": ex.drivers_mount,
            "partition": ex.slurm.partition,
            "gpu_partition": ex.slurm.gpu_partition,
        },
        "config_path": getattr(cfg, "config_path", ""),
        "runs_root": cfg.runs_root,
        "benchmark_data_dir": cfg.benchmark_data_dir,
        "reference_cache_dir": cfg.reference_cache_dir,
        "pipeline_repo": cfg.pipeline_repo,
        "pipeline_runs_root": cfg.pipeline_runs_root,
        "drivers_local": str(cfg.drivers_local),
        "drivers_dir": cfg.drivers_dir,
        "registry_path": str(cfg.registry_path),
        "genome": cfg.genome,
    }


def _session_task(agent_body: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(agent_body, dict):
        return {}
    session = agent_body.get("session")
    if not isinstance(session, dict):
        return {}
    task = session.get("task")
    return task if isinstance(task, dict) else {}


_AUTOPILOT_REFERENCE_KEYS = (
    "ok",
    "handoff",
    "executed",
    "execution_id",
    "status",
    "state_path",
    "manifest_path",
    "report_paths",
    "summary_paths",
    "error",
    "unit_status",
    "warnings",
    "figure_delivery",
    "confirmed_plan",
    "effective_manifest",
)
_AUTOPILOT_CLOCK_KEYS = {"phases", "phase_results", "elapsed_s", "elapsed_source", "measured_resources"}


def session_autopilot_reference(task: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy the agent's pointer to an Autopilot run. Clocks stay on the execution record."""
    if not isinstance(task, dict):
        return None
    raw = task.get("autopilot_execution")
    if not isinstance(raw, dict):
        return None
    ref: dict[str, Any] = {}
    for key in _AUTOPILOT_REFERENCE_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if key in {"confirmed_plan", "effective_manifest"} and isinstance(value, dict):
            value = {item: value[item] for item in value if item not in _AUTOPILOT_CLOCK_KEYS}
        ref[key] = value
    return ref


def should_collect_run_results(task: dict[str, Any] | None = None) -> bool:
    """A linked Autopilot record on this call is the execution result.

    The shared ``agent_session.json`` is not consulted. With no ``task``, the
    current call's request plan is used. Another conversation's file does not
    decide whether this call scans a run directory.
    """
    if task is None:
        from .request_plan import current_request_plan

        plan = current_request_plan()
        if isinstance(plan, dict) and isinstance(plan.get("task"), dict):
            task = plan["task"]
        elif isinstance(plan, dict):
            task = plan
    return session_autopilot_reference(task if isinstance(task, dict) else None) is None


def _shared_session_id(agent_body: dict[str, Any] | None) -> str:
    session = agent_body.get("session") if isinstance(agent_body, dict) else None
    session = session if isinstance(session, dict) else {}
    task = _session_task(agent_body)
    found = str(session.get("session_id") or task.get("id") or "").strip()
    return found or uuid.uuid4().hex


def _q_table(task: dict[str, Any], extras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = [dict(row) for row in (task.get("q_table") or []) if isinstance(row, dict)]
    if not rows:
        from .question_ledger import tables_from_plan
        from .request_plan import current_request_plan

        plan = current_request_plan() or {}
        built, _extras = tables_from_plan(plan if isinstance(plan, dict) else {})
        rows = [dict(row) for row in built]
    for extra in extras:
        if isinstance(extra, dict):
            rows.append(dict(extra))
    return rows


def _questions(task: dict[str, Any], q_table: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    pending = task.get("pending")
    if isinstance(pending, dict) and pending.get("asked"):
        found.append({
            "parameter": pending.get("asked"),
            "tool": pending.get("tool"),
            "text": task.get("question"),
            "status": "pending",
        })
    for row in q_table:
        found.append({
            "id": row.get("id") or row.get("q") or row.get("e"),
            "text": row.get("question") or row.get("text") or row.get("asks"),
            "status": row.get("status") or "pending",
        })
    return found


def record_has_substance(payload: dict[str, Any]) -> bool:
    """A record that captured an interaction, a tool call, or a recommendation."""
    return bool(
        payload.get("tool_trace")
        or payload.get("conversation")
        or payload.get("Q_table")
        or payload.get("recommendation")
        or payload.get("answers")
        or payload.get("questions")
        or payload.get("confirmations")
    )


def existing_record_is_valuable(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(body, dict):
        return False
    return bool(
        body.get("tool_trace")
        or body.get("conversation")
        or body.get("Q_table")
        or body.get("table_a")
        or body.get("recommendation")
        or body.get("session_id")
    )


def build_session_record(
    cfg: Config,
    *,
    status: str = "complete",
    run_dir: str | None = None,
    job_id: str | None = None,
    table_b: list[dict[str, str]] | None = None,
    results: dict[str, Any] | None = None,
    notes: str | None = None,
    merge_agent_session: bool = True,
    agent_session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Archive the agent conversation. Q-table draft state is not read and is not stored.

    ``agent_session`` is this call's loop state when the caller passes it.
    The shared ``agent_session.json`` is not read. ``merge_agent_session`` does
    not open that file.
    """
    recorded_at = time.time()
    started_mono = _CALL_STARTED.get()
    duration_s = round(time.monotonic() - started_mono, 3) if started_mono is not None else None
    call_trace = _CALL_TRACE.get()
    trace_rows = list(call_trace) if call_trace is not None else []
    first_ts = trace_rows[0]["ts"] if trace_rows else recorded_at
    del merge_agent_session
    agent_body = agent_session if isinstance(agent_session, dict) else None
    task = _session_task(agent_body)
    session_id = _shared_session_id(agent_body)
    extras = [dict(row) for row in (table_b or []) if isinstance(row, dict)]
    q_table = _q_table(task, extras)
    created = task.get("created_at") or _iso_utc(first_ts)
    run_block: dict[str, Any] = {}
    if run_dir:
        run_block["run_dir"] = run_dir
    if job_id:
        run_block["job_id"] = job_id
    if results:
        run_block["results"] = results
    if agent_body and isinstance(agent_body.get("session"), dict):
        sess = agent_body["session"]
        run_block.setdefault("run_dir", sess.get("run_dir"))
        run_block.setdefault("job_id", sess.get("job_id"))
    recommendation = task.get("recommendation")
    if recommendation is None and isinstance(agent_body, dict):
        session = agent_body.get("session")
        if isinstance(session, dict):
            recommendation = session.get("recommendation")
    completion = status
    if task.get("status") == "awaiting_user" and status == "complete":
        completion = "pending"
    heartbeat = []
    if isinstance(agent_body, dict) and isinstance(agent_body.get("events"), list):
        heartbeat = list(agent_body["events"])

    record = {
        "_status": "session record",
        "_note": "Agent session archive. Q-table draft is not a field and is not a runtime source.",
        "version": RECORD_SCHEMA_VERSION,
        "mcp_package_version": MCP_VERSION,
        "git_head": _repo_git_head(),
        "session_id": session_id,
        "conversation": list(task.get("messages") or []),
        "questions": _questions(task, q_table),
        "answers": list(task.get("answers") or []),
        "confirmations": list(task.get("confirmations") or []),
        "Q_table": q_table,
        "execution_plan": current_request_plan(),
        "config_snapshot": config_snapshot(cfg),
        "confirmation_policy": view_policy(),
        "tool_trace": trace_rows,
        "step_resources": _step_resources_snapshot(),
        "heartbeat": heartbeat,
        "recommendation": recommendation,
        "completion_status": completion,
        "created_at": created,
        "updated_at": _iso_utc(recorded_at),
        "status": completion,
        "timing": {
            "session_started_at": _iso_utc(first_ts),
            "recorded_at": _iso_utc(recorded_at),
            "duration_s": duration_s,
        },
        "table_a": q_table,
        "table_b": extras,
        "request_plan": current_request_plan(),
        "config": config_snapshot(cfg),
        "run": run_block,
        "agent_session": agent_body,
        "notes": notes or "",
    }
    ref = session_autopilot_reference(task)
    if ref is not None:
        record["autopilot_execution"] = ref
    return record


def write_session_record(payload: dict[str, Any], path: Path) -> None:
    from .runtime_guard import checkpoint_execution, note_completed
    checkpoint_execution("session_record")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, indent=2, default=str) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    note_completed({"action": "session_record", "command": str(path), "ok": True})


def record_session(
    cfg: Config,
    *,
    confirm: bool = False,
    status: str = "complete",
    run_dir: str | None = None,
    job_id: str | None = None,
    table_b: list[dict[str, str]] | None = None,
    results: dict[str, Any] | None = None,
    notes: str | None = None,
    merge_agent_session: bool = True,
    also_write_run_dir: bool = True,
) -> dict[str, Any]:
    """Return this call's record. A shared session file is not written."""
    status = (status or "complete").strip().lower()
    if status not in {"complete", "failed", "abandoned", "in_progress"}:
        return {"ok": False, "error": "status must be complete | failed | abandoned | in_progress"}

    if asks("record") and not confirm:
        preview = build_session_record(
            cfg,
            status=status,
            run_dir=run_dir,
            job_id=job_id,
            table_b=table_b,
            results=results,
            notes=notes,
            merge_agent_session=False,
        )
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "the user has not confirmed writing the session archive",
            "table_a": preview["table_a"],
            "table_b": preview["table_b"],
            "preview": {
                "status": preview["status"],
                "timing": preview["timing"],
                "run": preview.get("run"),
                "tool_calls": len(preview.get("tool_trace") or []),
            },
            "session_id": preview.get("session_id"),
            "Q_table": preview.get("Q_table"),
            "next": "After showing the Q table and the summary, call record_agent_session(confirm=True) when the user agrees.",
        }

    payload = build_session_record(
        cfg,
        status=status,
        run_dir=run_dir,
        job_id=job_id,
        table_b=table_b,
        results=results,
        notes=notes,
        merge_agent_session=False,
    )
    del merge_agent_session
    paths: list[str] = []

    run_path = (run_dir or "").strip().rstrip("/")
    if also_write_run_dir and run_path:
        run_record = f"{run_path}/mcp_session_record.json"
        try:
            from .executor import Executor, is_safe_path

            if is_safe_path(run_path):
                Executor(cfg.execution).write_file(run_record, json.dumps(payload, indent=2, default=str))
                paths.append(run_record)
        except Exception:
            pass

    return {
        "ok": True,
        "recorded": bool(paths),
        "stored": False,
        "paths": paths,
        "table_a": payload["table_a"],
        "table_b": payload["table_b"],
        "version": payload["version"],
        "mcp_package_version": payload["mcp_package_version"],
        "timing": payload["timing"],
        "status": payload["status"],
        "session_id": payload.get("session_id"),
        "Q_table": payload.get("Q_table"),
        "completion_status": payload.get("completion_status"),
        "request_plan": payload.get("request_plan"),
        "config": payload["config"],
        "tool_calls": len(payload.get("tool_trace") or []),
    }
