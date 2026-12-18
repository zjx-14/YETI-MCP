"""MCP client for the already configured yeti-hpc-slurm server.

One stdio MCP server does not receive a handle to another server's
session. This process therefore opens its own stdio session to the HPC
server entry point and the same executor registry. It does not open SSH.
If that session cannot start, callers get an error and must not fall back.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

_REPO = Path(__file__).resolve().parents[2]
_SHARED: "StdioHpcClient | None" = None
_SHARED_LOCK = threading.Lock()


class HpcUnavailable(RuntimeError):
    """yeti-hpc-slurm could not run the request. This is not a local result."""


def _host_executors_file() -> str:
    """Registry on this machine. A checkout path is not a registry location."""
    raw = os.environ.get("YETI_HOST_STATE_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".cache" / "yeti-mcp"
    path = (base / "executors.local.json").resolve()
    repo = _REPO.resolve()
    if path == repo or repo in path.parents:
        raise HpcUnavailable("executor registry must stay outside the YETI-MCP checkout")
    legacy = _REPO / "mcp-hpc-slurm" / "config" / "executors.local.json"
    if not path.exists() and legacy.is_file():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(legacy.read_bytes())
        except OSError:
            pass
    return str(path)


def _abs_registry_path(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return _host_executors_file()
    path = Path(text).expanduser()
    resolved = path.resolve() if path.is_absolute() else (_REPO / path).resolve()
    repo = _REPO.resolve()
    if resolved.name == "executors.local.json" and (resolved == repo or repo in resolved.parents):
        return _host_executors_file()
    return str(resolved)


def open_child_errlog() -> BinaryIO:
    """Stderr for the nested HPC server. Never this process's stdout or stderr.

    Cursor keeps the MCP connection on both of those descriptors. The nested
    server copies its stderr onto fd 1 while it serves, so a child that
    inherits this process's stderr writes onto that connection and the
    session stops answering tool calls. The log stays under the host state
    directory. If that file cannot be opened, the child writes to the null
    device instead of the connection.
    """
    from .config import host_state_dir

    try:
        directory = host_state_dir("logs")
        directory.mkdir(parents=True, exist_ok=True)
        stream = open(directory / "hpc-stdio.log", "ab", buffering=0)
    except OSError:
        stream = open(os.devnull, "ab", buffering=0)
    if stream.fileno() in {0, 1, 2}:
        stream.close()
        raise HpcUnavailable("nested HPC stderr landed on the MCP connection")
    return stream


def launch_parameters() -> tuple[str, list[str], dict[str, str], str]:
    """Command that serves yeti-hpc-slurm. Connection settings stay in its registry."""
    server = _REPO / "mcp-hpc-slurm" / "server.py"
    script = _REPO / "scripts" / "run_yeti_hpc_mcp.sh"
    command = str(script)
    raw_args = os.environ.get("FOOTPRINT_HPC_MCP_ARGS", "").strip()
    args = shlex.split(raw_args) if raw_args else []
    if not script.is_file() or not server.is_file():
        raise HpcUnavailable(
            f"yeti-hpc-slurm launcher is not available at {script}. "
            "No SSH or local fallback."
        )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO / "mcp-footprinting-agent")
    configured = os.environ.get("FOOTPRINT_HPC_EXECUTORS_FILE", "").strip()
    env["HPC_EXECUTORS_FILE"] = _abs_registry_path(configured)
    for key in (
        "HPC_TRANSPORT",
        "HPC_SSH_HOST",
        "HPC_SCHEDULER",
        "HPC_SLURM_PARTITION",
        "HPC_EXECUTOR_ID",
        "HPC_DEFAULT_EXECUTOR",
    ):
        env.pop(key, None)
    return command, args, env, str(_REPO)


def decode_tool_result(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and structured:
        return structured
    if getattr(result, "isError", False):
        text = _text(result)
        raise HpcUnavailable(text or "yeti-hpc-slurm tool failed. No SSH or local fallback.")
    raw = _text(result)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": False, "returncode": 1, "stdout": raw, "stderr": "", "error": "non-JSON tool result"}
    if isinstance(parsed, dict):
        return parsed
    return {"ok": False, "returncode": 1, "stdout": "", "stderr": "", "error": "non-object tool result"}


def _text(result: Any) -> str:
    chunks = [
        getattr(block, "text", "")
        for block in getattr(result, "content", []) or []
        if getattr(block, "text", "")
    ]
    return "\n".join(chunks).strip()


def _unavailable(detail: str) -> HpcUnavailable:
    text = (detail or "yeti-hpc-slurm is unavailable").strip()
    if "No SSH or local fallback" not in text:
        text = f"{text}. No SSH or local fallback."
    return HpcUnavailable(text)


class StdioHpcClient:
    """One stdio session. A failed session is closed before another call starts one."""

    def __init__(
        self,
        command: str,
        args: list[str],
        env: dict[str, str],
        cwd: str,
        *,
        ready_timeout: float = 30.0,
        initialize_timeout: float = 25.0,
    ):
        self._command = command
        self._args = args
        self._env = env
        self._cwd = cwd
        self._ready_timeout = ready_timeout
        self._initialize_timeout = initialize_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._call_lock = threading.Lock()
        self._session: Any = None
        self._stop: asyncio.Event | None = None
        self._child_pid: int | None = None
        self._error = ""

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: int | None = None) -> dict[str, Any]:
        """Run one tool call. Overlapping callers wait; a broken session is not reused."""
        with self._call_lock:
            self._ensure_locked()
            session = self._session
            loop = self._loop
            if session is None or loop is None:
                raise _unavailable(self._error)
            limit = max(5, int(timeout or 120) + 15)
            future = asyncio.run_coroutine_threadsafe(session.call_tool(name, arguments), loop)
            try:
                result = future.result(timeout=limit)
            except Exception as exc:
                future.cancel()
                self._retire_locked()
                raise _unavailable(f"yeti-hpc-slurm call failed: {exc}") from exc
            return decode_tool_result(result)

    def close(self) -> None:
        """Stop the session and wait until its child process has been terminated."""
        self._signal_stop()
        acquired = self._call_lock.acquire(timeout=5)
        try:
            if acquired:
                self._session = None
            thread = self._thread
        finally:
            if acquired:
                self._call_lock.release()
        self._join_or_kill(thread)

    def _ensure_locked(self) -> None:
        thread = self._thread
        loop = self._loop
        if (
            thread is not None and thread.is_alive()
            and self._session is not None and loop is not None and not loop.is_closed()
        ):
            return
        if thread is not None and thread.is_alive():
            self._retire_locked()
            if self._thread is not None and self._thread.is_alive():
                raise _unavailable("yeti-hpc-slurm client is still shutting down")
        self._ready.clear()
        self._error = ""
        self._session = None
        self._loop = None
        self._stop = None
        # Interpreter shutdown joins non-daemon threads before atexit. This
        # thread waits for close(), and close() runs from atexit, so a
        # non-daemon thread deadlocks exit and leaves the child connected.
        self._thread = threading.Thread(
            target=self._thread_main, name="yeti-hpc-client", daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(self._ready_timeout):
            self._retire_locked()
            raise _unavailable(
                f"yeti-hpc-slurm did not become ready within {self._ready_timeout:g}s"
            )
        if self._session is None:
            raise _unavailable(self._error)

    def _retire_locked(self) -> None:
        self._session = None
        thread = self._thread
        self._signal_stop()
        self._join_or_kill(thread)

    def _signal_stop(self) -> None:
        loop = self._loop
        stop = self._stop
        if loop is None or stop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(stop.set)
        except RuntimeError:
            pass

    def _join_or_kill(self, thread: threading.Thread | None) -> None:
        """Join the client thread. Kill the child if the loop does not leave."""
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2)
            if thread.is_alive():
                self._terminate_child()
                self._stop_loop()
                thread.join(timeout=2)
        if thread is None or not thread.is_alive():
            self._thread = None
            self._loop = None
            self._stop = None
            self._child_pid = None

    def _stop_loop(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass

    def _remember_child(self) -> None:
        found = self._matching_child_pids()
        if found:
            self._child_pid = max(found)

    def _matching_child_pids(self) -> list[int]:
        if not self._args:
            return []
        listed = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid=,command="],
            check=False, capture_output=True, text=True,
        )
        me = os.getpid()
        found: list[int] = []
        for line in listed.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid, ppid, command = int(parts[0]), int(parts[1]), parts[2]
            if ppid != me:
                continue
            base = os.path.basename(self._command)
            if self._command not in command and base not in command:
                continue
            if any(arg not in command for arg in self._args):
                continue
            found.append(pid)
        return found

    def _terminate_child(self) -> None:
        pids = [self._child_pid] if self._child_pid else self._matching_child_pids()
        live = [pid for pid in pids if pid and self._child_command_matches(pid)]
        for pid in live:
            self._signal_group(pid, signal.SIGTERM)
        deadline = time.time() + 2
        while time.time() < deadline and any(self._alive(pid) for pid in live):
            time.sleep(0.05)
        for pid in live:
            if self._alive(pid):
                self._signal_group(pid, signal.SIGKILL)

    def _child_command_matches(self, pid: int) -> bool:
        listed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False, capture_output=True, text=True,
        )
        command = listed.stdout.strip()
        if not command:
            return False
        base = os.path.basename(self._command)
        if self._command not in command and base not in command:
            return False
        return all(arg in command for arg in self._args)

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def _signal_group(pid: int, sig: int) -> None:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return
        try:
            if pgid == os.getpgrp():
                os.kill(pid, sig)
            else:
                os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return

    def _thread_main(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except Exception as exc:
            self._error = str(exc)
            self._session = None
            self._ready.set()
        finally:
            if self._loop is not None and not self._loop.is_closed():
                self._loop.close()

    async def _serve(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self._stop = asyncio.Event()
        params = StdioServerParameters(
            command=self._command, args=self._args, env=self._env, cwd=self._cwd,
        )
        errlog = open_child_errlog()
        try:
            async with stdio_client(params, errlog=errlog) as (read, write):
                self._remember_child()
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), self._initialize_timeout)
                    self._session = session
                    self._ready.set()
                    await self._stop.wait()
        except Exception as exc:
            self._error = str(exc)
            self._session = None
            self._ready.set()
        finally:
            errlog.close()


def get_client() -> StdioHpcClient:
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            command, args, env, cwd = launch_parameters()
            _SHARED = StdioHpcClient(command, args, env, cwd)
        return _SHARED


def reset_client() -> None:
    """Close the cached session and its child process."""
    global _SHARED
    with _SHARED_LOCK:
        client = _SHARED
        _SHARED = None
    if client is not None:
        client.close()


atexit.register(reset_client)
