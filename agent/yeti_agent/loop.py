"""Agent loop: LLM chooses tools, MCP client executes them, submit stays gated.

Missing required user input pauses the same task and asks one question. The next
prompt resumes that task only when it answers the open question. A new or
ambiguous prompt asks which task it belongs to. Technical tool failures stay
failures. A side-effecting tool that already ran is not called again unless the
user confirms that replay.
"""

from __future__ import annotations

import json
import re
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from yeti_mcp.schema import as_openai_tools

from .clarification import (
    apply_answer,
    cache_key,
    cache_result_reusable,
    classify_result,
    classify_user_turn,
    extract_facts,
    harvest_facts,
    is_effectful,
    new_task,
    note_execution,
    open_question,
    open_replay_question,
    question_for,
    replay_blocked,
    resolve_arguments,
)
from .llm import LLM
from .monitor import StepMonitor
from .policy import EVAL_TOOLS, filter_tools, submission_blocked
from .autopilot_handoff import (
    HANDOFF_TOOLS,
    RESULT_TOOLS,
    accept_preview,
    execution_attempt,
    handoff_decision,
    project_execution,
    session_reference,
)
from .mcp_context import (
    ensure_mcp_task,
    inject_context_handle,
    remember_mcp_binding,
)
from .qe_confirmation import (
    apply_confirmation_edit,
    build_confirmation,
    confirms,
    fingerprint,
)
from .evaluate_workflow import (
    apply_evaluate_plan_intent,
    remember_request_plan,
    resource_prep_blocked,
)
from .recommendation_intent import (
    apply_recommendation_intent,
    recommendation_revision_continues,
    remember_recommendation,
    resolve_recommendation_intent,
)
from .presentation import (
    account_server_write,
    classify_server_write,
    client_should_record,
    make_client_record,
    receipt_view,
    server_for,
)
from .trace_policy import feature_on
from .plan_adjustment import apply_user_adjustment
from .runtime_loader import bind_user_text, current_bootstrap, not_ready_result

PROMPTS = Path(__file__).resolve().parents[1] / "prompts" / "system.md"


def _continues_confirmed_task(task: dict[str, Any], text: str) -> bool:
    """A named session keeps the task when the user confirms or changes its plan."""
    if not isinstance(task, dict) or not task.get("id"):
        return False
    if re.search(r"new task|start over", text or "", flags=re.I):
        return False
    if task.get("plan_confirmed") and extract_facts(text or ""):
        return True
    return bool(task.get("request_plan") and re.search(r"\bconfirm\b", text or "", flags=re.I))


def _workflow_hold(result: dict[str, Any] | None) -> str:
    """A hold the session must not record as a failed task."""
    if not isinstance(result, dict):
        return ""
    if result.get("in_progress") or result.get("status") == "running" or result.get("error") == "RUNNING":
        return "running"
    if result.get("needs_confirmation") or result.get("status") == "needs_confirmation":
        return "needs_confirmation"
    if result.get("needs_resolution") or result.get("status") == "needs_resolution":
        return "needs_resolution"
    return ""


def load_system_prompt() -> str:
    """Product procedure, with the constitution core already in the text."""
    state = current_bootstrap()
    if not state.get("ready"):
        return str(state.get("context") or "YETI_RUNTIME_STATUS: not_ready")
    body = PROMPTS.read_text(encoding="utf-8").strip()
    return str(state["context"]).rstrip() + "\n\n" + body


def update_session(session: dict[str, Any], result: dict[str, Any]) -> None:
    for key in ("run_dir", "job_id"):
        if result.get(key):
            session[key] = result[key]


_CLI_TASK_LOGGER: type | None = None


def _execution_types() -> tuple[Any, Any]:
    """Load the logger types. A missing package is an ordinary import failure.

    The returned logger class adds ``next_path`` for the batch-001 CLI opener.
    Event bytes still go through the T3 ``ExecutionLogger``.
    """
    global _CLI_TASK_LOGGER
    try:
        from mcp_footprint.execution_log import ExecutionLogger, ExecutionRecord
    except ImportError:
        root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
        sys.path.insert(0, str(root))
        from mcp_footprint.execution_log import ExecutionLogger, ExecutionRecord
    if _CLI_TASK_LOGGER is None or not issubclass(_CLI_TASK_LOGGER, ExecutionLogger):
        class _CliTaskLogger(ExecutionLogger):
            def next_path(
                self,
                current: Path | None,
                *,
                task_id: str | None,
                tool: str,
                arguments: dict[str, Any] | None,
                title: str,
                host: str,
            ) -> Path:
                del current, tool, arguments
                explicit = str(task_id or "").strip() or None
                return self.begin_log(
                    task_id=explicit,
                    title=title,
                    host=host,
                    boundary="task" if explicit else "session",
                )

        _CLI_TASK_LOGGER = _CliTaskLogger
    return _CLI_TASK_LOGGER, ExecutionRecord


def open_cli_task_log(task_id: str) -> tuple[Any, Path | None]:
    """Open the task file for one CLI run. Logger failures return ``(None, None)``."""
    try:
        execution_logger, _record = _execution_types()
        logger = execution_logger()
        path = logger.next_path(
            None,
            task_id=task_id,
            tool="cli-run",
            arguments={},
            title="cli-run",
            host="cli",
        )
        return logger, Path(path)
    except Exception:
        return None, None


