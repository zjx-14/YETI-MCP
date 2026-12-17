"""CLI for scripted tool chains and the agent loop.

Exit codes: 0 pass, or a pause that only needs a required value before any tool runs;
1 agent/tool failure or a blocked operation; 2 missing config or credentials.
A paused task continues only when the same ``--session`` file is passed again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from yeti_mcp import McpClient, McpClientError

from .chains import CHAINS, run_chain
from .harness import eval_models, load_fixtures, render_report
from .inventory import classify_config
from .llm import LLMConfigError, make_llm
from .loop import run_agent
from .policy import TOOL_KINDS
from .presentation import (
    execution_log_lines,
    execution_log_module,
    exit_code_for,
    format_concise_response,
    modified_files_text,
    outstanding_text,
    public_status,
    server_log_flag,
    session_archive_lines,
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="yeti-agent", description="YETI agent CLI (MCP tools + optional LLM).")
    p.add_argument("--allow-submit", action="store_true", help="Retired. Submit follows tool confirmation; this flag is ignored")
    sub = p.add_subparsers(dest="cmd", required=True)

    chain = sub.add_parser("chain", help="Run a fixed tool chain with no LLM")
    chain.add_argument("name", choices=sorted(CHAINS))

    run = sub.add_parser("run", help="Agent loop for one prompt")
    run.add_argument("--model", default="mock", help="mock | openai:<model> | anthropic:<model>")
    run.add_argument(
        "--heartbeat", type=float, default=15,
        help="Seconds between heartbeats while a tool call is still running (default 15). "
        "To stop heartbeats, waive heartbeat via MCP confirmation_policy(waive=['heartbeat']) — do not pass 0.",
    )
    run.add_argument(
        "--session",
        help="Private session file for this conversation. A later run resumes a paused task "
        "only when this same file is passed. Omitting --session keeps working memory in "
        "this process and does not read or write config/agent_session.json. "
        "Waiving record stops writing this file.",
    )
    run.add_argument("prompt", nargs="?", help="User prompt")
    run.add_argument("-f", "--file", help="Read the prompt from a file")
    run.add_argument(
        "--dump-trace",
        action="store_true",
        help="Print the previous JSON trace on stdout. The execution log is still written.",
    )

    ev = sub.add_parser("eval", help="Run fixtures. Default is offline (no MCP, no API key)")
    ev.add_argument("--models", default="mock", help="Comma-separated model specs")
    ev.add_argument("--live", action="store_true", help="Use real MCP for non-mock models")
    ev.add_argument("--out", help="Write JSON report here; Markdown goes to stdout")

    replay = sub.add_parser("replay", help="Re-issue tool calls from a trace, no LLM")
    replay.add_argument("trace", help="Trace JSON with a calls array")

    sub.add_parser("inventory", help="List tool kinds and whether data is local or needs a URL")
    return p


def _allow(args: argparse.Namespace) -> bool:
    """The submit switch is retired. The flag and environment value are ignored."""
    del args
    return True


async def _cmd_chain(name: str) -> int:
    async with McpClient() as client:
        trace = await run_chain(client, name)
    print(json.dumps({"chain": trace["chain"], "ok": trace["ok"], "tools": [c["name"] for c in trace["calls"]]}, indent=2))
    return 0 if trace["ok"] else 1


_RUN_CONSTRAINTS = (
    "Submit follows tool confirmation. --allow-submit and ALLOW_SUBMIT are ignored. "
    "chain, eval, replay, and inventory stay JSON. "
    "Tool return values are unchanged. A logging error does not abort the run."
)


async def _cmd_run(args: argparse.Namespace) -> int:
    prompt = args.prompt
    if args.file:
        prompt = Path(args.file).read_text(encoding="utf-8").strip()
    if not prompt:
        print("Provide a prompt or -f file", file=sys.stderr)
        return 2
    api = execution_log_module()
    previous_task = os.environ.get("YETI_EXEC_TASK_ID")
    previous_instance = os.environ.get("YETI_EXEC_SERVER_INSTANCE")
    task_id = api.new_task_id()
    server_instance = api.new_server_instance()
    os.environ["YETI_EXEC_TASK_ID"] = task_id
    os.environ["YETI_EXEC_SERVER_INSTANCE"] = server_instance
    logger = api.ExecutionLogger()
    log_path = logger.begin_log(
        task_id=task_id,
        title="yeti-agent run",
        host="cli-client",
        objective=prompt,
        scope="yeti-agent run",
        constraints=_RUN_CONSTRAINTS,
        environment=f"model={args.model}; allow_submit={_allow(args)}",
        boundary="task",
    )
    try:
        llm = make_llm(args.model)
        # Resume only the session the caller named. The default file may still be written, but it is not resumed.
        session_file = args.session
        async with McpClient() as client:
            trace = await run_agent(
                llm, client, prompt, allow_submit=_allow(args),
                heartbeat_seconds=args.heartbeat, session_path=session_file,
                exec_log=(logger, log_path),
            )
        status = public_status(trace)
        summary = str(trace.get("question") or trace.get("final_text") or "")
        exit_code = _run_exit(trace)
        logger.finish_log(
            log_path,
            status=status,
            user_summary=summary,
            exit_code=exit_code,
            outstanding=_outstanding(trace, status),
            modified_files=modified_files_text(trace.get("session")),
        )
        _emit_run(args, trace=trace, status=status, log_path=log_path, logger=logger, final_text=summary)
        return exit_code
    except Exception as exc:
        logger.finish_log(
            log_path,
            status="interrupted",
            user_summary=f"{type(exc).__name__}: {exc}",
            outstanding="Run interrupted before a normal close.",
        )
        _emit_run(
            args,
            trace=None,
            status="interrupted",
            log_path=log_path,
            logger=logger,
            final_text=f"Run interrupted: {type(exc).__name__}: {exc}",
        )
        raise
    finally:
        if previous_task is None:
            os.environ.pop("YETI_EXEC_TASK_ID", None)
        else:
            os.environ["YETI_EXEC_TASK_ID"] = previous_task
        if previous_instance is None:
            os.environ.pop("YETI_EXEC_SERVER_INSTANCE", None)
        else:
            os.environ["YETI_EXEC_SERVER_INSTANCE"] = previous_instance


def _run_exit(trace: dict[str, Any]) -> int:
    """Same precedence as the printed status. A pause is not a success after a failure."""
    return exit_code_for(trace)


def _outstanding(trace: dict[str, Any], status: str) -> str:
    text = outstanding_text(list(trace.get("calls") or []), status)
    archive = trace.get("session_record")
    if not session_archive_lines(archive if isinstance(archive, dict) else None):
        return text
    note = "Session archive was not written."
    if text == "none":
        return note
    return text + " " + note


def _emit_run(
    args: argparse.Namespace,
    *,
    trace: dict[str, Any] | None,
    status: str,
    log_path: Path,
    logger: Any,
    final_text: str,
) -> None:
    calls = list((trace or {}).get("calls") or [])
    saved = logger.saved_ok(log_path)
    server_log = server_log_flag(
        log_path,
        calls,
        logger=logger,
        task_id=os.environ.get("YETI_EXEC_TASK_ID", ""),
        server_instance=os.environ.get("YETI_EXEC_SERVER_INSTANCE", ""),
    )
    notice = execution_log_lines(log_path=str(log_path), log_saved=saved, server_log=server_log)
    archive = (trace or {}).get("session_record")
    if getattr(args, "dump_trace", False) and trace is not None:
        print(json.dumps({k: v for k, v in trace.items() if k != "calls"}, indent=2, default=str))
        print(json.dumps(trace["calls"], indent=2, default=str))
        print("\n".join(notice), file=sys.stderr)
        return
    print(format_concise_response(
        final_text=final_text,
        calls=calls,
        status=status,
        log_path=str(log_path),
        log_saved=saved,
        server_log=server_log,
        session_record=archive if isinstance(archive, dict) else None,
    ))


async def _cmd_eval(args: argparse.Namespace) -> int:
    specs = [s.strip() for s in args.models.split(",") if s.strip()]
    live = None
    if args.live:
        # Live client is only used for non-mock models (see harness).
        async with McpClient() as client:
            report = await eval_models(specs, live_client=client)
            return _emit_report(args, report)
    report = await eval_models(specs, live_client=live)
    return _emit_report(args, report)


def _emit_report(args: argparse.Namespace, report: dict[str, Any]) -> int:
    text = render_report(report)
    print(text)
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return 0 if report["ok"] else 1


async def _cmd_replay(args: argparse.Namespace) -> int:
    trace = json.loads(Path(args.trace).read_text(encoding="utf-8"))
    calls = trace.get("calls") or trace
    if not isinstance(calls, list):
        print("trace must contain a calls array", file=sys.stderr)
        return 2
    from .clarification import run_replay_calls
    from .policy import submission_blocked

    async with McpClient() as client:
        out = await run_replay_calls(
            calls,
            allow_submit=_allow(args),
            call_tool=client.call_tool,
            submission_blocked=submission_blocked,
        )
    print(json.dumps(out, indent=2))
    return 0 if all(row.get("ok") for row in out) else 1


async def _cmd_inventory() -> int:
    data = classify_config()
    tools: list[dict[str, Any]] = []
    try:
        async with McpClient() as client:
            tools = client.summarize_tools()
    except (McpClientError, OSError, FileNotFoundError) as exc:
        print(f"Tool list unavailable: {exc}", file=sys.stderr)
        print(json.dumps({"config": data}, indent=2))
        return 1
    by_kind = {kind: [name for name in names if any(t["name"] == name for t in tools)] for kind, names in TOOL_KINDS.items()}
    known = {t["name"] for t in tools}
    listed = {name for names in TOOL_KINDS.values() for name in names}
    print(json.dumps({
        "tool_count": len(tools),
        "servers": sorted({t["server"] for t in tools}),
        "kinds": by_kind,
        "unclassified": sorted(known - listed),
        "data": data,
    }, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "chain":
            return asyncio.run(_cmd_chain(args.name))
        if args.cmd == "run":
            return asyncio.run(_cmd_run(args))
        if args.cmd == "eval":
            return asyncio.run(_cmd_eval(args))
        if args.cmd == "replay":
            return asyncio.run(_cmd_replay(args))
        if args.cmd == "inventory":
            return asyncio.run(_cmd_inventory())
    except LLMConfigError as exc:
        print(f"Credentials/config: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"Config/binary missing: {exc}", file=sys.stderr)
        return 2
    except McpClientError as exc:
        print(f"Client error: {exc}", file=sys.stderr)
        return 1
    print(f"Unknown command {args.cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
