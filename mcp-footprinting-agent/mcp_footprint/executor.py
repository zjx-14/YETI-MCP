"""Execution backend: local shell, or yeti-hpc-slurm for a selected executor.

Local mode runs on this machine and does not open SSH. SSH mode does not open
SSH either: it calls yeti-hpc-slurm with ``executor_id`` and stops if that
service is unavailable. Slurm and Apptainer run only when ``scheduler`` and
``container_runtime`` select them. Commands are built here; the host that
receives them is chosen by the HPC executor registry.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .config import ExecutionConfig


def _remote_failure_state(detail: str) -> str:
    text = detail.lower()
    if "permission denied" in text or "operation not permitted" in text:
        return "inaccessible"
    if "no such file" in text or "not a directory" in text:
        return "missing"
    return "transport_error"


@dataclass
class CommandResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    command: str


@dataclass(frozen=True)
class PathStatus:
    """One path on the execution host, not on the MCP client."""

    path: str
    state: str  # present | missing | inaccessible | transport_error
    kind: str = ""  # file | directory | other
    detail: str = ""


def _apptainer_cachedir(env_prefix: str, containers_dir: str) -> str:
    """Cache directory recorded beside a pull, from the Apptainer prefix or layout."""
    text = str(env_prefix or "")
    marker = "APPTAINER_CACHEDIR="
    if marker in text:
        rest = text.split(marker, 1)[1].lstrip()
        try:
            parts = shlex.split(rest, posix=True)
        except ValueError:
            parts = []
        if parts:
            return parts[0].rstrip(";")
    containers = str(containers_dir or "").strip().rstrip("/")
    if containers.endswith("/containers"):
        return containers[: -len("/containers")] + "/apptainer_cache"
    return ""


def remote_executor_id(cfg: object) -> str:
    """Executor name passed to yeti-hpc-slurm. ``ssh_host`` is only a legacy name."""
    explicit = str(getattr(cfg, "executor_id", "") or "").strip()
    if explicit:
        return explicit
    return str(getattr(cfg, "ssh_host", "") or "").strip()


def _shared_code_target(executor: "Executor", remote_dir: str) -> bool:
    """True when a copy would replace the configured shared code directory."""
    host = getattr(executor, "host_config", None)
    if host is None:
        return False
    target = str(remote_dir or "").rstrip("/")
    if not target:
        return False
    for attr in ("drivers_dir", "pipeline_repo", "pipeline_repo_staged"):
        value = str(getattr(host, attr, "") or "").rstrip("/")
        if value and value == target:
            return True
    return False


def _pull_should_retry(result: CommandResult) -> bool:
    """Network failures can be retried on a mirror. A missing tag should not."""
    from .download_route import classify_failure, relayable

    text = f"{result.stderr}\n{result.stdout}"
    kind = classify_failure(None, result.stdout, result.stderr)
    if relayable(kind):
        return True
    lowered = text.lower()
    return "no route to host" in lowered or "connection refused" in lowered


class Executor:
    """Dispatches shell commands to this machine or to yeti-hpc-slurm."""

    def __init__(self, cfg: ExecutionConfig, timeout: int = 120):
        self.cfg = cfg
        self.timeout = timeout

    def _pull_attempts(self, pull: str) -> list[str]:
        """Planned route first. If that pull fails, the same run tries the other refs."""
        from .docker_mirror import apply_docker_registry_mirror, pull_attempts
        from .step_eta import planned_download

        full = pull_attempts(pull, getattr(self.cfg, "docker_registry_mirror", "") or "")
        planned = planned_download("pull_container_images")
        if not planned:
            return full
        # A failed probe is a warning for the time estimate. After confirmation
        # the full pull still tries docker.io, then each mirror.
        first = pull
        if planned.get("route") == "mirror":
            host = str(planned.get("mirror_host") or "docker.1ms.run")
            first = apply_docker_registry_mirror(pull, host) or pull
        ordered: list[str] = []
        for ref in (first, *full):
            if ref and ref not in ordered:
                ordered.append(ref)
        return ordered

    def _on_this_machine(self) -> bool:
        """Local mode reads this filesystem in Python. SSH keeps Linux commands."""
        return self.cfg.mode != "ssh"

    def _digest_file(self, path: str, algorithm: str) -> str | None:
        try:
            handle = open(path, "rb")
        except OSError:
            return None
        digest = hashlib.new(algorithm)
        try:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        except OSError:
            return None
        finally:
            handle.close()
        return digest.hexdigest()

    @staticmethod
    def _sidecar_digest(path: str) -> str:
        sidecar = Path(path)
        if not sidecar.is_file():
            return ""
        try:
            text = sidecar.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        return text.split()[0].lower() if text else ""

    # -- transport ---------------------------------------------------------
    def _run_local(
        self, command: str, timeout: int | None, input_text: str | None = None,
    ) -> CommandResult:
        from .execution_entry import command_boundary, guard_executor_run, in_command_boundary

        if not in_command_boundary():
            blocked = guard_executor_run(command)
            if blocked:
                return CommandResult(False, 2, "", blocked, command)
            with command_boundary():
                return self._run_local_process(command, timeout, input_text)
        return self._run_local_process(command, timeout, input_text)

    def _run_local_process(self, command, timeout, input_text) -> CommandResult:
        from .execution_entry import isolate_auxiliary_child

        argv = ["bash", "-lc", command]
        try:
            with isolate_auxiliary_child():
                proc = subprocess.run(
                    argv, input=input_text, capture_output=True, text=True,
                    timeout=timeout or self.timeout,
                )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                False, 124, exc.stdout or "", f"timeout after {exc.timeout}s", command,
            )
        return CommandResult(
            proc.returncode == 0, proc.returncode,
            proc.stdout.strip(), proc.stderr.strip(), command,
        )

    def _run_via_hpc(
        self, command: str, timeout: int | None, *, input_text: str | None = None,
    ) -> CommandResult:
        """Ask yeti-hpc-slurm to run ``command``. Never opens SSH from here.

        ``input_text`` is the remote command's stdin. File bodies use it so they
        stay out of the ``bash -lc`` argument list.
        """
        from .execution_entry import command_boundary, guard_executor_run, in_command_boundary

        if not in_command_boundary():
            blocked = guard_executor_run(command)
            if blocked:
                return CommandResult(False, 2, "", blocked, command)
            with command_boundary():
                return self._run_via_hpc_admitted(command, timeout, input_text=input_text)
        return self._run_via_hpc_admitted(command, timeout, input_text=input_text)

    def _run_via_hpc_admitted(
        self, command: str, timeout: int | None, *, input_text: str | None = None,
    ) -> CommandResult:
        from .execution_probe import deny_live_remote_reason, live_remote_allowed
        from .hpc_client import HpcUnavailable, get_client

        # Covers ``run`` and ``_put_text`` (writes bypass ``run``). Unit tests and
        # offline sessions must not open a remote host through this path.
        if not live_remote_allowed():
            return CommandResult(
                False,
                1,
                "",
                deny_live_remote_reason() or "live remote transport denied",
                command,
            )
        executor_id = remote_executor_id(self.cfg)
        if not executor_id:
            return CommandResult(
                False, 2, "",
                "SSH mode requires execution.executor_id or FOOTPRINT_MCP_EXECUTOR_ID. "
                "Direct SSH is disabled. No local fallback.",
                command,
            )
        limit = int(timeout or self.timeout)
        arguments: dict[str, Any] = {
            "executor_id": executor_id,
            "command": command,
            "timeout": limit,
            "dry_run": False,
        }
        if input_text is not None:
            arguments["input_text"] = input_text
        from .execution_entry import isolate_auxiliary_child

        try:
            with isolate_auxiliary_child():
                payload = get_client().call_tool(
                    "execute_command",
                    arguments,
                    timeout=limit,
                )
        except HpcUnavailable as exc:
            return CommandResult(
                False, 1, "",
                f"yeti-hpc-slurm unavailable: {exc}. No SSH or local fallback.",
                command,
            )
        if not isinstance(payload, dict):
            return CommandResult(
                False, 1, "", "yeti-hpc-slurm returned a non-object. No local fallback.", command,
            )
        stderr = str(payload.get("stderr") or "")
        error = str(payload.get("error") or "")
        if error and error not in stderr:
            stderr = f"{stderr}\n{error}".strip()
        code = payload.get("returncode")
        if code is None:
            code = 0 if payload.get("ok") else 1
        try:
            returncode = int(code)
        except (TypeError, ValueError):
            returncode = 1
        return CommandResult(
            bool(payload.get("ok")) and returncode == 0,
            returncode,
            str(payload.get("stdout") or ""),
            stderr,
            command,
        )

    def _hpc_transfer(self, tool: str, arguments: dict[str, Any], command: str,
                      timeout: int) -> tuple[CommandResult, dict[str, Any]]:
        from .execution_probe import deny_live_remote_reason, live_remote_allowed
        from .hpc_client import HpcUnavailable, get_client

        if not live_remote_allowed():
            failure = CommandResult(
                False,
                1,
                "",
                deny_live_remote_reason() or "live remote transport denied",
                command,
            )
            return failure, {}
        executor_id = remote_executor_id(self.cfg)
        if not executor_id:
            failure = CommandResult(
                False, 2, "",
                "SSH mode requires execution.executor_id or FOOTPRINT_MCP_EXECUTOR_ID. "
                "Direct SSH is disabled. No local fallback.",
                command,
            )
            return failure, {}
        try:
            payload = get_client().call_tool(
                tool,
                {"dry_run": False, "executor_id": executor_id, **arguments},
                timeout=timeout,
            )
        except HpcUnavailable as exc:
            return CommandResult(
                False, 1, "",
                f"yeti-hpc-slurm unavailable: {exc}. No SSH or local fallback.",
                command,
            ), {}
        if not isinstance(payload, dict):
            return CommandResult(
                False, 1, "", "yeti-hpc-slurm returned a non-object. No local fallback.", command,
            ), {}
        stderr = str(payload.get("stderr") or "")
        error = str(payload.get("error") or "")
        if error and error not in stderr:
            stderr = f"{stderr}\n{error}".strip()
        code = payload.get("returncode")
        if code is None:
            code = 0 if payload.get("ok") else 1
        try:
            returncode = int(code)
        except (TypeError, ValueError):
            returncode = 1
        return CommandResult(
            bool(payload.get("ok")) and returncode == 0,
            returncode,
            str(payload.get("stdout") or ""),
            stderr,
            command,
        ), payload

    def run(
        self, command: str, timeout: int | None = None, *, effect: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        """Run a shell command and capture output.

        ``effect=False`` is a read. Mutating commands stop when an MCP call's
        identity has drifted since the command was admitted. SSH mode delegates
        to yeti-hpc-slurm and does not run the command on this machine.
        ``input_text`` is stdin. Document bodies use it and stay out of argv.
        A read (``effect=False``) and executor housekeeping do not need an attempt.
        A science command needs the persisted lease. An auxiliary command needs
        a task-scoped record written before this process starts.
        """
        from .execution_entry import command_boundary, guard_executor_run, in_submit_transport, note_executor_run_result

        blocked = guard_executor_run(command, effect=effect)
        if blocked:
            return CommandResult(False, 2, "", blocked, command)
        with command_boundary():
            return self._run_admitted(command, timeout, effect=effect, input_text=input_text)

    def _run_admitted(
        self, command: str, timeout: int | None, *, effect: bool, input_text: str | None,
    ) -> CommandResult:
        from .execution_entry import in_submit_transport, note_executor_run_result

        if effect:
            from .runtime_guard import checkpoint_execution, note_completed
            checkpoint_execution("command")
        if self.cfg.mode == "ssh":
            if input_text is None:
                result = self._run_via_hpc(command, timeout)
            else:
                result = self._run_via_hpc(command, timeout, input_text=input_text)
        else:
            result = self._run_local(command, timeout, input_text)
        if effect:
            note_completed({
                "action": "command",
                "command": command,
                "ok": result.ok,
            })
            if not in_submit_transport():
                note_executor_run_result(command, result.ok)
        return result

    # -- helpers -----------------------------------------------------------
    def mkdirs(self, *paths: str) -> CommandResult:
        quoted = " ".join(shlex.quote(p) for p in paths)
        return self.run(f"mkdir -p {quoted}")

    def chmod_group(self, path: str) -> CommandResult:
        """chmod g+rwx a path on shared team storage (when group_writable is enabled)."""
        if not self.cfg.group_writable:
            return CommandResult(True, 0, "skipped (group_writable=false)", "", "")
        return self.run(f"chmod -R g+rwx {shlex.quote(path)} 2>/dev/null || true")

    def read_file(self, path: str, max_bytes: int | None = 65536) -> CommandResult:
        """Read a remote or local file.

        ``max_bytes`` omitted uses 64 KiB, for a probe of an unknown path.
        ``max_bytes=None`` reads the whole file. Known JSON, a stopped job log,
        and progress files use that path.
        """
        if max_bytes is None:
            return self.run(f"cat {shlex.quote(path)}", effect=False)
        return self.run(f"head -c {int(max_bytes)} {shlex.quote(path)}", effect=False)

    def write_file(self, path: str, content: str, *, mkdir: bool = False) -> CommandResult:
        """Write text on the execution host. The body is not a shell argument."""
        return self._put_text(path, content, append=False, mkdir=mkdir)

    def append_file(self, path: str, content: str, *, mkdir: bool = False) -> CommandResult:
        """Append text on the execution host. Same channel as ``write_file``."""
        return self._put_text(path, content, append=True, mkdir=mkdir)

    def replace_file(self, path: str, content: str) -> CommandResult:
        """Replace ``path`` only after the new body is fully written.

        The previous file is left unchanged until ``os.replace`` or ``mv -f``
        completes. A failed write removes its temporary file and does not
        truncate the destination. This path is not ``write_file``.
        """
        if self._on_this_machine():
            return self._replace_local_file(path, content)
        return self._replace_remote_file(path, content)

    def _replace_local_file(self, path: str, content: str) -> CommandResult:
        command = f"replace {path}"
        from .runtime_guard import checkpoint_execution, note_completed

        checkpoint_execution("command")
        temporary: str | None = None
        try:
            parent = Path(path).parent
            if not parent.is_dir():
                raise OSError(f"directory does not exist: {parent}")
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{Path(path).name}.",
                suffix=".tmp",
                dir=parent,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
            result = CommandResult(True, 0, "", "", command)
        except OSError as exc:
            result = CommandResult(False, 1, "", str(exc), command)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        note_completed({
            "action": "command",
            "command": command,
            "ok": result.ok,
        })
        return result

    def _replace_remote_file(self, path: str, content: str) -> CommandResult:
        """Write a temp file beside ``path``, then ``mv -f`` only if decode succeeds.

        The body is stdin to ``base64 -d`` and is not a shell argument. The
        temporary file and the destination share a directory, so the rename
        stays on one filesystem. The returned result is that command's exit.
        """
        import base64

        payload = base64.b64encode(content.encode("utf-8")).decode("ascii")
        quoted_path = shlex.quote(path)
        parent = path.rsplit("/", 1)[0] if "/" in path else "."
        name = path.rsplit("/", 1)[-1]
        quoted_pattern = shlex.quote(f"{parent}/.{name}.replace.XXXXXX")
        command = (
            f"tmp=$(mktemp {quoted_pattern}) || exit 1; "
            "if base64 -d > \"$tmp\"; then "
            f"mv -f \"$tmp\" {quoted_path} && exit 0; "
            "rc=$?; "
            "else rc=$?; fi; "
            "rm -f \"$tmp\"; exit $rc"
        )
        return self._run_via_hpc(command, None, input_text=payload)

    def _put_text(
        self, path: str, content: str, *, append: bool, mkdir: bool = False,
    ) -> CommandResult:
        if self._on_this_machine():
            if mkdir:
                made = self._ensure_local_directory(str(Path(path).parent))
                if not made.ok:
                    return made
            return self._write_local_file(path, content, append=append)
        import base64
        payload = base64.b64encode(content.encode("utf-8")).decode("ascii")
        redirect = ">>" if append else ">"
        prefix = ""
        if mkdir:
            parent = str(path).rsplit("/", 1)[0]
            prefix = f"mkdir -p {shlex.quote(parent)} && "
        command = f"{prefix}base64 -d {redirect} {shlex.quote(path)}"
        return self._run_via_hpc(command, None, input_text=payload)

    def _ensure_local_directory(self, path: str) -> CommandResult:
        command = f"mkdir {path}"
        from .runtime_guard import checkpoint_execution, note_completed
        checkpoint_execution("command")
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result = CommandResult(False, 1, "", str(exc), command)
        else:
            result = CommandResult(True, 0, "", "", command)
        note_completed({
            "action": "command",
            "command": command,
            "ok": result.ok,
        })
        return result

    def _write_local_file(self, path: str, content: str, *, append: bool = False) -> CommandResult:
        command = f"{'append' if append else 'write'} {path}"
        from .runtime_guard import checkpoint_execution, note_completed
        checkpoint_execution("command")
        try:
            with open(path, "a" if append else "w", encoding="utf-8") as handle:
                handle.write(content)
        except OSError as exc:
            result = CommandResult(False, 1, "", str(exc), command)
        else:
            result = CommandResult(True, 0, "", "", command)
        note_completed({
            "action": "command",
            "command": command,
            "ok": result.ok,
        })
        return result

    def list_dir(self, path: str) -> CommandResult:
        return self.run(f"ls -la {shlex.quote(path)} 2>/dev/null", effect=False)

    def list_regular_files(self, directory: str, *, timeout: int | None = 30) -> CommandResult:
        """List regular files in ``directory`` on this execution backend (local or SSH)."""
        if not is_safe_path(directory):
            return CommandResult(
                False, 1, "", f"unsafe path: {directory}", f"find {directory}",
            )
        quoted = shlex.quote(directory)
        return self.run(
            f"find {quoted} -maxdepth 1 -mindepth 1 -type f -print",
            timeout=timeout,
            effect=False,
        )

    def path_exists(self, path: str, *, timeout: int | None = 30) -> bool:
        """True when ``path`` exists on the execution host (local or SSH)."""
        if not path:
            return False
        res = self.run(f"test -e {shlex.quote(path)}", timeout=timeout, effect=False)
        return res.ok

    def paths_exist(self, paths: Sequence[str], *, timeout: int | None = 60) -> dict[str, bool]:
        """Batch ``test -e`` in one round-trip. Empty paths map to False.

        Used by dataset readiness / ground-truth probes so Mac clients do not
        mistake absent local mounts for missing remote files.
        """
        uniq: list[str] = []
        seen: set[str] = set()
        for p in paths:
            if not p or p in seen:
                continue
            seen.add(p)
            uniq.append(p)
        out = {p: False for p in uniq}
        if not uniq:
            return out
        # One remote shell: print "0:1" / "0:0" per path index (avoid \t escaping).
        parts = [
            f'if test -e {shlex.quote(p)}; then echo "{i}:1"; else echo "{i}:0"; fi'
            for i, p in enumerate(uniq)
        ]
        res = self.run("; ".join(parts), timeout=timeout, effect=False)
        if not res.ok and not res.stdout.strip():
            return out
        for line in res.stdout.splitlines():
            try:
                idx_s, flag = line.split(":", 1)
                idx = int(idx_s)
                if 0 <= idx < len(uniq):
                    out[uniq[idx]] = flag.strip() == "1"
            except ValueError:
                continue
        return out

    def probe_paths(
        self, paths: Sequence[str], *, timeout: int | None = 60,
    ) -> dict[str, PathStatus]:
        """Classify paths on the execution host.

        A failed SSH connection is ``transport_error`` for every path. It is not
        reported as a missing file, and this method does not consult the local
        filesystem when ``mode`` is ssh.
        """
        uniq: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            path = str(raw or "")
            if not path or path in seen:
                continue
            seen.add(path)
            uniq.append(path)
        if not uniq:
            return {}
        if self._on_this_machine():
            return {path: self._local_path_status(path) for path in uniq}
        parts = []
        for index, path in enumerate(uniq):
            quoted = shlex.quote(path)
            parts.append(
                f'if err=$(stat -c %F -- {quoted} 2>&1); then '
                f'printf "%s\\n" "{index} PRESENT $err"; '
                f'else printf "%s\\n" "{index} FAIL $err"; fi'
            )
        res = self.run("; ".join(parts), timeout=timeout, effect=False)
        if not res.stdout.strip():
            detail = (res.stderr or "SSH command failed").strip()
            host = remote_executor_id(self.cfg) or "executor"
            return {
                path: PathStatus(
                    path, "transport_error",
                    detail=f"Could not reach {host}: {detail}",
                )
                for path in uniq
            }
        found: dict[str, PathStatus] = {}
        for line in res.stdout.splitlines():
            bits = line.split(" ", 2)
            if len(bits) < 2:
                continue
            try:
                index = int(bits[0])
            except ValueError:
                continue
            if not 0 <= index < len(uniq):
                continue
            path = uniq[index]
            marker = bits[1]
            rest = bits[2] if len(bits) > 2 else ""
            if marker == "PRESENT":
                kind = "directory" if "directory" in rest else (
                    "file" if "file" in rest else "other"
                )
                found[path] = PathStatus(path, "present", kind, rest)
            else:
                found[path] = PathStatus(path, _remote_failure_state(rest), detail=rest)
        for path in uniq:
            found.setdefault(
                path,
                PathStatus(path, "transport_error", detail="probe returned no status"),
            )
        return found

    def read_prefix(self, path: str, n: int = 64) -> CommandResult:
        """Return the first ``n`` bytes as base64. Does not follow a local fallback."""
        size = max(1, min(int(n), 65536))
        return self.run(f"head -c {size} {shlex.quote(path)} | base64", effect=False)

    def _local_path_status(self, path: str) -> PathStatus:
        target = Path(path)
        try:
            if target.is_symlink() and not target.exists():
                return PathStatus(path, "missing", detail="dangling symlink")
            if target.is_file():
                kind = "file"
            elif target.is_dir():
                kind = "directory"
            elif target.exists():
                kind = "other"
            else:
                return PathStatus(path, "missing")
        except PermissionError as exc:
            return PathStatus(path, "inaccessible", detail=str(exc))
        except OSError as exc:
            return PathStatus(path, "inaccessible", detail=str(exc))
        if not os.access(path, os.R_OK):
            return PathStatus(path, "inaccessible", kind, "not readable")
        return PathStatus(path, "present", kind)

    def paths_byte_size(
        self, paths: Sequence[str], *, timeout: int | None = 120,
    ) -> dict[str, int | None]:
        """Return file sizes on the execution host (missing paths omitted)."""
        uniq: list[str] = []
        seen: set[str] = set()
        for p in paths:
            if not p or p in seen:
                continue
            seen.add(p)
            uniq.append(p)
        out: dict[str, int | None] = {p: None for p in uniq}
        if not uniq:
            return out
        if self._on_this_machine():
            for path in uniq:
                try:
                    info = os.stat(path)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    out[path] = info.st_size
            return out
        parts = [
            f'if test -f {shlex.quote(p)}; then stat -c "%s {i}" {shlex.quote(p)}; fi'
            for i, p in enumerate(uniq)
        ]
        res = self.run("; ".join(parts), timeout=timeout, effect=False)
        if not res.ok and not res.stdout.strip():
            return out
        for line in res.stdout.splitlines():
            try:
                size_s, idx_s = line.split(" ", 1)
                idx = int(idx_s)
                if 0 <= idx < len(uniq):
                    out[uniq[idx]] = int(size_s)
            except ValueError:
                continue
        return out

    def file_md5(self, path: str, *, timeout: int | None = 3600) -> str | None:
        """MD5 hex digest of a file on the execution host (for large downloads)."""
        if not path:
            return None
        if self._on_this_machine():
            return self._digest_file(path, "md5")
        res = self.run(
            f"md5sum -b {shlex.quote(path)} 2>/dev/null | awk '{{print $1}}'",
            timeout=timeout,
            effect=False,
        )
        if not res.ok:
            return None
        digest = (res.stdout or "").strip().lower()
        return digest if len(digest) == 32 else None

    def record_checksums(
        self, path: str, *, timeout: int | None = 3600, record: bool = True,
    ) -> dict[str, str]:
        """Single-file form of :meth:`record_checksums_many`."""
        return self.record_checksums_many([path], timeout=timeout, record=record).get(path, {})

    def record_checksums_many(
        self, paths: Sequence[str], *, timeout: int | None = 3600, record: bool = True,
    ) -> dict[str, dict[str, str]]:
        """md5+sha256 of files on the execution host, in **one** round-trip.

        Returns ``{path: {md5, sha256, prior_md5, prior_sha256}}``. ``prior_*`` is
        whatever ``<path>.md5``/``.sha256`` held before this call, so callers can
        tell an unchanged file from a replaced one. When ``record`` is true the
        sidecars are written for files that do not have them yet — the first record
        is the baseline, so an existing sidecar is never overwritten. Files that
        are absent (or unreadable) are omitted.
        """
        uniq: list[str] = []
        seen: set[str] = set()
        for p in paths or []:
            if p and p not in seen:
                seen.add(p)
                uniq.append(p)
        if not uniq:
            return {}
        if self._on_this_machine():
            return self._record_checksums_local(uniq, record=record)
        w = "1" if record else "0"
        blocks: list[str] = []
        for p in uniq:
            blocks.append(
                f'p={shlex.quote(p)}; '
                'if [ -f "$p" ]; then '
                "pm=$( [ -f \"$p.md5\" ] && awk '{print $1}' \"$p.md5\" || true ); "
                "ps=$( [ -f \"$p.sha256\" ] && awk '{print $1}' \"$p.sha256\" || true ); "
                "cm=$(md5sum -- \"$p\" 2>/dev/null | awk '{print $1}'); "
                "cs=$(sha256sum -- \"$p\" 2>/dev/null | awk '{print $1}'); "
                "printf '%s\\t%s\\t%s\\t%s\\t%s\\n' \"$p\" \"$pm\" \"$ps\" \"$cm\" \"$cs\"; "
                f'if [ "{w}" = 1 ]; then '
                "  [ -n \"$pm\" ] || [ -z \"$cm\" ] || printf '%s  %s\\n' \"$cm\" \"$p\" > \"$p.md5\"; "
                "  [ -n \"$ps\" ] || [ -z \"$cs\" ] || printf '%s  %s\\n' \"$cs\" \"$p\" > \"$p.sha256\"; "
                "fi; fi"
            )
        res = self.run("; ".join(blocks), timeout=timeout, effect=bool(record))
        out: dict[str, dict[str, str]] = {}
        if not res.ok and not res.stdout.strip():
            return out
        for line in res.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) < 5 or not fields[0]:
                continue
            key = fields[0]
            prior_md5, prior_sha, md5, sha = (f.strip().lower() for f in fields[1:5])
            if not md5 and not sha:
                continue
            out[key] = {
                "md5": md5,
                "sha256": sha,
                "prior_md5": prior_md5,
                "prior_sha256": prior_sha,
            }
        return out

    def _record_checksums_local(self, paths: Sequence[str], *, record: bool) -> dict[str, dict[str, str]]:
        """Same sidecar rules as the remote md5sum/sha256sum script."""
        out: dict[str, dict[str, str]] = {}
        for path in paths:
            if not os.path.isfile(path):
                continue
            md5 = self._digest_file(path, "md5") or ""
            sha = self._digest_file(path, "sha256") or ""
            if not md5 and not sha:
                continue
            prior_md5 = self._sidecar_digest(path + ".md5")
            prior_sha = self._sidecar_digest(path + ".sha256")
            if record:
                from .runtime_guard import checkpoint_execution, note_completed
                checkpoint_execution("checksum")
                if not prior_md5 and md5:
                    Path(path + ".md5").write_text(f"{md5}  {path}\n", encoding="utf-8")
                if not prior_sha and sha:
                    Path(path + ".sha256").write_text(f"{sha}  {path}\n", encoding="utf-8")
                note_completed({"action": "checksum", "command": path, "ok": True})
            out[path] = {
                "md5": md5,
                "sha256": sha,
                "prior_md5": prior_md5,
                "prior_sha256": prior_sha,
            }
        return out

    def file_sha256(self, path: str, *, timeout: int | None = 3600) -> str | None:
        """SHA-256 hex digest of a file on the execution host."""
        if not path:
            return None
        if self._on_this_machine():
            return self._digest_file(path, "sha256")
        res = self.run(
            f"sha256sum -b {shlex.quote(path)} 2>/dev/null | awk '{{print $1}}'",
            timeout=timeout,
            effect=False,
        )
        return _last_hex_digest(res.stdout, 64)

    def sync_drivers(
        self,
        local_dir: str,
        remote_dir: str,
        excludes: list[str] | None = None,
    ) -> CommandResult:
        """Stage the repo's driver scripts on the exec host (bind source).

        local mode: no-op if they are already the same path; otherwise copy.
        ssh mode: yeti-hpc-slurm copies the tree to the selected executor.
        """
        if not remote_dir:
            return CommandResult(False, 1, "", "drivers_dir not configured", "")
        if _shared_code_target(self, remote_dir):
            return CommandResult(
                False, 2, "",
                "refusing to overwrite a shared drivers or pipeline directory; "
                "publish a caller version instead",
                "",
            )
        if self.cfg.mode == "ssh":
            from .runtime_guard import checkpoint_execution, note_completed
            checkpoint_execution("sync")
            command = f"sync {local_dir} {remote_dir}"
            arguments: dict[str, Any] = {
                "local_dir": local_dir, "remote_dir": remote_dir,
            }
            if excludes:
                arguments["excludes"] = list(excludes)
            result, _payload = self._hpc_transfer(
                "sync_directory",
                arguments,
                command,
                300,
            )
            note_completed({"action": "sync", "command": command, "ok": result.ok})
            return result
        # local
        if Path(local_dir).resolve() == Path(remote_dir).resolve():
            return CommandResult(True, 0, "same path, no copy needed", "", "")
        return self.run(f"mkdir -p {shlex.quote(remote_dir)} && "
                        f"cp -a {shlex.quote(local_dir.rstrip('/'))}/. {shlex.quote(remote_dir)}/")

    def sync_tree(
        self,
        local_dir: str,
        remote_dir: str,
        excludes: list[str] | None = None,
    ) -> CommandResult:
        """Rsync/copy a directory tree (bundled pipeline, etc.). Same semantics as sync_drivers."""
        return self.sync_drivers(local_dir, remote_dir, excludes=excludes)

    def fetch_file(self, remote_path: str, local_dir: str, *,
                   timeout: int = 300) -> tuple[CommandResult, str | None]:
        """Copy one file from the execution host to ``local_dir`` on THIS host.

        ssh mode: yeti-hpc-slurm copies the file from the selected executor.
        local mode: a plain copy (no-op when the file already lives in
        ``local_dir``). Returns (result, local_path).
        """
        name = Path(remote_path).name
        if not name:
            return CommandResult(False, 1, "", f"not a file path: {remote_path}", ""), None
        dest = str(Path(local_dir) / name)
        if self.cfg.mode == "ssh":
            from .runtime_guard import checkpoint_execution, note_completed
            checkpoint_execution("fetch")
            command = f"fetch {remote_path}"
            result, payload = self._hpc_transfer(
                "fetch_remote_file",
                {"remote_path": remote_path, "local_dir": local_dir},
                command,
                timeout,
            )
            note_completed({"action": "fetch", "command": command, "ok": result.ok})
            local_path = str(payload.get("local_path") or dest) if result.ok else None
            return result, local_path
        if str(Path(remote_path).resolve()) == str(Path(dest).resolve()):
            return CommandResult(True, 0, "same path, no copy needed", "", ""), dest
        res = self.run(f"mkdir -p {shlex.quote(local_dir)} && "
                       f"cp -f {shlex.quote(remote_path)} {shlex.quote(dest)}", timeout=timeout)
        return res, dest if res.ok else None

    def send_file(self, local_path: str, remote_path: str, *,
                  timeout: int = 7200) -> CommandResult:
        """Copy one file from this machine to ``remote_path`` on the execution host.

        SSH mode stages a one-file directory with yeti-hpc-slurm, then moves it
        into place. The staging directory is not the destination's parent, so
        the sync cannot delete neighboring files.
        """
        import shutil
        import tempfile

        local = Path(local_path)
        if not local.is_file():
            return CommandResult(False, 1, "", f"missing local file: {local_path}", "")
        remote_path = str(remote_path)
        if not remote_path.startswith("/") or "\n" in remote_path or "\x00" in remote_path:
            return CommandResult(False, 1, "", "remote path must be an absolute file", "")
        remote_name = Path(remote_path).name
        if not remote_name:
            return CommandResult(False, 1, "", f"not a file path: {remote_path}", "")
        if self.cfg.mode != "ssh":
            dest = Path(remote_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local, dest)
            return CommandResult(True, 0, str(dest), "", "")
        stage = remote_path + ".relay"
        with tempfile.TemporaryDirectory(prefix="yeti-relay-") as tmp:
            staged = Path(tmp) / remote_name
            try:
                os.link(local, staged)
            except OSError:
                shutil.copyfile(local, staged)
            from .runtime_guard import checkpoint_execution, note_completed
            checkpoint_execution("sync")
            command = f"send {local_path} {remote_path}"
            result, _payload = self._hpc_transfer(
                "sync_directory",
                {"local_dir": tmp, "remote_dir": stage},
                command,
                timeout,
            )
            note_completed({"action": "sync", "command": command, "ok": result.ok})
        if not result.ok:
            self.run(f"rm -rf {shlex.quote(stage)}", timeout=60)
            return result
        parent = str(Path(remote_path).parent)
        moved = self.run(
            f"mkdir -p {shlex.quote(parent)} && "
            f"mv -f {shlex.quote(stage + '/' + remote_name)} {shlex.quote(remote_path)} && "
            f"rm -rf {shlex.quote(stage)}",
            timeout=120,
        )
        if not moved.ok:
            self.run(f"rm -rf {shlex.quote(stage)}", timeout=60)
        return moved

    def probe_pull_states(self, images: Sequence[str]) -> dict[str, str]:
        """Classify a missing image as still installing, failed, or not started.

        The check is on the execution host. A live pid means the pull is not
        tied to the MCP process that started it.
        """
        files = [str(path) for path in images if str(path or "").endswith(".sif")]
        if not files:
            return {}
        parts = []
        for index, path in enumerate(files):
            image = shlex.quote(path)
            pid = shlex.quote(path + ".pull.pid")
            rc = shlex.quote(path + ".pull.exit")
            parts.append(
                f"if test -f {pid} && kill -0 \"$(cat {pid})\" 2>/dev/null; then "
                f"echo {index} installing; "
                f"elif rc=$(cat {rc} 2>/dev/null || true); test -n \"$rc\" && test \"$rc\" != 0; then "
                f"echo {index} failed; "
                f"else echo {index} absent; fi"
            )
        result = self.run("; ".join(parts), timeout=60, effect=False)
        out: dict[str, str] = {}
        for line in (result.stdout or "").splitlines():
            bits = line.split()
            if len(bits) != 2:
                continue
            try:
                index = int(bits[0])
            except ValueError:
                continue
            if 0 <= index < len(files) and bits[1] in {"installing", "failed", "absent"}:
                out[files[index]] = bits[1]
        return out

    def _detached_install(
        self,
        *,
        present: str,
        inner: str,
        state_prefix: str,
        env: str = "",
        cache_dir: str = "",
    ) -> CommandResult:
        """Start an install in its own session and return without waiting for it.

        ``setsid`` and a closed stdin keep the install alive after this SSH
        command, and after the MCP process that issued it, has exited.
        """
        parent = shlex.quote(str(Path(state_prefix).parent))
        pid = shlex.quote(state_prefix + ".pull.pid")
        rc = shlex.quote(state_prefix + ".pull.exit")
        log = shlex.quote(state_prefix + ".pull.log")
        prefix = env
        if prefix and not prefix.endswith(";"):
            prefix += "; "
        baseline = ""
        if cache_dir:
            cache_q = shlex.quote(cache_dir)
            cache0 = shlex.quote(state_prefix + ".pull.cache0")
            baseline = (
                f"cache0=0; "
                f"if [ -d {cache_q} ]; then "
                f"cache0=$(du -sb {cache_q} 2>/dev/null | awk 'NR==1{{print $1}}'); "
                f"fi; "
                f"echo ${{cache0:-0}} > {cache0}; "
            )
        command = (
            f"{prefix}mkdir -p {parent}; "
            f"if {present}; then echo present; exit 0; fi; "
            f"if test -f {pid} && kill -0 \"$(cat {pid})\" 2>/dev/null; then "
            f"echo installing; exit 0; fi; "
            f"rc=$(cat {rc} 2>/dev/null || true); "
            f"if test -n \"$rc\" && test \"$rc\" != 0; then "
            f"mv -f {log} {shlex.quote(state_prefix + '.pull.log.failed')} 2>/dev/null || true; "
            f"rm -f {rc} {pid}; "
            f"fi; "
            f"rm -f {rc}; "
            f"{baseline}"
            f"setsid nohup bash -c {shlex.quote(inner)} </dev/null >{log} 2>&1 & "
            f"echo $! > {pid}; "
            f"echo installing; exit 0"
        )
        from .execution_entry import AUXILIARY_EFFECT, operation_declaration

        with operation_declaration(AUXILIARY_EFFECT):
            return self.run(command, timeout=120)

    def ensure_image(
        self,
        image: str,
        pull: str | None,
        *,
        progress_file: str = "",
        drivers_dir: str = "",
        apptainer_env_prefix: str = "",
    ) -> CommandResult:
        """Make a container image present on the submit host (pull if missing).

        Runs on the login/local host — NOT inside a job — because HPC compute
        nodes have no network. No-op if the image is already present.
        """
        if not image:
            return CommandResult(False, 1, "", "no image configured", "")
        if self.cfg.container_runtime == "docker":
            ref = pull or image
            inspect = (
                f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1"
            )
            check = self.run(inspect, timeout=120, effect=False)
            if check.ok:
                return CommandResult(True, 0, "present", "", inspect)
            attempts = self._pull_attempts(ref)
            if not attempts:
                from .step_eta import planned_download

                planned = planned_download("pull_container_images") or {}
                return CommandResult(
                    False, 1, "",
                    str(planned.get("note") or "this image download in the plan does not work"),
                    "",
                )
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", image).strip("._") or "image"
            root = str(self.cfg.containers_dir or "/tmp").rstrip("/")
            state = progress_file or f"{root}/.pulls/{safe}"
            quoted_refs = " ".join(shlex.quote(item) for item in attempts)
            inner = (
                f"ok=1; "
                f"for ref in {quoted_refs}; do "
                f"docker pull \"$ref\" && ok=0 && break; "
                f"done; "
                f"echo $ok > {shlex.quote(state + '.pull.exit')}; "
                f"exit $ok"
            )
            return self._detached_install(
                present=f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1",
                inner=inner,
                state_prefix=state,
            )
        if (self.cfg.container_runtime or "").strip().lower() != "apptainer":
            return CommandResult(
                False, 2, "",
                "container_runtime must be 'docker' or 'apptainer' before an image "
                f"is pulled, got {self.cfg.container_runtime!r}. "
                "An omitted runtime does not select Apptainer.",
                "",
            )
        # Apptainer on the execution host only: ``pull`` is already mirror + @digest
        # from MCP (``registry/image-lock.yaml`` read on the MCP side). No MCP Python
        # package or pull helper scripts on the workstation.
        if not pull:
            check = self.run(f"test -f {shlex.quote(image)} && echo present", effect=False)
            if check.stdout.strip() == "present":
                return CommandResult(True, 0, "present", "", "")
            return CommandResult(False, 1, "", f"{image} missing and no pull ref", "")
        if "://" not in pull:
            pull = "docker://" + pull
        digest_sidecar = ""
        if "@" in pull:
            digest_part = pull.rsplit("@", 1)[-1]
            if image.endswith(".sif"):
                sidecar = f"{image[:-4]}.digest"
            else:
                sidecar = f"{image}.digest"
            digest_sidecar = (
                f" && printf '%s\\n' {shlex.quote(digest_part)} > {shlex.quote(sidecar)}"
            )
        # Record the built .sif's own md5/sha256 beside it (provenance for the
        # artifact, on top of the OCI digest pinning the pull ref).
        checksum_sidecars = ""
        if image.endswith(".sif") and not self._on_this_machine():
            checksum_sidecars = (
                f" && md5sum {shlex.quote(image)} > {shlex.quote(image + '.md5')}"
                f" && sha256sum {shlex.quote(image)} > {shlex.quote(image + '.sha256')}"
            )
        env = (apptainer_env_prefix or "").strip()
        if env and not env.endswith(";"):
            env += "; "
        attempts = self._pull_attempts(pull)
        if not attempts:
            from .step_eta import planned_download

            planned = planned_download("pull_container_images") or {}
            return CommandResult(
                False, 1, "",
                str(planned.get("note") or "this image download in the plan does not work"),
                "",
            )
        quoted_refs = " ".join(shlex.quote(ref) for ref in attempts)
        rc_file = image + ".pull.exit"
        image_q = shlex.quote(image)
        inner = (
            f"export PATH=$HOME/.local/bin:$PATH; "
            f"ok=1; "
            f"for ref in {quoted_refs}; do "
            f"try=0; "
            f"while [ \"$try\" -lt 4 ]; do "
            f"try=$((try+1)); "
            f"err=$(mktemp /tmp/yeti-pull-err.XXXXXX); "
            f"if apptainer pull {image_q} \"$ref\" >\"$err\" 2>&1; then "
            f"cat \"$err\"; rm -f \"$err\"; true{digest_sidecar}{checksum_sidecars}; ok=0; break; "
            f"fi; "
            f"cat \"$err\"; "
            f"if grep -q TOOMANYREQUESTS \"$err\" || grep -q 'rate limit' \"$err\"; then "
            f"rm -f {image_q} \"$err\"; sleep $((try * 30)); continue; "
            f"fi; "
            f"rm -f \"$err\"; break; "
            f"done; "
            f"[ \"$ok\" -eq 0 ] && break; "
            f"rm -f {image_q}; "
            f"done; "
            f"echo $ok > {shlex.quote(rc_file)}; "
            f"exit $ok"
        )
        result = self._detached_install(
            present=f"test -f {shlex.quote(image)}",
            inner=inner,
            state_prefix=image,
            env=f"{env}export PATH=$HOME/.local/bin:$PATH",
            cache_dir=_apptainer_cachedir(env, str(self.cfg.containers_dir or "")),
        )
        if (
            self._on_this_machine()
            and result.ok
            and image.endswith(".sif")
            and result.stdout.strip() != "present"
            and os.path.isfile(image)
        ):
            self.record_checksums(image)
        return result

    def _remote_biotools_ready(self, inner_cmd: str) -> tuple[bool, bool | None]:
        """Ask the execution host whether apptainer and the locked SIF are present.

        The client machine is not the container host. A local ``which`` or a
        local sidecar read would refuse a job that the execution host can run.
        """
        from .config import Config
        from .image_lock import lock_row_for_sif_path
        from .runs import _command_sif

        which = self.run("command -v apptainer", effect=False, timeout=30)
        present = bool(which.ok and (which.stdout or "").strip())
        sif = _command_sif(inner_cmd, "biotools.sif")
        if not sif:
            return present, None
        hit = lock_row_for_sif_path(Config(), sif)
        expected = ""
        if hit:
            expected = str(hit[1].get("image_digest") or "").strip().lower()
        sidecar = str(Path(sif).with_suffix(".digest"))
        checked = self.run(
            f"test -f {shlex.quote(sif)} && cat {shlex.quote(sidecar)}",
            effect=False,
            timeout=30,
        )
        recorded = (checked.stdout or "").strip().lower()
        if not expected:
            ready = bool(checked.ok and recorded)
        else:
            ready = bool(checked.ok and recorded == expected)
        return present, ready

    # -- job submission ----------------------------------------------------
    def submit(self, *, run_dir: str, job_name: str, inner_cmd: str,
               partition: str, cpus: int, mem: str, time: str,
               gres: str | None = None) -> tuple[CommandResult, str | None]:
        """Submit ``inner_cmd`` as a job. Returns (result, job_id_or_None).

        The script is written to ``job.sbatch`` or ``job.sh`` first. The launch
        command only names that path. Chromosome verification for an SSH
        executor runs before that script and before ``sbatch``.

        A science launch needs the persisted attempt lease. An auxiliary
        launch needs the auxiliary authorization. A task id is not a lease.
        """
        from .execution_entry import submit_authorization

        blocked = submit_authorization()
        if blocked:
            return CommandResult(False, 2, "", blocked, ""), None
        if getattr(self, "_chromosome_gate_done", None) == run_dir:
            self._chromosome_gate_done = None
        else:
            from .chromosome_gate import refuse_submit

            refused = refuse_submit(self, run_dir, execution=inner_cmd)
            if refused:
                self.chromosome_inspection = refused.get("chromosome_compatibility")
                return CommandResult(False, 2, "", str(refused.get("error") or ""), ""), None
        from .runs import container_preflight

        apptainer_present = None
        sif_ready = None
        if not self._on_this_machine() and "apptainer exec" in (inner_cmd or ""):
            apptainer_present, sif_ready = self._remote_biotools_ready(inner_cmd)
        problem = container_preflight(
            inner_cmd,
            self.cfg.container_runtime,
            apptainer_present=apptainer_present,
            sif_ready=sif_ready,
            lock_cfg=self.cfg,
        )
        if problem:
            return CommandResult(False, 2, "", problem, ""), None
        host = getattr(self, "host_config", None)
        # Prep drivers are already named in the container command. The caller
        # snapshot writes its lock under runs_root, which is the execution
        # host path and is not a writable directory on this client. Those jobs
        # still use the same unlocked launcher as a caller job after its snapshot.
        if host is not None and _prep_driver_command(inner_cmd):
            host = None
        if host is None:
            return self._submit_unlocked(
                run_dir=run_dir, job_name=job_name, inner_cmd=inner_cmd,
                partition=partition, cpus=cpus, mem=mem, time=time, gres=gres,
            )
        from .source_sync import (
            SourceSyncError,
            caller_submission,
            remember_active_job,
            release_reservation,
            reserve_submission,
        )

        with caller_submission(host, self, inner_cmd) as prepared:
            self.caller_sync = prepared
            if not prepared.get("ok"):
                return CommandResult(
                    False, 2, "", str(prepared.get("error") or "caller sync failed"), "",
                ), None
            try:
                reserve_submission(prepared)
            except (OSError, SourceSyncError) as exc:
                return CommandResult(False, 2, "", str(exc), ""), None
            try:
                result, job_id = self._submit_unlocked(
                    run_dir=run_dir, job_name=job_name,
                    inner_cmd=str(prepared.get("command") or inner_cmd),
                    partition=partition, cpus=cpus, mem=mem, time=time, gres=gres,
                )
            except Exception as exc:
                prepared["submit_state"] = "unknown"
                return CommandResult(
                    False, 2, "",
                    "caller submit result is unknown; the activity reservation was kept: "
                    f"{exc}",
                    "",
                ), None
            if job_id:
                try:
                    remember_active_job(prepared, job_id, run_dir)
                except (OSError, SourceSyncError):
                    prepared["submit_state"] = "record_failed"
                return result, job_id
            uncertain = (
                result.ok
                or result.returncode in {124, 255}
                or "timed out" in (result.stderr or "").lower()
            )
            if uncertain:
                prepared["submit_state"] = "unknown"
                return result, None
            try:
                release_reservation(prepared)
            except (OSError, SourceSyncError):
                prepared["submit_state"] = "reserved"
            return result, None

    def _submit_unlocked(self, *, run_dir: str, job_name: str, inner_cmd: str,
                         partition: str, cpus: int, mem: str, time: str,
                         gres: str | None = None) -> tuple[CommandResult, str | None]:
        if self.cfg.scheduler == "slurm" and not str(partition or "").strip():
            return CommandResult(
                False, 2, "",
                "slurm submission requires an explicit partition",
                "",
            ), None
        from .execution_entry import consume_science_launch

        blocked = consume_science_launch()
        if blocked:
            return CommandResult(False, 2, "", blocked, ""), None
        from .execution_entry import submit_transport

        with submit_transport():
            return self._launch_consumed(
                run_dir=run_dir, job_name=job_name, inner_cmd=inner_cmd,
                partition=partition, cpus=cpus, mem=mem, time=time, gres=gres,
            )

    def _launch_consumed(self, *, run_dir: str, job_name: str, inner_cmd: str,
                         partition: str, cpus: int, mem: str, time: str,
                         gres: str | None = None) -> tuple[CommandResult, str | None]:
        if self.cfg.scheduler == "slurm":
            from .mcp_execution import render_sbatch_script
            script = render_sbatch_script(
                run_dir=run_dir, job_name=job_name, inner_cmd=inner_cmd,
                partition=partition, cpus=cpus, mem=mem, time=time, gres=gres,
            )
            path = f"{run_dir}/job.sbatch"
            written = self._put_text(path, script, append=False, mkdir=True)
            if not written.ok:
                return written, None
            # Hold the job when this user's running CPUs are already near the cap.
            # 0 disables the cap. The check runs on the submit host, next to sbatch.
            # The script body is the file above, not part of this command.
            quoted = shlex.quote(path)
            cap = int(getattr(self.cfg.slurm, "user_cpu_cap", 0) or 0)
            if cap > 0 and cpus > 0:
                command = (
                    "running=$(squeue -u \"$USER\" -t R -h -o %C "
                    "| awk '{s+=$1} END{print s+0}'); "
                    f"extra=; if [ $((running + {int(cpus)})) -gt {cap} ]; then extra=--hold; fi; "
                    f"sbatch $extra --parsable {quoted}"
                )
            else:
                command = f"sbatch --parsable {quoted}"
            res = self.run(command, timeout=60)
            job_id = res.stdout.split(";")[0].strip() if res.ok else None
            self._record_job(job_id, run_dir)
            return res, (job_id or None)

        # No scheduler: run detached, capture PID, exit code, and peak RSS.
        #
        # The exit-code file is what makes a finished job interpretable. Without
        # it `ps -p <pid>` is the only signal, and a caller that crashed in two
        # seconds looks exactly like one that succeeded in two hours — both are
        # simply "no longer running". An empty footprints.bed does not
        # disambiguate either, since several callers legitimately produce one.
        #
        # The wrapper writes the code only after the work finishes, so its
        # presence doubles as "this job is complete". It also samples the
        # process tree and writes job.maxrss_kb. Slurm MaxRSS is unavailable
        # when there is no cgroup.
        pid_file = f"{run_dir}/job.pid"
        log_file = f"{run_dir}/job.log"
        rc_file = f"{run_dir}/job.exitcode"
        rss_file = f"{run_dir}/job.maxrss_kb"
        script_path = f"{run_dir}/job.sh"
        measure_path = f"{run_dir}/job_measure.py"
        body = inner_cmd if inner_cmd.endswith("\n") else inner_cmd + "\n"
        written = self._put_text(script_path, body, append=False, mkdir=True)
        if not written.ok:
            return written, None
        measure = Path(__file__).with_name("local_job_measure.py").read_text(encoding="utf-8")
        written_measure = self._put_text(measure_path, measure, append=False, mkdir=True)
        if not written_measure.ok:
            return written_measure, None
        wrapper = (
            f"if command -v python3 >/dev/null 2>&1; then "
            f"exec python3 {shlex.quote(measure_path)} {shlex.quote(script_path)} "
            f"{shlex.quote(log_file)} {shlex.quote(rc_file)} {shlex.quote(rss_file)}; "
            f"fi; "
            f"bash {shlex.quote(script_path)} > {shlex.quote(log_file)} 2>&1; "
            f"echo $? > {shlex.quote(rc_file)}"
        )
        command = (
            f"rm -f {shlex.quote(rc_file)}; "
            f"nohup bash -c {shlex.quote(wrapper)} > /dev/null 2>&1 & "
            f"echo $! | tee {shlex.quote(pid_file)}"
        )
        res = self.run(command, timeout=30)
        pid = res.stdout.strip() if res.ok else None
        self._record_job(pid, run_dir)
        return res, pid

    def _record_job(self, job_id: str | None, run_dir: str) -> None:
        """Keep a durable provenance file. A recording failure does not change submission."""
        if not job_id:
            return
        try:
            from .context_manager import bound_task_id
            from .execution_record import provenance_attempt_ids
            from .job_provenance import record_job_provenance
            from .runtime_identity import planning_runtime

            root = str(getattr(self.cfg, "runs_root", "") or "").strip() or str(Path(run_dir).parent)
            scheduler = self.cfg.scheduler or None
            sync = getattr(self, "caller_sync", None)
            if isinstance(sync, dict) and sync.get("executor_id"):
                executor_id = str(sync["executor_id"])
            elif self.cfg.mode == "ssh":
                executor_id = remote_executor_id(self.cfg) or "local"
            else:
                executor_id = "local"
            logs = f"{run_dir}/job.log" if run_dir and scheduler != "slurm" else None
            remote = None
            if self.cfg.mode == "ssh":
                host = str(getattr(self.cfg, "ssh_host", "") or "").strip() or None
                remote = {
                    "role": "remote_executor",
                    "executor_id": executor_id,
                    "host": host,
                    "runtime_id": None,
                }
            run_id, execution_id = provenance_attempt_ids()
            record_job_provenance(
                root,
                job_id=job_id,
                task_id=bound_task_id(),
                run_id=run_id,
                execution_id=execution_id,
                executor_id=executor_id,
                scheduler=scheduler,
                runtime_identity=planning_runtime(),
                remote_execution=remote,
                work_dir=run_dir or None,
                status="submitted",
                stdout_log=logs,
                stderr_log=logs,
                caller_source=(sync or {}).get("caller_source") if isinstance(sync, dict) else None,
                execution_code_dir=(sync or {}).get("execution_code_dir") if isinstance(sync, dict) else None,
                sync_ok=(sync or {}).get("sync_ok") if isinstance(sync, dict) else None,
                code_source=(sync or {}).get("code_source") if isinstance(sync, dict) else None,
            )
        except Exception:
            return

    def status(self, job_id: str, run_dir: str | None = None) -> dict[str, str]:
        """Query job state (SLURM squeue/sacct, or ps for a local PID)."""
        if self.cfg.scheduler == "slurm":
            q = self.run(
                f"squeue -j {shlex.quote(job_id)} -h -o '%T|%M|%R' 2>/dev/null",
                effect=False,
            )
            if q.ok and q.stdout:
                state, elapsed, reason = (q.stdout.split("|", 2) + ["", ""])[:3]
                out = {"job_id": job_id, "state": state.strip(), "detail": reason.strip(),
                       "source": "squeue"}
                if elapsed.strip():
                    out["elapsed"] = elapsed.strip()
                return out
            a = self.run(
                f"sacct -j {shlex.quote(job_id)} -n -X -o State,ExitCode 2>/dev/null | head -1",
                effect=False,
            )
            if a.ok and a.stdout:
                parts = a.stdout.split()
                detail = parts[1] if len(parts) > 1 else ""
                observed = {"job_id": job_id, "state": parts[0] if parts else "UNKNOWN",
                            "detail": detail, "source": "sacct"}
                head = detail.split(":", 1)[0].strip() if detail else ""
                if head.lstrip("-").isdigit():
                    observed["exit_code"] = head
                return observed
            return {"job_id": job_id, "state": "UNKNOWN", "detail": "not in squeue/sacct",
                    "source": "none"}
        # local PID. Prefer the exit code the wrapper leaves behind: it is the
        # only thing that distinguishes success from failure once the process is
        # gone. Fall back to ps only while the job is still running, or when the
        # file is absent (job killed outright, or started before this change).
        rc = self.run(
            f"cat {shlex.quote(run_dir)}/job.exitcode 2>/dev/null", effect=False,
        ) if run_dir else None
        code = (rc.stdout.strip() if rc and rc.ok else "")
        if code.isdigit():
            ok = code == "0"
            return {"job_id": job_id, "state": "COMPLETED" if ok else "FAILED",
                    "detail": f"exit code {code}", "exit_code": code, "source": "exitcode"}
        p = self.run(f"ps -p {shlex.quote(job_id)} -o etime= 2>/dev/null", effect=False)
        if p.ok and p.stdout.strip():
            out = {"job_id": job_id, "state": "RUNNING", "detail": p.stdout.strip(), "source": "ps"}
            out["elapsed"] = p.stdout.strip()
            return out
        return {"job_id": job_id, "state": "DONE_OR_GONE",
                "detail": "process gone and no job.exitcode — killed, or started "
                          "before exit-code capture existed",
                "source": "ps"}


def _last_hex_digest(text: str, size: int) -> str | None:
    """Return the last hex digest in ``text``.

    A login shell can print a banner before ``sha256sum``. The digest is still
    the checksum of the remote file. Extra words are not part of it.
    """
    found = re.findall(rf"(?i)\b([0-9a-f]{{{size}}})\b", text or "")
    if not found:
        return None
    return found[-1].lower()


def _prep_driver_command(inner_cmd: str) -> bool:
    """True when the command is an existing prep driver inside a container.

    Those scripts are selected by the prep tools. They do not need a caller
    code snapshot before the container starts.
    """
    text = inner_cmd or ""
    if "apptainer exec" not in text and "docker run" not in text:
        return False
    markers = (
        "run_peak_calling.sh",
        "run_scatac_pseudobulk.sh",
        "run_bedpe_pseudobulk.sh",
        "run_deaminase_prep.sh",
        "run_pseudocutsite.sh",
        "run_downsample.sh",
        "run_prepare_inputs.sh",
    )
    return any(marker in text for marker in markers)


def is_safe_path(path: str) -> bool:
    """Reject shell metacharacters before building a command.

    This is not a directory jail. ``.`` is a legal character, so ``..`` passes.
    Braces are allowed so per-chromosome reference templates
    ("…/1000G.EUR.hg38.{chr}") validate; they carry no shell meaning and the
    assembled command is shlex-quoted.
    """
    if not path or "\x00" in path:
        return False
    return re.fullmatch(r"[A-Za-z0-9_@%+=:,./{}\-]+", path) is not None


def path_within(root: str | Path, candidate: str | Path) -> bool:
    """True when the resolved candidate stays inside the resolved root."""
    try:
        root_path = Path(root).expanduser().resolve()
        candidate_path = Path(candidate).expanduser().resolve()
        candidate_path.relative_to(root_path)
    except (OSError, ValueError):
        return False
    return True