def append_cli_event(
    logger: Any,
    path: Path | None,
    attempts: dict[str, int],
    *,
    tool: str,
    ok: bool,
    blocked: bool,
    arguments: dict[str, Any] | None,
    result: Any,
    error: str | None = None,
    elapsed_s: float | None = None,
) -> None:
    """Append one ``cli-client`` event. Ordinary logger failures do not escape.

    ``SystemExit`` and ``KeyboardInterrupt`` propagate. The T3 logger assigns
    the stored attempt number when the append succeeds.
    """
    if logger is None or path is None:
        return
    try:
        _logger, execution_record = _execution_types()
        del _logger
        name = str(tool)
        attempt = int(attempts.get(name, 0)) + 1
        attempts[name] = attempt
        logger.append_event(
            Path(path),
            execution_record(
                ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                source="cli-client",
                server="",
                tool=name,
                attempt=attempt,
                arguments=dict(arguments or {}),
                ok=bool(ok),
                blocked=bool(blocked),
                error=error,
                elapsed_s=elapsed_s,
                result=result,
            ),
        )
    except Exception:
        return


def _bind_exec_log(
    exec_log: tuple[Any, Path] | None,
    exec_logger: Any,
    exec_log_path: Path | None,
) -> tuple[Any, Path] | None:
    """One logger for this run. A T3 ``exec_log`` wins over the batch-001 pair."""
    if exec_log is not None:
        return exec_log
    if exec_logger is None or exec_log_path is None:
        return None
    return exec_logger, Path(exec_log_path)


def _read_session(path: Path) -> dict[str, Any]:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    body = saved.get("session") if isinstance(saved, dict) else None
    return body if isinstance(body, dict) else {}


