"""Concise user-facing text for one agent run.

The Markdown execution log keeps the call evidence. This module only chooses
the short reply. It does not drop failures from that reply.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_API: Any = None


def execution_log_module() -> Any:
    global _API
    if _API is None:
        root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
        entry = str(root)
        if entry not in sys.path:
            sys.path.insert(0, entry)
        from mcp_footprint import execution_log as module

        _API = module
    return _API


def run_status(calls: list[dict[str, Any]], *, interrupted: bool = False, incomplete: bool = False) -> str:
    if interrupted:
        return "interrupted"
    if any(call.get("blocked") or (call.get("ok") is False and not call.get("needs_user")) for call in calls):
        return "failed"
    if incomplete:
        return "incomplete"
    return "complete"


def public_status(trace: dict[str, Any] | None, *, interrupted: bool = False) -> str:
    """Status string shared by the reply and the execution log."""
    if interrupted or trace is None:
        return "interrupted"
    calls = list(trace.get("calls") or [])
    if run_status(calls) == "failed":
        return "failed"
    raw = trace.get("status")
    if raw == "needs_clarification" or trace.get("awaiting_user"):
        return "needs_clarification"
    if raw == "running":
        return "incomplete"
    if raw == "max_turns" or str(trace.get("final_text") or "").startswith("(stopped:"):
        return "incomplete"
    if raw == "error":
        return "failed"
    return "complete"


def exit_code_for(trace: dict[str, Any] | None) -> int:
    """Process exit for the same status the CLI prints.

    A failed or interrupted run exits 1. A clarification pause exits 0 unless a
    blocked or failed call already made the printed status failed. An incomplete
    stop with no failed call still exits 0.
    """
    status = public_status(trace, interrupted=trace is None)
    if status in {"failed", "interrupted"}:
        return 1
    return 0


def _client_failure(call: dict[str, Any]) -> bool:
    if call.get("client_exception"):
        return True
    result = call.get("result")
    return isinstance(result, dict) and result.get("source") == "client"


def client_should_record(call: dict[str, Any], server: str) -> bool:
    """CLI log rows the footprint server did not already write.

    A cache hit does not call MCP and is not a client execution record. A
    confirmed server record is not copied. A client failure observed after
    that record is kept as a short note. A client failure with no server
    record, including an uncertain one, is kept in full.
    """
    if call.get("reused"):
        return False
    if call.get("blocked"):
        return True
    if call.get("server_logged") and _client_failure(call):
        return True
    if _client_failure(call) and not call.get("server_logged"):
        return True
    if server == "yeti-footprint":
        return False
    return True


def server_for(client: Any, name: str) -> str:
    resolve = getattr(client, "resolve_server", None)
    if callable(resolve):
        try:
            return str(resolve(name) or "")
        except Exception:
            return ""
    tools = getattr(client, "_tools", None)
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and tool.get("name") == name:
                return str(tool.get("server") or "")
    return ""


def make_client_record(call: dict[str, Any], *, server: str, elapsed_s: float | None) -> Any:
    api = execution_log_module()
    result = call.get("result")
    error = None
    if isinstance(result, dict) and result.get("error") is not None:
        error = str(result.get("error"))
    stored_server = "" if call.get("blocked") else (server or "")
    if call.get("reused"):
        stored = {
            "reused": True,
            "note": "cached result reused; original server execution record is not copied",
        }
    elif call.get("blocked"):
        stored = None
    elif call.get("server_logged") and _client_failure(call):
        source = result.get("source") if isinstance(result, dict) else "client"
        stored = {
            "source": source,
            "error": error,
            "server_record": "present",
            "note": "server already recorded this call; server result body is not copied",
        }
    else:
        stored = result
    return api.ExecutionRecord(
        ts=api.utc_now(),
        source="cli-client",
        server=stored_server,
        tool=str(call.get("name") or ""),
        attempt=0,
        arguments=dict(call.get("arguments") or {}),
        ok=bool(call.get("ok")),
        blocked=bool(call.get("blocked")),
        error=error,
        elapsed_s=elapsed_s,
        result=stored,
    )


def server_tool_count(log_path: Path | None, tool: str) -> int:
    if log_path is None:
        return 0
    return execution_log_module().server_logged_count(log_path, tool)


def receipt_view(log_path: Path | None) -> dict[str, Any]:
    return execution_log_module().receipt_view(log_path)


def classify_server_write(before: dict[str, Any] | None, after: dict[str, Any] | None, tool: str) -> str:
    return execution_log_module().classify_server_write(before, after, tool)


def note_server_expectation(exec_log: tuple[Any, Path] | None, tool: str, count: int) -> None:
    if not exec_log or count <= 0:
        return
    logger = exec_log[0]
    bag = getattr(logger, "server_expect", None)
    if not isinstance(bag, dict):
        bag = {}
        setattr(logger, "server_expect", bag)
    bag[tool] = max(int(bag.get(tool, 0) or 0), int(count))


def note_server_uncertain(exec_log: tuple[Any, Path] | None) -> None:
    if not exec_log:
        return
    logger = exec_log[0]
    current = int(getattr(logger, "server_uncertain", 0) or 0)
    setattr(logger, "server_uncertain", current + 1)


def account_server_write(
    exec_log: tuple[Any, Path] | None,
    tool: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    outcome: str,
    *,
    client_failure: bool,
) -> None:
    """Remember whether this execution can prove a server record for `tool`."""
    if outcome == "uncertain":
        note_server_uncertain(exec_log)
        if not client_failure:
            before_n = 0
            if isinstance(before, dict) and before.get("state") == "current":
                before_n = int((before.get("logged") or {}).get(tool, 0) or 0)
            note_server_expectation(exec_log, tool, before_n + 1)
        return
    if outcome == "logged" and isinstance(after, dict):
        logged = after.get("logged") if isinstance(after.get("logged"), dict) else {}
        note_server_expectation(exec_log, tool, int(logged.get(tool, 0) or 0))
        return
    if outcome == "absent" and not client_failure:
        before_n = 0
        if isinstance(before, dict) and before.get("state") == "current":
            before_n = int((before.get("logged") or {}).get(tool, 0) or 0)
        note_server_expectation(exec_log, tool, before_n + 1)


def collect_server_expectation(
    calls: list[dict[str, Any]],
    logger: Any = None,
) -> tuple[dict[str, int], int]:
    """Expected server counts. A logger bag from this run wins over `calls`."""
    uncertain = int(getattr(logger, "server_uncertain", 0) or 0) if logger is not None else 0
    bag = getattr(logger, "server_expect", None) if logger is not None else None
    if isinstance(bag, dict):
        expected: dict[str, int] = {}
        for tool, count in bag.items():
            try:
                needed = int(count)
            except (TypeError, ValueError):
                uncertain += 1
                continue
            if needed > 0:
                expected[str(tool)] = needed
        return expected, uncertain
    expected = {}
    for call in calls:
        if call.get("server") != "yeti-footprint" or call.get("blocked") or call.get("reused"):
            continue
        name = str(call.get("name") or "")
        if not name:
            continue
        if call.get("server_record_uncertain"):
            uncertain += 1
        if call.get("server_logged"):
            expected[name] = expected.get(name, 0) + 1
            continue
        if _client_failure(call):
            continue
        expected[name] = expected.get(name, 0) + 1
    return expected, uncertain


def server_log_flag(
    log_path: str | Path | None,
    calls: list[dict[str, Any]],
    *,
    logger: Any = None,
    task_id: str = "",
    server_instance: str = "",
) -> str | None:
    """None when no server record was required. Otherwise a health word, never a stale ok."""
    expected, uncertain = collect_server_expectation(calls, logger)
    return execution_log_module().assess_server_health(
        log_path,
        task_id=task_id,
        server_instance=server_instance,
        expected=expected,
        uncertain=uncertain,
    )


def outstanding_text(calls: list[dict[str, Any]], status: str) -> str:
    names = [str(call.get("name") or "tool") for call in calls if call.get("blocked") or call.get("ok") is False]
    if status == "needs_clarification":
        return "Waiting for the user to answer the question in the user summary."
    if status == "interrupted" and not names:
        return "Run interrupted before a normal close."
    if status == "incomplete":
        extra = f" Unresolved calls: {', '.join(names)}." if names else ""
        return "Stopped before a final answer." + extra
    if status == "complete":
        return "none"
    if not names:
        return "none recorded"
    return "Unresolved calls: " + ", ".join(names)


def modified_files_text(session: dict[str, Any] | None) -> str:
    if not isinstance(session, dict):
        return "none recorded (this log does not claim a source-tree diff)"
    parts = []
    if session.get("run_dir"):
        parts.append(f"run_dir: {session['run_dir']}")
    if session.get("job_id"):
        parts.append(f"job_id: {session['job_id']}")
    if not parts:
        return "none recorded (this log does not claim a source-tree diff)"
    return "; ".join(parts) + ". Source-tree diff is not claimed."


def execution_log_lines(
    *,
    log_path: str | None,
    log_saved: bool,
    server_log: str | None = None,
) -> list[str]:
    """Lines that say whether the execution record was saved.

    `server_log` is None, ok, failed, or missing. A failed or missing server
    record is not described as saved.
    """
    path = Path(log_path) if log_path else None
    server_bad = server_log not in (None, "ok")
    exists = path is not None and path.is_file()
    if log_saved and not server_bad and path is not None:
        return [f"Execution log: {path}"]
    lines: list[str] = []
    server_lines = {
        "failed": "Footprint server records failed to write.",
        "missing": "Footprint server did not confirm its execution records.",
        "malformed": "Footprint server receipt is unreadable.",
        "mismatch": "Footprint server receipt belongs to a different execution.",
        "stale": "Footprint server receipt does not cover this execution.",
        "uncertain": "Footprint server recording could not be confirmed for every call.",
    }
    server_line = server_lines.get(server_log or "", "")
    if exists:
        lines.append("Detailed execution record could not be saved completely.")
        if server_line:
            lines.append(server_line)
        lines.append(f"Partial record: {path}")
        return lines
    lines.append("Detailed execution record could not be saved.")
    if server_line:
        lines.append(server_line)
    if path is not None:
        lines.append(f"Intended path: {path}")
    return lines


def session_archive_lines(session_record: dict[str, Any] | None) -> list[str]:
    """Unsuccessful archive only. A missing archive is not reported as a failure."""
    if not isinstance(session_record, dict):
        return []
    if session_record.get("ok") is not False and not session_record.get("needs_confirmation"):
        return []
    err = session_record.get("error") or "session archive was not written"
    return [
        f"Session archive: failed ({_short(err)}).",
        "The task status above is unchanged. The session archive was not written.",
    ]


def format_concise_response(
    *,
    final_text: str,
    calls: list[dict[str, Any]],
    status: str,
    log_path: str | None,
    log_saved: bool,
    server_log: str | None = None,
    session_record: dict[str, Any] | None = None,
) -> str:
    lines: list[str] = []
    text = (final_text or "").strip()
    if text:
        lines.append(text)
    lines.append(f"Status: {status}")
    failures, warnings, decisions = _scan(calls)
    if failures:
        lines.append("Failures:")
        lines.extend(f"- {item}" for item in failures)
    if warnings:
        lines.append("Warnings:")
        lines.extend(f"- {item}" for item in warnings)
    if decisions:
        lines.append("Needs a decision:")
        lines.extend(f"- {item}" for item in decisions)
    lines.extend(session_archive_lines(session_record))
    lines.extend(autopilot_lines(calls))
    lines.extend(execution_log_lines(log_path=log_path, log_saved=log_saved, server_log=server_log))
    return "\n".join(lines) + "\n"


def autopilot_lines(calls: list[dict[str, Any]]) -> list[str]:
    """Show the Autopilot result that was returned. Do not search for report files."""
    for call in calls:
        result = call.get("result") if isinstance(call.get("result"), dict) else None
        if not isinstance(result, dict) or result.get("handoff") != "run_autopilot_from_manifest":
            continue
        if result.get("duplicate_handoff"):
            continue
        lines = [f"Autopilot: {result.get('status') or 'not returned'}"]
        reports = result.get("report_paths") if isinstance(result.get("report_paths"), dict) else None
        markdown = reports.get("markdown") if isinstance(reports, dict) else None
        html = reports.get("html") if isinstance(reports, dict) else None
        if markdown or html:
            lines.append(f"RUN_REPORT.md: {markdown}" if markdown else "RUN_REPORT.md: not returned")
            lines.append(f"RUN_REPORT.html: {html}" if html else "RUN_REPORT.html: not returned")
        else:
            lines.append("RUN_REPORT: not returned")
        summaries = [str(path) for path in (result.get("summary_paths") or []) if path]
        if summaries:
            lines.extend(f"SUMMARY: {path}" for path in summaries)
        else:
            lines.append("SUMMARY: not returned")
        for unit in result.get("unit_status") or []:
            if isinstance(unit, dict):
                lines.append(f"Unit {unit.get('unit_id')}: {unit.get('status')}")
        for warning in result.get("warnings") or []:
            if str(warning).strip():
                lines.append(f"Warning: {_short(warning)}")
        delivery = result.get("figure_delivery")
        if isinstance(delivery, dict):
            lines.extend(_figure_lines(delivery))
        else:
            lines.append("Figure delivery: not returned")
        if result.get("ok") is False and result.get("error"):
            lines.append(f"Autopilot error: {_short(result.get('error'))}")
        return lines
    return []


def _figure_lines(delivery: dict[str, Any]) -> list[str]:
    rows = list(delivery.get("figures") or [])
    if delivery.get("unit_scoped") and isinstance(delivery.get("units"), list):
        lines: list[str] = []
        for unit in delivery["units"]:
            if not isinstance(unit, dict):
                continue
            nested = unit.get("figure_delivery") if isinstance(unit.get("figure_delivery"), dict) else {}
            label = unit.get("unit_id") or "unit"
            figures = list(nested.get("figures") or [])
            if not figures:
                lines.append(f"Figure delivery {label}: not returned")
                continue
            lines.extend(_one_figure(label, fig) for fig in figures if isinstance(fig, dict))
        return lines or ["Figure delivery: not returned"]
    if not rows:
        return ["Figure delivery: not returned"]
    return [_one_figure(None, fig) for fig in rows if isinstance(fig, dict)] or ["Figure delivery: not returned"]


def _one_figure(label: str | None, fig: dict[str, Any]) -> str:
    prefix = f"Figure {label} {fig.get('category')}" if label else f"Figure {fig.get('category')}"
    line = f"{prefix}: {fig.get('delivery') or 'not returned'}"
    if fig.get("figure"):
        line += f" {fig['figure']}"
    return line


def _scan(calls: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
    failures: list[str] = []
    warnings: list[str] = []
    decisions: list[str] = []
    for call in calls:
        name = str(call.get("name") or "tool")
        result = call.get("result") if isinstance(call.get("result"), dict) else {}
        if isinstance(result, dict) and result.get("duplicate_handoff"):
            continue
        if (call.get("blocked") or call.get("ok") is False) and not call.get("needs_user"):
            kind = "blocked" if call.get("blocked") else "failed"
            err = result.get("error") if isinstance(result, dict) else None
            item = f"{name}: {kind}"
            if err:
                item += f" ({_short(err)})"
            failures.append(item)
        warning = result.get("warning") if isinstance(result, dict) else None
        if isinstance(warning, str) and warning.strip():
            warnings.append(f"{name}: {_short(warning)}")
        elif warning:
            warnings.append(f"{name}: warning present (see execution log)")
        if call.get("needs_user") or (isinstance(result, dict) and result.get("needs_confirmation")):
            decisions.append(f"{name}: confirmation required")
    return failures, warnings, decisions


def _short(value: object, limit: int = 180) -> str:
    del limit
    return str(value).replace("\n", " ").strip()
