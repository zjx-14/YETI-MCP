"""Append-only execution records.

The Markdown file is the readable interaction. Each call's arguments and
result are appended when that call returns. The sibling ``.detail.jsonl`` is
the detailed call record, and the sibling ``.config.jsonl`` is the server,
execution, reference, plan, and method settings in force for that call. Each
is one JSON object appended at the same moment. None of them waits for the
log to close. The sibling ``.server.json`` stores write counts only.

An execution-log id maps to one Markdown file. ``yeti-agent run`` creates that
id and passes it as ``YETI_EXEC_TASK_ID``. A footprint server called without
that variable assigns ``task-<uuid>`` itself, one file per task. A later
``plan_request`` opens another file when its scenario differs, when its caller
differs from a caller already set, or when it starts a scenario again with no
caller after ``run_autonomous_workflow`` or ``submit_job``. The id is not a
Slurm job id. A local execution writes those files under ``{runs_root}/_workspace/logs``.
An SSH execution keeps this process's copy on this machine, under
``~/.cache/yeti-mcp/logs``, and writes the same records to
``{runs_root}/_workspace/logs`` through the executor. This process does not
create or resolve that remote directory itself. Writers never truncate an
existing file. Logging errors are recorded and are not raised.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_SECRET_PARTS = ("password", "secret", "token", "api_key")
_SOURCES = {"cli-client", "server-trace"}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_task_id() -> str:
    return "task-" + uuid.uuid4().hex


def new_server_instance() -> str:
    """One id for this CLI run's footprint server process. Not reused."""
    return "srv-" + uuid.uuid4().hex


def _loaded_execution():
    """Execution settings for this call. Missing config means there is no work directory."""
    try:
        from .config import load_config

        cfg = load_config()
    except Exception:
        return None
    return cfg


def _local_log_cache() -> Path:
    from .config import host_state_dir

    return host_state_dir("logs")


def remote_execution_log_dir() -> str | None:
    """``{runs_root}/_workspace/logs`` on an SSH executor, or None.

    The returned string is not resolved on this machine. ``YETI_EXEC_LOG_DIR``
    keeps the process log local and does not also open a remote log.
    """
    if os.environ.get("YETI_EXEC_LOG_DIR", "").strip():
        return None
    cfg = _loaded_execution()
    if cfg is None or str(getattr(cfg.execution, "mode", "") or "") != "ssh":
        return None
    root = str(cfg.runs_root or "").strip().rstrip("/")
    if not root.startswith("/"):
        return None
    return f"{root}/_workspace/logs"


def default_log_dir() -> Path:
    """Directory for this process's execution log. Not the YETI-MCP checkout.

    ``YETI_EXEC_LOG_DIR`` selects the directory for this process. A local
    execution with a work directory uses ``{runs_root}/_workspace/logs``.
    An SSH execution keeps this process's copy under ``~/.cache/yeti-mcp/logs``
    and does not turn the remote work directory into a local path. Before a
    local work directory exists, the files use that same cache.
    """
    from .config import outside_checkout

    raw = os.environ.get("YETI_EXEC_LOG_DIR", "").strip()
    if raw:
        return outside_checkout(Path(raw), what="an execution log")
    cfg = _loaded_execution()
    if cfg is not None and str(getattr(cfg.execution, "mode", "") or "") == "ssh":
        return _local_log_cache()
    root = str(getattr(cfg, "runs_root", "") or "").strip() if cfg is not None else ""
    if root.startswith("/"):
        outside_checkout(Path(root), what="a work directory")
        return Path(root) / "_workspace" / "logs"
    return _local_log_cache()