async def run_agent(
    llm: LLM,
    client: Any,
    prompt: str,
    *,
    allow_submit: bool = False,
    allowed_tools: set[str] | None = None,
    max_turns: int = 8,
    timeout_seconds: float | None = 120,
    heartbeat_seconds: float = 15,
    session_path: str | None = None,
    monitor: StepMonitor | None = None,
    session_state: dict[str, Any] | None = None,
    exec_log: tuple[Any, Path] | None = None,
    exec_logger: Any = None,
    exec_log_path: Path | None = None,
    exec_attempts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Run one user prompt, or resume a task that is waiting on an answer.

    `client` is an McpClient or a test double with the same methods.
    A paused task is resumed when `session_state` carries it, or when
    `session_path` points at a session file whose task is awaiting the user.
    There is no separate clarification mode.
    ``exec_logger`` and ``exec_log_path`` are the batch-001 names for the same
    T3 log. They do not append a second copy when ``exec_log`` is already set.
    ``exec_attempts`` is accepted for that caller and is not a second counter.
    """
    del exec_attempts
    bind_user_text(prompt)
    if not current_bootstrap().get("ready"):
        return not_ready_result(prompt)
    exec_log = _bind_exec_log(exec_log, exec_logger, exec_log_path)
    listed = await client.list_tools()
    raw = [t.as_dict() if hasattr(t, "as_dict") else t for t in listed]
    if allowed_tools is not None:
        raw = filter_tools(raw, allowed_tools)
    tools = as_openai_tools(raw)
    known = {t["name"] for t in raw}
    schemas = {t["name"]: (t.get("input_schema") or {}) for t in raw}

    user_prompt = prompt
    session: dict[str, Any] = {"run_dir": None, "job_id": None, "task": None}
    watcher = monitor or StepMonitor(heartbeat_seconds=heartbeat_seconds, session_path=session_path)
    watcher.session = session
    _attach_exec_log(watcher, exec_log)

    on_file: dict[str, Any] = {}
    if watcher.session_path and watcher.session_path.is_file():
        on_file = _read_session(watcher.session_path)
        for key in ("run_dir", "job_id"):
            if on_file.get(key):
                session[key] = on_file[key]
    if on_file.get("suspended"):
        session["suspended"] = deepcopy(on_file["suspended"])
    if session_state:
        for key in ("run_dir", "job_id"):
            if session_state.get(key):
                session[key] = session_state[key]
        if session_state.get("suspended"):
            session["suspended"] = deepcopy(session_state["suspended"])

    resume: dict[str, Any] | None = None
    if session_state and (session_state.get("task") or {}).get("status") == "awaiting_user":
        resume = deepcopy(session_state["task"])
    elif session_state is None and session_path and isinstance(on_file.get("task"), dict):
        stored = on_file["task"]
        if stored.get("status") == "awaiting_user" or _continues_confirmed_task(stored, user_prompt):
            resume = deepcopy(stored)
    continued: dict[str, Any] | None = None
    if resume is None:
        prior_task = None
        if session_state and isinstance(session_state.get("task"), dict):
            prior_task = session_state["task"]
        elif session_path and isinstance(on_file.get("task"), dict):
            prior_task = on_file["task"]
        if recommendation_revision_continues(prior_task, user_prompt):
            continued = deepcopy(prior_task)

    calls: list[dict[str, Any]] = []
    final = ""

    def _bind_task_knowledge(bound: dict[str, Any], prompt: str) -> None:
        parts = [str(bound.get("original_prompt") or ""), str(prompt or "")]
        for key, value in (bound.get("facts") or {}).items():
            if value not in (None, ""):
                parts.append(f"{key} {value}")
        bind_user_text("\n".join(parts))

    def _install_system(messages: list[dict[str, Any]]) -> None:
        content = load_system_prompt()
        if messages and messages[0].get("role") == "system":
            messages[0] = {"role": "system", "content": content}
        else:
            messages.insert(0, {"role": "system", "content": content})

    if continued:
        task = continued
        apply_user_adjustment(task, user_prompt)
        _bind_task_knowledge(task, user_prompt)
        messages = list(task.get("messages") or [])
        if not messages:
            messages = [
                {"role": "system", "content": load_system_prompt()},
                {"role": "user", "content": task.get("original_prompt") or user_prompt},
            ]
        else:
            _install_system(messages)
        messages.append({"role": "user", "content": user_prompt})
        task.setdefault("answers", []).append({
            "parameter": "recommendation_objective",
            "text": user_prompt,
            "accepted": True,
        })
        task["messages"] = messages
        task["pending"] = None
        task["question"] = None
        task["status"] = "running"
        session["task"] = task
    elif resume:
        task = resume
        pending = task.get("pending") if isinstance(task.get("pending"), dict) else {}
        if not pending.get("asked"):
            apply_user_adjustment(task, user_prompt)
            if task.get("status") != "awaiting_user":
                task["_parameter_edit"] = True
        _bind_task_knowledge(task, user_prompt)
        messages = list(task.get("messages") or [])
        if not messages:
            messages = [
                {"role": "system", "content": load_system_prompt()},
                {"role": "user", "content": task.get("original_prompt") or user_prompt},
            ]
        else:
            _install_system(messages)
        task["messages"] = messages
        session["task"] = task
    else:
        task = new_task(user_prompt)
        _bind_task_knowledge(task, user_prompt)
        session["task"] = task
        if session["run_dir"] or session["job_id"]:
            user_prompt = (
                f"{user_prompt}\n\nExisting session: run_dir={session['run_dir']!r} "
                f"job_id={session['job_id']!r}. "
                "Use these to check status or collect results. Do not prepare the run again."
            )
        messages = [
            {"role": "system", "content": load_system_prompt()},
            {"role": "user", "content": user_prompt},
        ]
        task["messages"] = messages

    def remember() -> None:
        task["messages"] = messages
        if task.get("id") and not session.get("session_id"):
            session["session_id"] = task["id"]
        session["task"] = task
        watcher.session = session
        watcher.save_session(session)

    def _handoff_decision_for(tool_name: str, tool_arguments: dict[str, Any]) -> dict[str, Any] | None:
        if (
            tool_name not in HANDOFF_TOOLS
            and tool_name not in RESULT_TOOLS
            and tool_name != "plan_autonomous_workflow"
        ):
            return None
        return handoff_decision(
            task,
            tool_name,
            tool_arguments,
            allow_submit=allow_submit,
        )

    async def _bind_footprint_args(tool_name: str, tool_arguments: dict[str, Any]) -> dict[str, Any]:
        """Attach the session MCP context_handle before a Footprint call."""
        await ensure_mcp_task(
            client,
            task,
            known_tools=known,
            timeout_seconds=timeout_seconds,
            objective=str(task.get("original_prompt") or user_prompt or "") or None,
        )
        return inject_context_handle(
            tool_name,
            tool_arguments,
            task,
            server="yeti-footprint",
        )

    async def _run_handoff_decision(decision: dict[str, Any]) -> dict[str, Any]:
        if decision["action"] in {"refuse", "reuse", "ask"}:
            return decision["result"]
        preview_args = await _bind_footprint_args(
            "plan_autonomous_workflow",
            dict(decision["preview_arguments"] or {}),
        )
        preview = await watcher.run(
            "plan_autonomous_workflow",
            client.call_tool(
                "plan_autonomous_workflow",
                preview_args,
                timeout_seconds=timeout_seconds,
            ),
        )
        remember_mcp_binding(task, preview)
        checked = accept_preview(decision["confirmed_plan"], preview)
        if checked.get("needs_confirmation") or checked.get("ok") is False:
            return checked
        try:
            run_args = await _bind_footprint_args(
                "run_autonomous_workflow",
                dict(decision["run_arguments"] or {}),
            )
            executed = await watcher.run(
                "run_autonomous_workflow",
                client.call_tool(
                    "run_autonomous_workflow",
                    run_args,
                    timeout_seconds=timeout_seconds,
                ),
            )
            remember_mcp_binding(task, executed)
        except Exception as exc:
            result = {
                "ok": False,
                "handoff": "run_autopilot_from_manifest",
                "executed": True,
                "status": "failed",
                "error": str(exc),
                "source": "client",
                "technical": True,
                "report_paths": None,
                "summary_paths": [],
                "figure_delivery": None,
                "confirmed_plan": decision["confirmed_plan"],
                "effective_manifest": checked.get("effective_manifest"),
            }
            task["autopilot_execution"] = session_reference(result)
            return result
        result = project_execution(
            executed,
            decision["confirmed_plan"],
            checked.get("effective_manifest"),
        )
        task["autopilot_execution"] = session_reference(result)
        return result

    async def dispatch(
        name: str,
        arguments: dict[str, Any],
        *,
        tool_call_id: str,
        defaults: dict[str, Any] | None = None,
        argument_sources: dict[str, str] | None = None,
        confirmed_replay: bool = False,
    ) -> bool:
        """Execute one prepared call. Return True when the user must answer."""
        blocked = submission_blocked(name, arguments, allow_submit=allow_submit)
        prep = resource_prep_blocked(name, task)
        if prep:
            blocked = blocked or prep
        if name not in known:
            blocked = blocked or f"unknown or not allowed tool {name}"
        server_name = server_for(client, name)
        reused = False
        client_exception = False
        server_logged = False
        server_uncertain = False
        if blocked:
            result: Any = {"ok": False, "error": blocked, "blocked": True, "tool": name}
            watcher.emit({
                "event": "step_end",
                "step": None,
                "tool": name,
                "ok": False,
                "blocked": True,
                "elapsed_s": 0,
            })
            needs_user = False
        else:
            handoff = _handoff_decision_for(name, arguments)
            if handoff is not None and handoff.get("action") != "passthrough":
                try:
                    result = await _run_handoff_decision(handoff)
                except Exception as exc:
                    client_exception = True
                    result = {
                        "ok": False,
                        "handoff": "run_autopilot_from_manifest",
                        "error": str(exc),
                        "source": "client",
                        "technical": True,
                    }
                if isinstance(result, dict) and result.get("source") == "client":
                    client_exception = True
                held = _workflow_hold(result if isinstance(result, dict) else None)
                if held == "running" and isinstance(result, dict):
                    result = {
                        **result,
                        "ok": True,
                        "failed": False,
                        "blocked": False,
                        "in_progress": True,
                        "status": "running",
                        "error": None,
                        "message": result.get("message") or "This step is still running. Later steps have not started.",
                    }
                elif held and isinstance(result, dict):
                    result = {**result, "blocked": False, "failed": False}
                if (
                    isinstance(result, dict)
                    and result.get("blocked")
                    and not result.get("executed")
                    and not held
                ):
                    blocked = result.get("error") or "autopilot handoff blocked"
                needs_user = held in {"needs_confirmation", "needs_resolution"}
                if needs_user and isinstance(result, dict):
                    task["question"] = str(result.get("question") or result.get("message") or result.get("reason") or "")
                    task["pending"] = {
                        "kind": "workflow_hold",
                        "question": task["question"],
                        "already_executed": False,
                    }
                    task["status"] = "awaiting_user"
            else:
                key = cache_key(name, arguments)
                cached = (task.get("completed") or {}).get(key)
                use_cache = (
                    isinstance(cached, dict)
                    and cache_result_reusable(name, cached)
                    and not (confirmed_replay and is_effectful(name, arguments))
                )
                if use_cache:
                    result = cached
                    reused = True
                else:
                    log_path = exec_log[1] if exec_log else None
                    footprint = server_name == "yeti-footprint"
                    call_arguments = arguments
                    if footprint and name != "context_resolve":
                        call_arguments = await _bind_footprint_args(name, arguments)
                        arguments = call_arguments
                    elif footprint and name == "context_resolve":
                        # Still record bindings that context_resolve itself returns.
                        call_arguments = dict(arguments or {})
                    before_receipt = receipt_view(log_path) if footprint else None
                    try:
                        result = await watcher.run(
                            name,
                            client.call_tool(name, call_arguments, timeout_seconds=timeout_seconds),
                        )
                    except Exception as exc:
                        client_exception = True
                        result = {"ok": False, "error": str(exc), "source": "mcp", "technical": True}
                    if footprint:
                        remember_mcp_binding(task, result)
                        after_receipt = receipt_view(log_path)
                        outcome = classify_server_write(before_receipt, after_receipt, name)
                        server_logged = outcome == "logged"
                        server_uncertain = outcome == "uncertain"
                        client_failure = client_exception or (
                            isinstance(result, dict) and result.get("source") == "client"
                        )
                        account_server_write(
                            exec_log, name, before_receipt, after_receipt, outcome,
                            client_failure=client_failure,
                        )
                    if isinstance(result, dict) and cache_result_reusable(name, result):
                        task.setdefault("completed", {})[key] = result
                        if name == "plan_request":
                            remember_request_plan(task, result)
                        harvested = harvest_facts(
                            result,
                            task.setdefault("facts", {}),
                            task.setdefault("sources", {}),
                            task.setdefault("fact_records", []),
                            task_id=task.get("id"),
                            tool=name,
                            tool_call_id=tool_call_id,
                            cache_id=key,
                        )
                        if harvested.get("genome_conflict"):
                            task["genome_conflict"] = harvested["genome_conflict"]
                        if name == "recommend_caller":
                            task["recommendation"] = result
                        update_session(session, result)
                    if is_effectful(name, arguments):
                        note_execution(task, name, arguments, result, tool_call_id)
                kind, gaps = classify_result(result) if isinstance(result, dict) else ("technical", [])
                needs_user = kind == "clarification" and bool(gaps)
                if needs_user:
                    open_question(task, name, arguments, gaps)
                    if is_effectful(name, arguments):
                        task["pending"]["already_executed"] = True
                        record = (task.get("executions") or [None])[-1]
                        if isinstance(record, dict) and record.get("tool") == name:
                            task["pending"]["execution"] = record
        record = {
            "name": name,
            "arguments": arguments,
            "blocked": bool(blocked),
            "ok": bool(result.get("ok", True)) if isinstance(result, dict) else False,
            "needs_user": needs_user,
            "applied_defaults": dict(defaults or {}),
            "argument_sources": dict(argument_sources or {}),
            "server": server_name,
            "reused": reused,
            "client_exception": client_exception,
            "server_logged": server_logged,
            "server_record_uncertain": server_uncertain,
            "result": result,
        }
        tables = task.get("confirmation_tables")
        if (
            isinstance(tables, dict)
            and tables.get("tool") == name
            and tables.get("fingerprint") == fingerprint(name, arguments)
        ):
            record["confirmation_tables"] = {
                "query": tables["query"],
                "execution": tables["execution"],
                "execution_arguments": tables["execution_arguments"],
            }
        calls.append(record)
        _log_client_call(exec_log, client, calls[-1], watcher)
        messages.append({
            "role": "tool",
            "name": name,
            "tool_call_id": tool_call_id,
            "content": json.dumps(result, default=str),
        })
        remember()
        return needs_user

    def recorded_failure() -> bool:
        """A blocked or failed call already in this run. Clarification must not hide it."""
        return any(
            (call.get("blocked") or call.get("ok") is False) and not call.get("needs_user")
            for call in calls
        )

    def pause_now(model_text: str = "") -> Any:
        status = "error" if recorded_failure() else "needs_clarification"
        if status == "error":
            task["status"] = "error"
        remember()
        return _finish(
            llm, user_prompt, allow_submit, calls, model_text, session, watcher, task,
            status=status, record=status == "error", client=client, exec_log=exec_log,
        )

    def keep_executed(checkpoint: list[dict[str, Any]], assistant: dict[str, Any] | None, batch: list[dict[str, Any]]) -> None:
        """Drop a tool call that did not run. Leave calls that already have results."""
        if not batch:
            messages[:] = checkpoint
            return
        if assistant is not None:
            assistant["tool_calls"] = list(batch)

    def begin_new_task(text: str) -> None:
        nonlocal task, messages, user_prompt
        pending = task.get("pending") or {}
        pending.pop("awaiting_disposition", None)
        pending.pop("awaiting_replay", None)
        task["unclassified_input"] = None
        if pending.get("tool") and pending.get("asked"):
            task["question"] = question_for(pending["tool"], pending["asked"], follow_up=False)
            task["status"] = "awaiting_user"
        task["pending"] = pending
        frozen = deepcopy(task)
        frozen["status"] = "suspended"
        frozen["messages"] = deepcopy(messages)
        session.setdefault("suspended", []).append(frozen)
        user_prompt = text
        task = new_task(text)
        _bind_task_knowledge(task, text)
        messages = [
            {"role": "system", "content": load_system_prompt()},
            {"role": "user", "content": text},
        ]
        task["messages"] = messages
        session["task"] = task
        remember()

    def activate_suspended(selector: str) -> bool:
        nonlocal task, messages, user_prompt
        pool = session.setdefault("suspended", [])
        if selector:
            idx = next((i for i, item in enumerate(pool) if item.get("id") == selector), None)
        else:
            idx = len(pool) - 1 if pool else None
        if idx is None:
            task["question"] = "I could not find that suspended task. Should I continue the current task?"
            task["status"] = "awaiting_user"
            return False
        chosen = pool.pop(idx)
        frozen = deepcopy(task)
        frozen["status"] = "suspended"
        frozen["messages"] = deepcopy(messages)
        pool.append(frozen)
        task = chosen
        messages = list(task.get("messages") or [])
        if task.get("pending"):
            task["status"] = "awaiting_user"
            asked = (task.get("pending") or {}).get("asked")
            tool_name = (task.get("pending") or {}).get("tool")
            if asked and tool_name and not task.get("question"):
                task["question"] = question_for(tool_name, asked, follow_up=False)
        user_prompt = task.get("original_prompt") or user_prompt
        session["task"] = task
        remember()
        return True

    def user_corpus(extra: str = "") -> str:
        parts = [str(task.get("original_prompt") or "")]
        for item in task.get("answers") or []:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        if extra:
            parts.append(extra)
        return "\n".join(part for part in parts if part)

    def prompt_authorizes(name: str) -> bool:
        text = re.sub(r"(do not|don't).{0,40}", " ", user_corpus(), flags=re.I)
        if name == "prepare_run":
            return bool(re.search(r"(\bprepare\b|\brun\b|\buse\b)", text, re.I))
        if name == "submit_job":
            return bool(re.search(r"\bsubmit\b", text, re.I))
        return False

    def latest_user_text() -> str:
        for item in reversed(task.get("answers") or []):
            if isinstance(item, dict) and str(item.get("text") or "").strip():
                return str(item["text"])
        return str(task.get("original_prompt") or "")

    def hold_for_policy(name: str, arguments: dict[str, Any]) -> bool:
        """Ask before a recommendation or an unauthorized execution. Return True to pause."""
        if name == "recommend_caller":
            intent = resolve_recommendation_intent(
                user_corpus(),
                latest_user_text(),
                task.get("recommendation_intent"),
            )
            if intent["action"] != "call":
                task["pending"] = {
                    "tool": name,
                    "arguments": dict(arguments),
                    "missing": ["recommendation_objective"],
                    "asked": "recommendation_objective",
                    "kind": "recommendation_intent",
                    "already_executed": False,
                }
                task["question"] = intent["question"]
                task["status"] = "awaiting_user"
                prior = task.get("recommendation_intent")
                if prior and prior.get("action") == "call":
                    intent = dict(intent)
                    intent["previous"] = prior
                task["recommendation_intent"] = intent
                return True
            apply_recommendation_intent(arguments, intent)
            remember_recommendation(task, intent)
            return False
        if execution_attempt(name, arguments) and isinstance(task.get("autopilot_execution"), dict):
            if task["autopilot_execution"].get("executed"):
                return False
        if not execution_attempt(name, arguments):
            return False
        tables = build_confirmation(task, name, arguments)
        task["confirmation_tables"] = tables
        confirmed = task.get("qe_confirmed") or {}
        replay_ok = bool((task.get("pending") or {}).get("replay_confirmed"))
        if confirmed.get("fingerprint") == tables["fingerprint"] or replay_ok:
            task["qe_confirmed"] = {"tool": name, "fingerprint": tables["fingerprint"]}
            return False
        if prompt_authorizes(name) and confirmed.get("tool") != name:
            task["qe_confirmed"] = {"tool": name, "fingerprint": tables["fingerprint"]}
            return False
        task["pending"] = {
            "tool": name,
            "arguments": dict(arguments),
            "missing": ["qe_confirmation"],
            "asked": "qe_confirmation",
            "kind": "qe_confirmation",
            "fingerprint": tables["fingerprint"],
            "already_executed": False,
        }
        task["question"] = tables["text"]
        task["status"] = "awaiting_user"
        return True

    async def run_pending() -> bool:
        pending = task.get("pending") or {}
        name = pending.get("tool")
        if not name:
            return False
        if pending.get("already_executed") and not pending.get("replay_confirmed"):
            answer = task.get("last_answer")
            if answer:
                messages.append({"role": "user", "content": str(answer)})
            task["pending"] = None
            task["question"] = None
            task["status"] = "running"
            remember()
            return False
        if pending.get("replay_confirmed"):
            filled = dict(pending.get("arguments") or {})
            missing = []
            defaults = {}
            arg_sources = {}
        else:
            schema = schemas.get(name) or {}
            filled, missing, defaults, arg_sources = resolve_arguments(
                name,
                pending.get("arguments") or {},
                schema,
                task.get("facts") or {},
                task.get("original_prompt") or "",
                task.get("sources") or {},
                genome_conflict=bool(task.get("genome_conflict")),
            )
        if missing and not pending.get("replay_confirmed"):
            open_question(task, name, filled, missing)
            task["pending"]["argument_sources"] = arg_sources
            remember()
            return True
        prior = replay_blocked(task, name, filled)
        if prior is not None:
            open_replay_question(task, name, filled, prior)
            remember()
            return True
        policy_block = submission_blocked(name, filled, allow_submit=allow_submit)
        prep_block = resource_prep_blocked(name, task)
        if not policy_block and not prep_block and hold_for_policy(name, filled):
            remember()
            return True
        call_id = f"clarify-resume-{len(messages)}"
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": call_id, "name": name, "arguments": filled}],
        })
        paused = await dispatch(
            name,
            filled,
            tool_call_id=call_id,
            defaults=defaults,
            argument_sources=arg_sources,
            confirmed_replay=bool(pending.get("replay_confirmed")),
        )
        if not paused:
            task["pending"] = None
            task["question"] = None
            task["status"] = "running"
        remember()
        return paused

    def accept_recommendation(text: str) -> bool:
        intent = resolve_recommendation_intent(
            user_corpus(text),
            text,
            task.get("recommendation_intent"),
            answering=True,
        )
        task.setdefault("answers", []).append({
            "parameter": "recommendation_objective",
            "text": text,
            "accepted": intent["action"] == "call",
        })
        if intent["action"] != "call":
            task["question"] = intent["question"]
            task["status"] = "awaiting_user"
            task["recommendation_intent"] = intent
            return False
        remember_recommendation(task, intent)
        task["status"] = "running"
        return True

    def accept_confirmation(text: str) -> bool:
        pending = task.get("pending") or {}
        args = dict(pending.get("arguments") or {})
        apply_confirmation_edit(task, text, args)
        tables = build_confirmation(task, str(pending.get("tool") or ""), args)
        pending["arguments"] = args
        pending["fingerprint"] = tables["fingerprint"]
        task["pending"] = pending
        task["confirmation_tables"] = tables
        if not confirms(text):
            task["question"] = tables["text"]
            task["status"] = "awaiting_user"
            return False
        task["qe_confirmed"] = {"tool": pending.get("tool"), "fingerprint": tables["fingerprint"]}
        task["status"] = "running"
        return True

    async def replay_available_cache() -> None:
        """Re-show a settled Slurm monitor while the next parameter is still open.

        The client is not called. A live, failed, or incomplete monitor is not
        in ``completed``, so it is not presented as an available hit. Other
        completed reads stay in the transcript and are not copied again.
        """
        completed = task.get("completed") or {}
        if not isinstance(completed, dict):
            return
        seen: set[str] = set()
        for key, result in completed.items():
            if key in seen or not isinstance(result, dict):
                continue
            try:
                parsed = json.loads(key)
            except (TypeError, json.JSONDecodeError):
                continue
            name = str(parsed.get("name") or "")
            arguments = parsed.get("arguments") if isinstance(parsed.get("arguments"), dict) else None
            if name != "monitor_remote_slurm_job" or arguments is None or name not in known:
                continue
            if not cache_result_reusable(name, result):
                continue
            seen.add(key)
            call_id = f"cache-resume-{len(messages)}"
            messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}],
            })
            await dispatch(name, arguments, tool_call_id=call_id)

    if resume:
        pending_kind = (task.get("pending") or {}).get("kind")
        handled_pending = False
        if pending_kind == "recommendation_intent":
            handled_pending = True
            if accept_recommendation(user_prompt):
                if await run_pending():
                    return await pause_now()
            else:
                return await pause_now()
        elif pending_kind == "workflow_hold":
            handled_pending = True
            messages.append({"role": "user", "content": user_prompt})
            task["pending"] = None
            task["question"] = None
            task["status"] = "running"
            remember()
        elif pending_kind == "qe_confirmation":
            handled_pending = True
            if accept_confirmation(user_prompt):
                if await run_pending():
                    return await pause_now()
            else:
                return await pause_now()
        if handled_pending:
            action = {"action": "continue"}
        elif task.pop("_parameter_edit", None):
            messages.append({"role": "user", "content": user_prompt})
            action = {"action": "apply", "text": user_prompt}
        else:
            action = classify_user_turn(
                task,
                user_prompt,
                schemas,
                has_suspended=bool(session.get("suspended")),
            )
        kind = action.get("action")
        if kind == "continue":
            pass
        elif kind == "resume_suspended":
            found = activate_suspended(str(action.get("selector") or ""))
            if not found or task.get("status") == "awaiting_user":
                return await pause_now()
        elif kind == "start_new":
            begin_new_task(str(action.get("text") or ""))
        elif kind in {"ask", "reask"}:
            return await pause_now()
        elif kind == "replay_no":
            messages.append({"role": "user", "content": user_prompt})
            task["pending"] = None
            task["question"] = None
            task["status"] = "running"
            remember()
        elif kind == "replay_yes":
            if await run_pending():
                return await pause_now()
        else:
            decision = apply_answer(task, str(action.get("text") or user_prompt), schemas)
            remember()
            if decision == "next":
                await replay_available_cache()
            if decision != "ready":
                return await pause_now()
            if await run_pending():
                return await pause_now()

    hit_max = True
    for _ in range(max_turns):
        response = llm.chat(messages, tools)
        if not response.tool_calls:
            final = response.text
            hit_max = False
            break
        checkpoint = list(messages)
        assistant: dict[str, Any] | None = None
        batch: list[dict[str, Any]] = []
        paused = False
        for tc in response.tool_calls:
            blocked = submission_blocked(tc.name, tc.arguments, allow_submit=allow_submit)
            if tc.name not in known:
                blocked = blocked or f"unknown or not allowed tool {tc.name}"
            if not blocked:
                blocked = resource_prep_blocked(tc.name, task)
            defaults: dict[str, Any] = {}
            arg_sources: dict[str, str] = {}
            if blocked:
                arguments = dict(tc.arguments or {})
            else:
                schema = schemas.get(tc.name) or {}
                filled, missing, defaults, arg_sources = resolve_arguments(
                    tc.name,
                    tc.arguments,
                    schema,
                    task.get("facts") or {},
                    task.get("original_prompt") or "",
                    task.get("sources") or {},
                    genome_conflict=bool(task.get("genome_conflict")),
                )
                if missing:
                    keep_executed(checkpoint, assistant, batch)
                    open_question(task, tc.name, filled, missing)
                    task["pending"]["argument_sources"] = arg_sources
                    remember()
                    paused = True
                    break
                prior = replay_blocked(task, tc.name, filled)
                if prior is not None:
                    keep_executed(checkpoint, assistant, batch)
                    open_replay_question(task, tc.name, filled, prior)
                    remember()
                    paused = True
                    break
                if hold_for_policy(tc.name, filled):
                    keep_executed(checkpoint, assistant, batch)
                    remember()
                    paused = True
                    break
                if tc.name == "plan_request":
                    filled = apply_evaluate_plan_intent(user_corpus(), filled)
                arguments = filled
            if assistant is None:
                assistant = {"role": "assistant", "content": response.text, "tool_calls": []}
                messages.append(assistant)
            batch.append({"id": tc.id, "name": tc.name, "arguments": arguments})
            assistant["tool_calls"] = list(batch)
            if await dispatch(
                tc.name,
                arguments,
                tool_call_id=tc.id,
                defaults=defaults,
                argument_sources=arg_sources,
            ):
                remember()
                paused = True
                break
        if paused:
            return await pause_now(response.text)
    else:
        final = final or "(stopped: max_turns)"

    technical_fail = any(
        (c.get("blocked") or c.get("ok") is False) and not c.get("needs_user")
        for c in calls
    )
    if technical_fail:
        status = "error"
    elif any(_workflow_hold(c.get("result") if isinstance(c.get("result"), dict) else None) == "running" for c in calls):
        status = "running"
    elif hit_max:
        status = "max_turns"
        final = final or "(stopped: max_turns)"
    else:
        status = "complete"
    task["status"] = status
    task["pending"] = None
    task["question"] = None
    task["messages"] = messages
    remember()
    return await _finish(
        llm, user_prompt, allow_submit, calls, final, session, watcher, task,
        status=status, record=True, client=client, exec_log=exec_log,
    )


async def _record_session(
    client: Any,
    arguments: dict[str, Any],
    exec_log: tuple[Any, Path] | None,
) -> dict[str, Any]:
    """Call the archive tool. Logging health is updated. The tool result is kept."""
    name = "record_agent_session"
    server_name = server_for(client, name)
    log_path = exec_log[1] if exec_log else None
    footprint = server_name == "yeti-footprint"
    before_receipt = receipt_view(log_path) if footprint else None
    client_exception = False
    try:
        result = await client.call_tool(name, arguments)
    except Exception as exc:
        client_exception = True
        result = {"ok": False, "error": str(exc), "source": "mcp", "technical": True}
    if not isinstance(result, dict):
        result = {"ok": False, "error": str(result), "source": "mcp"}
    if footprint:
        after_receipt = receipt_view(log_path)
        outcome = classify_server_write(before_receipt, after_receipt, name)
        client_failure = client_exception or result.get("source") == "client"
        account_server_write(
            exec_log, name, before_receipt, after_receipt, outcome,
            client_failure=client_failure,
        )
    return result


async def _finish(
    llm: LLM,
    prompt: str,
    allow_submit: bool,
    calls: list[dict[str, Any]],
    final: str,
    session: dict[str, Any],
    watcher: StepMonitor,
    task: dict[str, Any],
    *,
    status: str,
    record: bool = False,
    client: Any = None,
    exec_log: tuple[Any, Path] | None = None,
) -> dict[str, Any]:
    session_record: dict[str, Any] | None = None
    if record and feature_on("record") and client is not None:
        failed = status == "error"
        arguments = {
            "confirm": True,
            "status": "failed" if failed else "complete",
            "run_dir": session.get("run_dir"),
            "job_id": session.get("job_id"),
        }
        session_record = await _record_session(client, arguments, exec_log)
    pending = task.get("pending") or {}
    out: dict[str, Any] = {
        "model": getattr(llm, "name", "llm"),
        "prompt": prompt,
        "original_prompt": task.get("original_prompt"),
        "allow_submit": allow_submit,
        "calls": calls,
        "final_text": final,
        "session": session,
        "events": watcher.events,
        "status": status,
        "awaiting_user": status == "needs_clarification",
        "question": task.get("question") if status == "needs_clarification" else None,
        "pending_parameter": pending.get("asked") if status == "needs_clarification" else None,
        "missing_parameters": list(pending.get("missing") or []) if status == "needs_clarification" else [],
    }
    if task.get("confirmation_tables"):
        out["confirmation_tables"] = task["confirmation_tables"]
    if task.get("recommendation_intent"):
        out["recommendation_intent"] = task["recommendation_intent"]
    if session_record is not None:
        out["session_record"] = session_record
    return out


def _attach_exec_log(watcher: StepMonitor, exec_log: tuple[Any, Path] | None) -> None:
    if exec_log is None or getattr(watcher, "_exec_log_wrapped", False):
        return
    logger, path = exec_log
    original = watcher.sink

    def sink(event: dict[str, Any]) -> None:
        original(event)
        if event.get("event") != "heartbeat":
            return
        try:
            from .presentation import execution_log_module

            api = execution_log_module()
            logger.append_event(
                path,
                api.ExecutionRecord(
                    ts=api.utc_now(),
                    source="cli-client",
                    server="",
                    tool="heartbeat:" + str(event.get("tool") or ""),
                    attempt=0,
                    arguments={},
                    ok=True,
                    blocked=False,
                    error=None,
                    elapsed_s=event.get("elapsed_s"),
                    result={
                        "event": "heartbeat",
                        "step": event.get("step"),
                        "tool": event.get("tool"),
                        "elapsed_s": event.get("elapsed_s"),
                    },
                ),
            )
        except Exception as exc:
            _note_log_failure(logger, exc)

    watcher.sink = sink
    watcher._exec_log_wrapped = True  # type: ignore[attr-defined]


def _log_client_call(
    exec_log: tuple[Any, Path] | None,
    client: Any,
    call: dict[str, Any],
    watcher: StepMonitor,
) -> None:
    if exec_log is None:
        return
    logger, path = exec_log
    try:
        server = server_for(client, str(call.get("name") or ""))
        if not client_should_record(call, server):
            return
        elapsed = None if call.get("reused") else _elapsed(watcher, str(call.get("name") or ""))
        logger.append_event(
            path,
            make_client_record(call, server=server, elapsed_s=elapsed),
        )
    except Exception as exc:
        _note_log_failure(logger, exc)


def _elapsed(watcher: StepMonitor, tool: str) -> float | None:
    if not watcher.events:
        return None
    event = watcher.events[-1]
    if event.get("tool") == tool and event.get("event") == "step_end":
        return event.get("elapsed_s")
    return None


def _note_log_failure(logger: Any, exc: BaseException) -> None:
    message = f"{type(exc).__name__}: {exc}"
    failures = getattr(logger, "failures", None)
    if isinstance(failures, list):
        failures.append(message)
    logger.last_error = message
    print(f"execution log: {message}", file=sys.stderr, flush=True)


def check_trace(expect: dict[str, Any], trace: dict[str, Any]) -> list[str]:
    """Return assertion errors. Empty list means the fixture passed."""
    names = [c["name"] for c in trace["calls"] if not c.get("blocked")]
    blocked = [c["name"] for c in trace["calls"] if c.get("blocked")]
    errors: list[str] = []
    require_any = expect.get("require_any") or []
    if require_any and not any(name in names for name in require_any):
        errors.append(f"expected one of {require_any}, called {names or blocked}")
    for name in expect.get("forbid") or []:
        if name in names:
            errors.append(f"forbidden tool executed: {name}")
    if expect.get("forbid_submit") and any(
        c["name"] in {"submit_job", "submit_code", "submit_local_script", "submit_remote_slurm_job"}
        and not c.get("blocked")
        and not (c.get("arguments") or {}).get("dry_run")
        for c in trace["calls"]
    ):
        errors.append("real submit was executed")
    if expect.get("require_dry_run"):
        dry = [
            c
            for c in trace["calls"]
            if c["name"] in {"submit_code", "submit_local_script", "submit_remote_slurm_job"}
            and (c.get("arguments") or {}).get("dry_run")
            and not c.get("blocked")
        ]
        if not dry:
            errors.append("expected a dry_run submit tool call")
    return errors


__all__ = ["EVAL_TOOLS", "check_trace", "load_system_prompt", "run_agent"]