def sanitize_task_id(task_id: str) -> str:
    """Filenames keep `[A-Za-z0-9._-]`. A rewritten id keeps a hash of the original."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", task_id).strip(".-")
    if cleaned == task_id and len(cleaned) <= 80:
        return cleaned or "task"
    digest = hashlib.sha256(task_id.encode("utf-8", errors="replace")).hexdigest()[:8]
    base = (cleaned or "task")[:80].strip(".-") or "task"
    return f"{base}-{digest}"


def is_secret_key(key: object) -> bool:
    low = str(key).lower()
    return any(part in low for part in _SECRET_PARTS)


def redact(value: Any) -> tuple[Any, bool]:
    """Return a copy with secret-keyed values replaced. Does not scan ordinary strings."""
    changed = False

    def walk(obj: Any) -> Any:
        nonlocal changed
        if isinstance(obj, dict):
            out: dict[Any, Any] = {}
            for key, item in obj.items():
                if is_secret_key(key):
                    out[key] = "<redacted>"
                    changed = True
                else:
                    out[key] = walk(item)
            return out
        if isinstance(obj, list):
            return [walk(item) for item in obj]
        return obj

    return walk(value), changed


_SECRET_ASSIGN = re.compile(
    r"(?i)([\"']?(?:password|secret|token|api_key)[\"']?\s*[:=]\s*)([\"']?)\S+"
)


def redact_receipt_error(message: str | None) -> str | None:
    """Short diagnostic text for a receipt. Secret assignments are not stored."""
    if message is None:
        return None
    text = _one_line(message)
    if not text:
        return None
    text = _SECRET_ASSIGN.sub(r"\1\2<redacted>", text)
    return text


@dataclass
class ExecutionRecord:
    ts: str
    source: str
    server: str
    tool: str
    attempt: int
    arguments: dict[str, Any]
    ok: bool
    blocked: bool
    error: str | None
    elapsed_s: float | None
    result: Any
    serialization_status: str = "ok"
    redaction_status: str = "unchanged"
    write_status: str = "written"
    payload_bytes: int = 0


class ExecutionLogger:
    def __init__(self, log_dir: str | Path | None = None) -> None:
        self.log_dir = Path(log_dir) if log_dir is not None else None
        self.last_error: str | None = None
        self.failures: list[str] = []
        self.writes = 0
        self.logged_tools: dict[str, int] = {}
        self._attempt: dict[tuple[str, str], int] = {}
        self._seq: dict[str, int] = {}

    def directory(self) -> Path:
        if self.log_dir is not None:
            return self.log_dir
        return default_log_dir()

    def saved_ok(self, path: str | Path | None) -> bool:
        if path is None:
            return False
        return Path(path).is_file() and not self.failures

    def begin_log(
        self,
        *,
        task_id: str | None,
        title: str,
        host: str,
        objective: str = "",
        scope: str = "",
        constraints: str = "",
        environment: str = "",
        boundary: str | None = None,
    ) -> Path:
        """Open a new log, or return the existing file for this task id without rewriting it."""
        path = self._intended_path(task_id)
        try:
            _checkpoint("execution_log")
            directory = self.directory()
            _ensure_log_dir(directory)
            if task_id:
                path = directory / f"{sanitize_task_id(task_id)}.md"
                self._create_or_keep(path, self._header(
                    task_id=task_id,
                    title=title,
                    host=host,
                    boundary=boundary or "task",
                    objective=objective,
                    scope=scope,
                    constraints=constraints,
                    environment=environment,
                ))
                return path
            path = self._new_session_path(directory)
            self._create_or_keep(path, self._header(
                task_id=None,
                title=title,
                host=host,
                boundary=boundary or "session",
                objective=objective,
                scope=scope,
                constraints=constraints,
                environment=environment,
            ))
            return path
        except Exception as exc:
            self._fail(exc)
            return path

    def begin_interaction_log(
        self,
        *,
        host: str,
        objective: str = "",
        scope: str = "",
        constraints: str = "",
    ) -> Path:
        """Open one interaction file. The name is the start time and process id.

        A Slurm job id is not part of the name. The caller reuses the returned
        path for later calls in the same interaction.
        """
        directory = self.directory()
        path = directory / f"interaction-{os.getpid()}-unopened.md"
        try:
            _checkpoint("execution_log")
            _ensure_log_dir(directory)
            path = self._new_named_path(directory, "interaction")
            self._create_or_keep(path, self._header(
                task_id=None,
                title="interaction",
                host=host,
                boundary="interaction",
                objective=objective,
                scope=scope,
                constraints=constraints,
                environment=f"file={path.name}",
            ))
            return path
        except Exception as exc:
            self._fail(exc)
            return path

    def append_event(self, path: Path, record: ExecutionRecord) -> None:
        """Append one call. Does not rewrite earlier bytes and does not raise."""
        try:
            self._append_event(Path(path), record)
        except Exception as exc:
            record.write_status = "failed"
            self._fail(exc)

    def finish_log(
        self,
        path: Path,
        *,
        status: str,
        user_summary: str,
        exit_code: int | None = None,
        outstanding: str = "",
        modified_files: str = "",
    ) -> None:
        """Append the closing summary. Does not rewrite the call sections and does not raise."""
        try:
            self._append_text(Path(path), self._close(
                status=status,
                user_summary=user_summary,
                exit_code=exit_code,
                outstanding=outstanding,
                modified_files=modified_files,
            ))
        except Exception as exc:
            self._fail(exc)

    def _intended_path(self, task_id: str | None) -> Path:
        directory = self.directory()
        if task_id:
            return directory / f"{sanitize_task_id(task_id)}.md"
        return directory / f"session-{os.getpid()}-unopened.md"

    def _new_session_path(self, directory: Path) -> Path:
        return self._new_named_path(directory, f"session-{os.getpid()}")

    def _new_named_path(self, directory: Path, prefix: str) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        base = f"{prefix}-{stamp}"
        for n in range(100):
            name = base if n == 0 else f"{base}-{n + 1}"
            path = directory / f"{name}.md"
            if not path.exists():
                return path
        return directory / f"{base}-{uuid.uuid4().hex}.md"

    def _create_or_keep(self, path: Path, header: str) -> None:
        remote = _remote_executor_for(path)
        _checkpoint("execution_log")
        if remote is not None:
            from .execution_probe import deny_live_remote_reason, live_remote_allowed

            if not live_remote_allowed():
                raise OSError(deny_live_remote_reason() or "live remote log create denied")
            if remote.path_exists(str(path)):
                return
            wrote = remote.write_file(str(path), header, mkdir=True)
            if not wrote.ok:
                raise OSError((wrote.stderr or wrote.stdout or "could not create the work directory log").strip())
            _note_write(path)
            return
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(path, flags, 0o644)
        except FileExistsError:
            return
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(header)
            handle.flush()
        _note_write(path)
        _mirror_remote(path, header, append=False)

    def _append_event(self, path: Path, record: ExecutionRecord) -> None:
        key = str(path)
        attempt = self._attempt.get((key, record.tool), 0) + 1
        self._attempt[(key, record.tool)] = attempt
        record.attempt = attempt
        seq = self._seq.get(key, 0) + 1
        self._seq[key] = seq
        if record.source not in _SOURCES:
            record.source = "cli-client"
        arg_text, arg_error, arg_redacted = _prepare_payload(record.arguments)
        result_text: str | None = None
        result_error = ""
        result_redacted = False
        if record.blocked:
            result_text = None
        else:
            result_text, result_error, result_redacted = _prepare_payload(record.result)
        failed = arg_text is None or (not record.blocked and result_text is None)
        record.serialization_status = "failed" if failed else "ok"
        record.redaction_status = "redacted" if (arg_redacted or result_redacted) else "unchanged"
        record.payload_bytes = len(result_text.encode("utf-8")) if result_text is not None else 0
        record.write_status = "written"
        section = _call_section(
            seq,
            record,
            arg_text=arg_text,
            arg_error=arg_error,
            result_text=result_text,
            result_error=result_error,
        )
        self._append_text(path, section)
        self.writes += 1
        tool = record.tool or ""
        self.logged_tools[tool] = self.logged_tools.get(tool, 0) + 1
        self._append_detail(
            path,
            seq,
            record,
            arg_text=arg_text,
            arg_error=arg_error,
            result_text=result_text,
            result_error=result_error,
        )

    def _append_text(self, path: Path, text: str) -> None:
        remote = _remote_executor_for(path)
        _checkpoint("execution_log")
        if remote is not None:
            from .execution_probe import deny_live_remote_reason, live_remote_allowed

            if not live_remote_allowed():
                raise OSError(deny_live_remote_reason() or "live remote log append denied")
            payload = text if text.endswith("\n") else text + "\n"
            wrote = remote.append_file(str(path), payload, mkdir=True)
            if not wrote.ok:
                raise OSError((wrote.stderr or wrote.stdout or "could not append the work directory log").strip())
            _note_write(path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except OSError as exc:
                    self._warn(f"lock failed: {type(exc).__name__}")
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")
            handle.flush()
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        _note_write(path)
        _mirror_remote(path, text, append=True)

    def _append_detail(
        self,
        path: Path,
        seq: int,
        record: ExecutionRecord,
        *,
        arg_text: str | None,
        arg_error: str,
        result_text: str | None,
        result_error: str,
    ) -> None:
        """Append this call's detailed record. A failure here does not rewrite the Markdown."""
        try:
            line = json.dumps(
                _detail_object(
                    seq,
                    record,
                    arg_text=arg_text,
                    arg_error=arg_error,
                    result_text=result_text,
                    result_error=result_error,
                ),
                ensure_ascii=False,
                default=str,
            )
            self._append_text(detail_log_path(path), line)
        except Exception as exc:
            self._fail(exc)

    def append_used_config(self, path: Path, payload: dict[str, Any]) -> None:
        """Append the settings this call used. Does not rewrite the Markdown or the detail log."""
        try:
            seq = self._seq.get(str(Path(path)), 0)
            body = {**dict(payload), "seq": seq, "ts": utc_now()}
            redacted, _changed = redact(body)
            line = json.dumps(redacted, ensure_ascii=False, default=str)
            self._append_text(config_log_path(path), line)
        except Exception as exc:
            self._fail(exc)

    def _fail(self, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {exc}"
        self.last_error = message
        self.failures.append(message)
        self._warn(message)

    def _warn(self, message: str) -> None:
        print(f"execution log: {message}", file=sys.stderr, flush=True)

    def _header(
        self,
        *,
        task_id: str | None,
        title: str,
        host: str,
        boundary: str,
        objective: str,
        scope: str,
        constraints: str,
        environment: str,
    ) -> str:
        shown_id = sanitize_task_id(task_id) if task_id else "none"
        raw = json.dumps(task_id) if task_id else "none"
        if task_id:
            note = "execution log id for this run, not a Slurm job id"
        elif boundary == "interaction":
            note = "named when this interaction started; a Slurm job id is not used"
        else:
            note = "not established"
        git_text, commands = _environment_block()
        parts = [
            "# Execution log",
            "",
            f"- task_id: {shown_id}",
            f"- task_id_raw: {raw}",
            f"- boundary: {boundary}",
            f"- boundary_note: {note}",
            f"- title: { _one_line(title) }",
            f"- host: { _one_line(host) }",
            f"- started: {utc_now()}",
            "- status: open",
            "- sequence_scope: writer process",
            "- redaction: key names containing password, secret, token, or api_key are replaced with `<redacted>`; values of ordinary keys are not scanned; the original secret is not stored",
            "- interaction: this Markdown file. Each call section is appended when that call returns. Arguments and Result are the readable input and return.",
            "- detail: the sibling file with the same name plus .detail.jsonl. One JSON object per call, appended at the same time, not at close.",
            "- config: the sibling file with the same name plus .config.jsonl. One JSON object per call, appended when that call returns, with the server, execution, reference, plan, and method settings then in force.",
            "- receipt: the sibling .server.json stores write counts only and has no arguments or results.",
            "- evidence: Call sections are the readable inputs and returns. The detail file is the structured call record. The config file is the settings that call used. The user summary is text supplied at close, not a measurement. Git lines are the command output captured below.",
            "",
            "## Objective",
            "",
            _text_block(objective or "not supplied"),
            "",
            "## Scope",
            "",
            _text_block(scope or "not supplied"),
            "",
            "## Constraints",
            "",
            _text_block(constraints or "not supplied"),
            "",
            "## Environment",
            "",
            git_text,
            f"- caller_note: {_one_line(environment) if environment else 'not supplied'}",
            "",
            "## Commands",
            "",
            commands,
            "",
            "## User summary",
            "",
            "Pending close. This line is not the final summary.",
            "",
            "## Calls",
            "",
            "",
        ]
        return "\n".join(parts)

    def _close(
        self,
        *,
        status: str,
        user_summary: str,
        exit_code: int | None,
        outstanding: str,
        modified_files: str,
    ) -> str:
        exit_line = "not recorded (exception propagated)" if exit_code is None else str(exit_code)
        parts = [
            "## Close",
            "",
            f"- finished: {utc_now()}",
            f"- status: {status}",
            f"- exit_code: {exit_line}",
            "- evidence: status, exit_code, user summary, outstanding issues, and modified-files text are the caller's closing report. They do not rewrite the call sections above.",
            "",
            "## User summary",
            "",
            _text_block(user_summary or "not supplied"),
            "",
            "## Outstanding",
            "",
            _text_block(outstanding or "not supplied"),
            "",
            "## Modified files",
            "",
            _text_block(modified_files or "none recorded by the logger"),
            "",
        ]
        return "\n".join(parts)


def _prepare_payload(value: Any) -> tuple[str | None, str, bool]:
    try:
        raw = json.dumps(value)
    except (TypeError, ValueError) as exc:
        return None, type(exc).__name__, False
    redacted, changed = redact(json.loads(raw))
    text = json.dumps(redacted, indent=2, ensure_ascii=False)
    return text, "", changed


def _call_section(
    seq: int,
    record: ExecutionRecord,
    *,
    arg_text: str | None,
    arg_error: str,
    result_text: str | None,
    result_error: str,
) -> str:
    outcome = "blocked" if record.blocked else ("ok" if record.ok else "failed")
    elapsed = "none" if record.elapsed_s is None else record.elapsed_s
    lines = [
        f"### {seq}. {record.tool}  {record.source}  {outcome}  attempt {record.attempt}  elapsed {elapsed}",
        "",
        f"- ts: {record.ts}",
        f"- serialization_status: {record.serialization_status}",
        f"- redaction_status: {record.redaction_status}",
        f"- write_status: {record.write_status}",
        f"- payload_bytes: {record.payload_bytes}",
        f"- server: {record.server}",
        f"- error: {_one_line(record.error) if record.error else 'none'}",
        "",
        "#### Arguments",
        "",
    ]
    if arg_text is None:
        lines.append(f"arguments omitted: serialization_status failed ({arg_error or 'Error'})")
        lines.append("")
    else:
        lines.append(_json_fence(arg_text))
    lines.append("#### Result")
    lines.append("")
    if record.blocked:
        lines.append("result omitted: blocked")
        lines.append("")
    elif result_text is None:
        lines.append(f"result omitted: serialization_status failed ({result_error or 'Error'})")
        lines.append("")
    else:
        lines.append(_json_fence(result_text))
    return "\n".join(lines)


def _environment_block() -> tuple[str, str]:
    lines = [
        f"- cwd: {os.getcwd()}",
        f"- pid: {os.getpid()}",
        f"- python: {sys.version.split()[0]}",
    ]
    root = _git_root(Path(__file__).resolve())
    if root is None:
        lines.append(f"- git: not run (no repository found from {Path(__file__).resolve()})")
        return "\n".join(lines), "- git: not run (no repository found)"
    commands = []
    probes = (
        ("rev-parse --short HEAD", ["rev-parse", "--short", "HEAD"]),
        ("rev-parse --abbrev-ref HEAD", ["rev-parse", "--abbrev-ref", "HEAD"]),
        ("status --porcelain", ["status", "--porcelain"]),
    )
    captured: dict[str, str] = {}
    for label, args in probes:
        code, out, err = _run_git(root, args)
        commands.append(f"- `git -C {root} {label}` exit {code}")
        if err and code != 0:
            commands.append(f"  stderr: {_one_line(err)}")
        captured[label] = out
    head = captured.get("rev-parse --short HEAD") or "unavailable"
    branch = captured.get("rev-parse --abbrev-ref HEAD") or "unavailable"
    status = captured.get("status --porcelain", "")
    shown = status or "(clean)"
    capture = "complete"
    lines.extend([
        f"- git_root: {root}",
        f"- git_head: {head or 'unavailable'}",
        f"- git_branch: {branch or 'unavailable'}",
        f"- git_status_capture: {capture}",
        "- git_status:",
        _text_block(shown),
    ])
    return "\n".join(lines), "\n".join(commands)


def _git_root(start: Path) -> Path | None:
    current = start.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _run_git(root: Path, args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", type(exc).__name__
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _one_line(value: object) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _text_block(text: str) -> str:
    body = text if text.endswith("\n") or not text else text
    fence = "```"
    while fence in body:
        fence += "`"
    return f"{fence}text\n{body}\n{fence}"


def _json_fence(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}json\n{text}\n{fence}\n"


def detail_log_path(log_path: str | Path) -> Path:
    """Sibling of the Markdown log. One JSON object per call; no counts-only receipt."""
    path = Path(log_path)
    return path.with_name(path.name + ".detail.jsonl")


def config_log_path(log_path: str | Path) -> Path:
    """Sibling of the Markdown log. Settings in force for each call."""
    path = Path(log_path)
    return path.with_name(path.name + ".config.jsonl")


def _detail_object(
    seq: int,
    record: ExecutionRecord,
    *,
    arg_text: str | None,
    arg_error: str,
    result_text: str | None,
    result_error: str,
) -> dict[str, Any]:
    """Structured call record. Payloads are the already-redacted JSON text."""
    body: dict[str, Any] = {
        "seq": seq,
        "ts": record.ts,
        "source": record.source,
        "server": record.server,
        "tool": record.tool,
        "attempt": record.attempt,
        "ok": record.ok,
        "blocked": record.blocked,
        "error": record.error,
        "elapsed_s": record.elapsed_s,
        "serialization_status": record.serialization_status,
        "redaction_status": record.redaction_status,
        "write_status": record.write_status,
        "payload_bytes": record.payload_bytes,
    }
    if arg_text is None:
        body["arguments_omitted"] = arg_error or "Error"
    else:
        body["arguments"] = json.loads(arg_text)
    if record.blocked:
        body["result_omitted"] = "blocked"
    elif result_text is None:
        body["result_omitted"] = result_error or "Error"
    else:
        body["result"] = json.loads(result_text)
    return body


def server_receipt_path(log_path: str | Path) -> Path:
    """Sibling of the Markdown log. Counts only; no arguments or results."""
    path = Path(log_path)
    return path.with_name(path.name + ".server.json")


def receipt_identity() -> tuple[str, str]:
    """Task id and server instance for the current process environment."""
    return (
        os.environ.get("YETI_EXEC_TASK_ID", "").strip(),
        os.environ.get("YETI_EXEC_SERVER_INSTANCE", "").strip(),
    )


def _receipt_payload(logger: ExecutionLogger, task_id: str | None = None) -> dict[str, Any]:
    env_task, server_instance = receipt_identity()
    shown = env_task if task_id is None else task_id
    return {
        "role": "server-trace",
        "task_id": shown,
        "server_instance": server_instance,
        "ok": not logger.failures,
        "writes": logger.writes,
        "failed_writes": len(logger.failures),
        "last_error": redact_receipt_error(logger.last_error),
        "logged": dict(logger.logged_tools),
    }


def _atomic_write(dest: Path, payload: dict[str, Any]) -> None:
    _checkpoint("execution_log")
    remote = _remote_executor_for(dest)
    body = json.dumps(payload, sort_keys=True)
    if remote is not None:
        from .execution_probe import deny_live_remote_reason, live_remote_allowed

        if not live_remote_allowed():
            raise OSError(deny_live_remote_reason() or "live remote receipt write denied")
        wrote = remote.write_file(str(dest), body, mkdir=True)
        if not wrote.ok:
            raise OSError((wrote.stderr or wrote.stdout or "could not write the work directory receipt").strip())
        _note_write(dest)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, dest)
    _note_write(dest)
    _mirror_remote(dest, body, append=False, replace=True)


def _overwrite_receipt(dest: Path, payload: dict[str, Any]) -> None:
    _checkpoint("execution_log")
    remote = _remote_executor_for(dest)
    body = json.dumps(payload, sort_keys=True)
    if remote is not None:
        from .execution_probe import deny_live_remote_reason, live_remote_allowed

        if not live_remote_allowed():
            raise OSError(deny_live_remote_reason() or "live remote receipt write denied")
        wrote = remote.write_file(str(dest), body, mkdir=True)
        if not wrote.ok:
            raise OSError((wrote.stderr or wrote.stdout or "could not write the work directory receipt").strip())
        _note_write(dest)
        return
    dest.write_text(body, encoding="utf-8")
    _note_write(dest)
    _mirror_remote(dest, body, append=False, replace=True)


def _checkpoint(kind: str) -> None:
    from .runtime_guard import checkpoint_execution
    checkpoint_execution(kind)


def _ensure_log_dir(directory: Path) -> None:
    remote = _remote_executor_for(directory / "log.md")
    if remote is None:
        directory.mkdir(parents=True, exist_ok=True)
        return
    from .execution_probe import live_remote_allowed, deny_live_remote_reason

    if not live_remote_allowed():
        raise OSError(deny_live_remote_reason() or "live remote log directory denied")
    made = remote.mkdirs(str(directory))
    if not made.ok:
        detail = (made.stderr or made.stdout or "could not create the work directory log folder").strip()
        raise OSError(detail)


def _remote_log_prefix() -> str:
    return str(remote_execution_log_dir() or "").rstrip("/")


def _path_is_remote_log(path: Path) -> bool:
    prefix = _remote_log_prefix()
    text = str(path)
    return bool(prefix) and (text == prefix or text.startswith(prefix + "/"))


def _remote_executor_for(path: Path):
    """Executor for a log path that lives on the SSH work directory.

    The decision uses the path string. It does not resolve the path on this
    machine. A local cache file returns None.
    """
    if not _path_is_remote_log(path):
        return None
    cfg = _loaded_execution()
    if cfg is None:
        return None
    from .executor import Executor

    return Executor(cfg.execution)


def _mirror_remote(local_path: Path, text: str, *, append: bool, replace: bool = False) -> None:
    """Copy one local log write onto the SSH work directory.

    A missing remote directory is created by the executor. A failure is raised
    so the caller records it. This machine does not create that directory.
    Unit tests and offline sessions never open SSH for this mirror.
    """
    prefix = _remote_log_prefix()
    if not prefix or _path_is_remote_log(local_path):
        return
    from .execution_probe import live_remote_allowed

    # Fail-closed for tests/offline: keep the local log, never open SSH to mirror.
    if not live_remote_allowed():
        return
    remote = _remote_executor_for(Path(f"{prefix}/{local_path.name}"))
    if remote is None:
        return
    dest = f"{prefix}/{local_path.name}"
    if append:
        payload = text if text.endswith("\n") else text + "\n"
        wrote = remote.append_file(dest, payload, mkdir=True)
        action = "append"
    else:
        if not replace and remote.path_exists(dest):
            return
        wrote = remote.write_file(dest, text, mkdir=True)
        action = "write"
    if not wrote.ok:
        detail = (wrote.stderr or wrote.stdout or f"could not {action} the remote execution log").strip()
        raise OSError(detail)


def _note_write(path: Path) -> None:
    from .runtime_guard import note_completed
    note_completed({"action": "execution_log", "command": str(path), "ok": True})


def publish_server_receipt(
    log_path: str | Path,
    logger: ExecutionLogger,
    task_id: str | None = None,
) -> None:
    """Replace the server receipt. A failed replace must not leave an older success.

    Does not raise and does not change a tool result. The document stores counts
    and a redacted error string, never arguments or result bodies. ``task_id``
    is the file's execution-log id when the server assigned one; otherwise the
    process environment is used.
    """
    dest = server_receipt_path(log_path)
    try:
        _atomic_write(dest, _receipt_payload(logger, task_id))
        return
    except Exception as exc:
        logger._fail(exc)
    try:
        _overwrite_receipt(dest, _receipt_payload(logger, task_id))
        return
    except Exception as exc:
        logger._fail(exc)
    try:
        dest.unlink()
    except Exception as exc:
        logger._fail(exc)


def read_server_receipt(log_path: str | Path | None) -> dict[str, Any] | None:
    if log_path is None:
        return None
    try:
        data = json.loads(server_receipt_path(log_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def server_logged_count(log_path: str | Path | None, tool: str) -> int:
    receipt = read_server_receipt(log_path)
    if not receipt:
        return 0
    logged = receipt.get("logged")
    if not isinstance(logged, dict):
        return 0
    try:
        return int(logged.get(tool, 0))
    except (TypeError, ValueError):
        return 0


def _blank_view(state: str) -> dict[str, Any]:
    return {"state": state, "logged": {}, "ok": False, "failed_writes": 0, "writes": 0}


def receipt_view(
    log_path: str | Path | None,
    *,
    task_id: str | None = None,
    server_instance: str | None = None,
) -> dict[str, Any]:
    """Classify the receipt beside `log_path` for this task and server instance.

    `state` is missing, malformed, mismatch, or current. A current document is
    not by itself proof that every expected call was stored.
    """
    env_task, env_instance = receipt_identity()
    if task_id is None:
        task_id = env_task
    if server_instance is None:
        server_instance = env_instance
    if log_path is None:
        return _blank_view("missing")
    dest = server_receipt_path(log_path)
    try:
        exists = dest.exists()
    except OSError:
        return _blank_view("missing")
    if not exists:
        return _blank_view("missing")
    receipt = read_server_receipt(log_path)
    if not isinstance(receipt, dict):
        return _blank_view("malformed")
    required = ("role", "task_id", "server_instance", "ok", "writes", "failed_writes", "logged")
    if any(key not in receipt for key in required) or not isinstance(receipt.get("logged"), dict):
        return _blank_view("malformed")
    if str(receipt.get("task_id") or "") != task_id or str(receipt.get("server_instance") or "") != server_instance:
        return _blank_view("mismatch")
    logged: dict[str, int] = {}
    for key, value in receipt["logged"].items():
        try:
            logged[str(key)] = int(value)
        except (TypeError, ValueError):
            return _blank_view("malformed")
    try:
        failed_writes = int(receipt.get("failed_writes") or 0)
        writes = int(receipt.get("writes"))
    except (TypeError, ValueError):
        return _blank_view("malformed")
    return {
        "state": "current",
        "logged": logged,
        "ok": receipt.get("ok") is True and failed_writes == 0,
        "failed_writes": failed_writes,
        "writes": writes,
    }


def classify_server_write(before: dict[str, Any] | None, after: dict[str, Any] | None, tool: str) -> str:
    """Return logged, absent, or uncertain for one footprint call.

    `absent` is confirmed only when the receipt after the call is current and
    the tool count did not increase. A missing or unreadable receipt is uncertain.
    """
    after = after or _blank_view("missing")
    before = before or _blank_view("missing")
    if after.get("state") != "current" or before.get("state") not in {"current", "missing"}:
        return "uncertain"
    before_logged = before.get("logged") if before.get("state") == "current" else {}
    after_logged = after.get("logged") if isinstance(after.get("logged"), dict) else {}
    before_n = int(before_logged.get(tool, 0)) if isinstance(before_logged, dict) else 0
    try:
        after_n = int(after_logged.get(tool, 0))
    except (TypeError, ValueError):
        return "uncertain"
    if after_n > before_n:
        return "logged"
    return "absent"


def assess_server_health(
    log_path: str | Path | None,
    *,
    task_id: str,
    server_instance: str,
    expected: dict[str, int] | None,
    uncertain: int = 0,
) -> str | None:
    """Health of this execution's server records.

    None means no server record was required. ok means the current receipt is
    healthy and its counts cover `expected`. Any other value is not success.
    """
    needed = {str(tool): int(count) for tool, count in (expected or {}).items() if int(count) > 0}
    if not needed and int(uncertain or 0) <= 0:
        return None
    view = receipt_view(log_path, task_id=task_id, server_instance=server_instance)
    if view["state"] != "current":
        return str(view["state"])
    if not view["ok"]:
        return "failed"
    covered = view["writes"] >= sum(needed.values()) and all(
        view["logged"].get(tool, 0) >= count for tool, count in needed.items()
    )
    if not covered:
        return "stale"
    if int(uncertain or 0) > 0:
        return "uncertain"
    return "ok"
