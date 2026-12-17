"""Multi-host execution MCP. Run: python3 server.py.

Transport (local or ssh) chooses where a command runs. Scheduler (none or
slurm) chooses how a job is launched. Each executor supplies both. A tool
call names one executor_id and never retries that call on a different host.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))
_FOOTPRINT = _DIR.parent / "mcp-footprinting-agent"
if str(_FOOTPRINT) not in sys.path:
    sys.path.append(str(_FOOTPRINT))

from mcp.server.mcpserver import MCPServer
from mcp_footprint.client_instructions import HPC_INSTRUCTIONS
from mcp_footprint.operation_auth import effect_refused as _effect_refused
from mcp_footprint.protocol_host import attach, serve

from registry import (
    ExecutorRegistry,
    ExecutorSpec,
    _ID_RE,
    bootstrap_executors_file,
    resolve_executors_path,
    load_executors_file,
    upsert_executor_file,
)

# Unset means this process, no queue, and no SSH target. A registry file
# replaces this single executor entirely.
TRANSPORT = (os.environ.get("HPC_TRANSPORT") or "local").strip().lower() or "local"
SCHEDULER = (os.environ.get("HPC_SCHEDULER") or "none").strip().lower() or "none"
SSH_HOST = "" if TRANSPORT != "ssh" else (os.environ.get("HPC_SSH_HOST") or "").strip()
SLURM_PARTITION = (os.environ.get("HPC_SLURM_PARTITION") or "").strip()
EXECUTOR_ID = (os.environ.get("HPC_EXECUTOR_ID") or "default").strip() or "default"
DEFAULT_EXECUTOR = (os.environ.get("HPC_DEFAULT_EXECUTOR") or "").strip()
EXECUTORS_FILE = (os.environ.get("HPC_EXECUTORS_FILE") or "").strip()


def executors_file_path() -> str:
    """Host registry. A path inside the checkout is not used."""
    return str(resolve_executors_path(EXECUTORS_FILE))


def _load_registry(path: str) -> tuple[ExecutorRegistry | None, str]:
    if Path(path).is_file():
        return load_executors_file(path)
    return bootstrap_executors_file(path)
mcp = MCPServer("hpc-slurm", instructions=HPC_INSTRUCTIONS)
attach(mcp)
PID_PREFIX = "pid:"
_JOBS: dict[tuple[str, str], dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_JOBS_RECOVERED = False
_HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*")
_LOCAL_TARGETS = frozenset({"local", "localhost", "this", "local-machine"})


@dataclass
class Result:
    ok: bool
    stdout: str
    stderr: str
    returncode: int = 0


def resolve_scheduler(override: str | None = None) -> str:
    raw = SCHEDULER if override is None else override
    value = str(raw if raw is not None and str(raw).strip() else "none").strip().lower()
    if value == "local":
        value = "none"
    if value not in {"slurm", "none"}:
        raise ValueError("scheduler must be slurm or none (alias: local)")
    return value


def resolve_env_executor(executor_id: str | None = None) -> tuple[ExecutorSpec | None, str]:
    """The process environment is one executor, not a hidden second registry."""
    transport = (TRANSPORT or "local").strip().lower() or "local"
    if transport not in {"local", "ssh"}:
        return None, "HPC_TRANSPORT must be ssh or local"
    if transport == "ssh" and not SSH_HOST:
        return None, "HPC_SSH_HOST is required when HPC_TRANSPORT is ssh"
    if transport == "ssh" and not _HOST_RE.fullmatch(SSH_HOST):
        return None, "Invalid HPC_SSH_HOST"
    try:
        scheduler = resolve_scheduler()
    except ValueError as exc:
        return None, str(exc)
    executor = (EXECUTOR_ID or "default").strip() or "default"
    requested = str(executor_id or "").strip()
    if requested and requested != executor:
        return None, (
            f"Unknown executor_id {requested!r}. Configured: {executor}. "
            "No other host was contacted."
        )
    if DEFAULT_EXECUTOR and DEFAULT_EXECUTOR != executor:
        return None, (
            f"HPC_DEFAULT_EXECUTOR {DEFAULT_EXECUTOR!r} does not match "
            f"the env executor {executor!r}. No host was selected."
        )
    spec = ExecutorSpec(
        executor_id=executor,
        transport=transport,
        ssh_host=SSH_HOST if transport == "ssh" else "",
        scheduler=scheduler,
        partition=SLURM_PARTITION,
        connect_timeout=10,
    )
    return spec, ""


def resolve_executor(executor_id: str | None = None) -> tuple[ExecutorSpec | None, str]:
    if _registry_preferred():
        registry, error = _load_registry(executors_file_path())
        if error or registry is None:
            return None, error or "executor registry could not be loaded. No host was selected."
        return registry.resolve(executor_id)
    return resolve_env_executor(executor_id)


def _registry_preferred() -> bool:
    path = executors_file_path()
    if str(EXECUTORS_FILE or "").strip() or Path(path).is_file():
        return True
    return not any(
        os.environ.get(key, "").strip()
        for key in (
            "HPC_TRANSPORT",
            "HPC_SSH_HOST",
            "HPC_SCHEDULER",
            "HPC_SLURM_PARTITION",
            "HPC_EXECUTOR_ID",
            "HPC_DEFAULT_EXECUTOR",
        )
    )


def active_registry() -> tuple[ExecutorRegistry | None, str]:
    if _registry_preferred():
        return _load_registry(executors_file_path())
    spec, error = resolve_env_executor(None)
    if error or spec is None:
        return None, error
    return ExecutorRegistry({spec.executor_id: spec}, spec.executor_id, "environment"), ""


def _prepared_command(spec: ExecutorSpec, command: str) -> str:
    if not spec.remote_env:
        return command
    exports = " ".join(
        f"export {key}={shlex.quote(value)};" for key, value in spec.remote_env
    )
    return f"{exports} {command}"


def ssh_options(spec: ExecutorSpec) -> list[str]:
    argv = [
        "ssh", "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={spec.connect_timeout}",
    ]
    if spec.ssh_port:
        argv.extend(["-p", str(spec.ssh_port)])
    if spec.identity_file:
        argv.extend(["-i", spec.identity_file, "-o", "IdentitiesOnly=yes"])
    return argv


def ssh_destination(spec: ExecutorSpec) -> str:
    if spec.ssh_user:
        return f"{spec.ssh_user}@{spec.ssh_host}"
    return spec.ssh_host


def ssh_argv(spec: ExecutorSpec, remote_command: str) -> list[str]:
    return [*ssh_options(spec), ssh_destination(spec), f"bash -lc {shlex.quote(remote_command)}"]


def run_on(spec: ExecutorSpec, command: str, timeout: int = 30,
           input_text: str | None = None) -> Result:
    """Run on this executor once. A failure does not select another executor."""
    command = _prepared_command(spec, command)
    if spec.transport == "local":
        argv = ["bash", "-lc", command]
    elif spec.transport == "ssh":
        if not spec.ssh_host:
            return Result(False, "", "ssh executor is missing ssh_host. No other host was contacted.", 2)
        argv = ssh_argv(spec, command)
    else:
        return Result(
            False, "",
            f"Unsupported transport {spec.transport!r}. No fallback was attempted.",
            2,
        )
    try:
        result = subprocess.run(
            argv, input=input_text, capture_output=True, text=True,
            errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return Result(
            False, "",
            "Command timed out; submission may have succeeded. "
            "Check the queue before retrying.",
            124,
        )
    except OSError as exc:
        return Result(False, "", str(exc), 255)
    return Result(result.returncode == 0, result.stdout.strip(), result.stderr.strip(), result.returncode)


def run_remote(command: str, timeout: int = 30, input_text: str | None = None,
               *, executor_id: str | None = None) -> Result:
    """Execute on one resolved executor. Workloads use SLURM or nohup there."""
    spec, error = resolve_executor(executor_id)
    if error or spec is None:
        return Result(False, "", error or "No executor was selected", 2)
    return run_on(spec, command, timeout, input_text)


def run_user_command(command: str, timeout: int = 30, input_text: str | None = None,
                     *, executor_id: str | None = None) -> Result:
    """Arbitrary remote command.

    Probe helpers keep using ``run_remote``. This entry is the one
    ``execute_command`` uses after ``dry_run`` is false.
    """
    blocked = _effect_refused("execute_command")
    if blocked:
        return Result(False, "", str(blocked["error"]), 1)
    return run_remote(command, timeout=timeout, input_text=input_text, executor_id=executor_id)


def slurm_job_id(stdout: str) -> str | None:
    lines = stdout.strip().splitlines()
    match = re.fullmatch(r"(\d+)(?:;[A-Za-z0-9_.-]+)?", lines[-1].strip()) if lines else None
    return match.group(1) if match else None


def resolve_partition(options: dict[str, str] | None, spec: ExecutorSpec) -> str:
    """Partition from the call, otherwise this executor. Never another executor."""
    chosen = ""
    if options and options.get("partition") is not None:
        chosen = str(options.get("partition") or "").strip()
    return chosen or spec.partition


def job_is_detached(job_id: str, scheduler: str) -> bool:
    if not job_id:
        return False
    if job_id.startswith(PID_PREFIX):
        return True
    return scheduler == "none" and bool(re.fullmatch(r"\d+", job_id))


def local_pid(job_id: str) -> str | None:
    raw = job_id[len(PID_PREFIX):] if job_id.startswith(PID_PREFIX) else job_id
    return raw if re.fullmatch(r"\d+", raw or "") else None


def jobs_directory() -> Path | None:
    """Durable HPC job files. Tests stay off the home directory unless they opt in."""
    override = os.environ.get("HPC_JOBS_DIR", "").strip()
    if override:
        return Path(override)
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("HPC_JOBS_DISABLE"):
        return None
    if any("unittest" in arg or arg.endswith("test_server.py") or arg.endswith("test_executors.py") for arg in sys.argv):
        return None
    return Path.home() / ".cache" / "yeti-mcp" / "hpc-jobs"


def _job_file(record: dict[str, Any]) -> Path | None:
    directory = jobs_directory()
    if directory is None:
        return None
    def safe(value: Any, fallback: str) -> str:
        text = str(value or "").strip() or fallback
        return re.sub(r"[^A-Za-z0-9._-]", "-", text)
    name = f"{safe(record.get('task_id'), 'legacy')}__{safe(record.get('executor_id'), 'none')}__{safe(record.get('job_id'), 'job')}.json"
    return directory / name


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def provenance_fields(provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    """Copy caller-supplied identity. Missing values stay null."""
    source = provenance if isinstance(provenance, dict) else {}

    def text(key: str) -> str | None:
        value = source.get(key)
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    runtime = source.get("runtime_identity")
    remote = source.get("remote_execution")
    status = text("status") or "submitted"
    return {
        "task_id": text("task_id"),
        "run_id": text("run_id"),
        "execution_id": text("execution_id"),
        "runtime_identity": dict(runtime) if isinstance(runtime, dict) else None,
        "remote_execution": dict(remote) if isinstance(remote, dict) else None,
        "submitted_at": text("submitted_at") or _utc_stamp(),
        "status": status,
        "last_known_status": status,
        "scheduler_status": None,
        "status_source": "persisted",
    }


def record_job(record: dict[str, Any]) -> None:
    key = (str(record["executor_id"]), str(record["job_id"]))
    with _JOBS_LOCK:
        current = _JOBS.get(key)
        if current is not None:
            current_task = str(current.get("task_id") or "")
            incoming_task = str(record.get("task_id") or "")
            if current_task and incoming_task and current_task != incoming_task:
                return
            if str(current.get("submitted_at") or "") > str(record.get("submitted_at") or ""):
                return
        stored = dict(record)
        _JOBS[key] = stored
    _write_job_file(stored)


def _write_job_file(record: dict[str, Any]) -> None:
    path = _job_file(record)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and str(existing.get("submitted_at") or "") >= str(record.get("submitted_at") or ""):
                return
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except (OSError, json.JSONDecodeError, TypeError):
        return


def recover_job_registry() -> dict[str, Any]:
    """Load persisted job files. Does not query the scheduler or submit."""
    global _JOBS_RECOVERED
    directory = jobs_directory()
    loaded = 0
    skipped = 0
    if directory is not None and directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                skipped += 1
                continue
            if not isinstance(body, dict) or not str(body.get("job_id") or "").strip() or not str(body.get("executor_id") or "").strip():
                skipped += 1
                continue
            body["scheduler_status"] = None
            body["last_known_status"] = body.get("last_known_status") or body.get("status")
            body["status_source"] = "persisted"
            key = (str(body["executor_id"]), str(body["job_id"]))
            with _JOBS_LOCK:
                current = _JOBS.get(key)
                if current is not None and str(current.get("submitted_at") or "") >= str(body.get("submitted_at") or ""):
                    continue
                _JOBS[key] = body
            loaded += 1
    _JOBS_RECOVERED = True
    with _JOBS_LOCK:
        count = len(_JOBS)
    return {"ok": True, "loaded": loaded, "skipped": skipped, "jobs": count, "resubmitted": False}


def jobs_for(job_id: str) -> list[dict[str, Any]]:
    if not _JOBS_RECOVERED:
        recover_job_registry()
    with _JOBS_LOCK:
        return [dict(item) for (executor, stored), item in _JOBS.items() if stored == job_id]


def clear_jobs() -> None:
    global _JOBS_RECOVERED
    with _JOBS_LOCK:
        _JOBS.clear()
    _JOBS_RECOVERED = False


def executor_for_job(job_id: str, executor_id: str | None) -> tuple[ExecutorSpec | None, str]:
    """Route a known job to the executor that submitted it."""
    matches = jobs_for(job_id)
    requested = str(executor_id or "").strip()
    if requested:
        spec, error = resolve_executor(requested)
        if error or spec is None:
            return None, error or "No executor was selected"
        foreign = [item for item in matches if item.get("executor_id") != spec.executor_id]
        bound = [item for item in matches if item.get("executor_id") == spec.executor_id]
        if foreign and not bound:
            owner = foreign[0].get("executor_id")
            return None, (
                f"job {job_id} is bound to executor {owner}, not {spec.executor_id}. "
                "Refusing to query a different host."
            )
        return spec, ""
    owners = sorted({str(item.get("executor_id")) for item in matches})
    if len(owners) > 1:
        return None, (
            f"job id {job_id} is not unique across executors ({', '.join(owners)}). "
            "Pass executor_id. No host was contacted."
        )
    if len(owners) == 1:
        return resolve_executor(owners[0])
    return resolve_executor(None)


def _job_view(spec: ExecutorSpec, job_id: str, scheduler: str, work_dir: str,
              stdout_path: str, stderr_path: str, **extra: Any) -> dict[str, Any]:
    record = {
        "executor_id": spec.executor_id,
        "job_id": job_id,
        "remote_job_id": job_id,
        "scheduler": scheduler,
        "work_dir": work_dir,
        "stdout": stdout_path,
        "stderr": stderr_path,
        "stdout_pattern": stdout_path,
        "stderr_pattern": stderr_path,
        "transport": spec.transport,
        "host": spec.ssh_host,
    }
    record.update(extra)
    return record


def _detached_command(work_dir: str, wrapper_path: str, script_args: list[str] | None,
                      run_dir: str) -> str:
    log_file = f"{run_dir}/job.log"
    rc_file = f"{run_dir}/job.exitcode"
    pid_file = f"{run_dir}/job.pid"
    args = " ".join(shlex.quote(a) for a in (script_args or []))
    inner = (
        f"bash {shlex.quote(wrapper_path)} {args} > {shlex.quote(log_file)} 2>&1; "
        f"echo $? > {shlex.quote(rc_file)}"
    )
    return (
        f"cd {shlex.quote(work_dir)} && "
        f"rm -f {shlex.quote(rc_file)}; "
        f"nohup bash -c {shlex.quote(inner)} >/dev/null 2>&1 & "
        f"echo $! | tee {shlex.quote(pid_file)}"
    )


def _submit_detached(spec: ExecutorSpec, work_dir: str, wrapper_path: str,
                     script_args: list[str] | None, run_dir: str,
                     provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    command = _detached_command(work_dir, wrapper_path, script_args, run_dir)
    log_file = f"{run_dir}/job.log"
    context = _job_view(spec, "", "none", work_dir, log_file, log_file,
                        script_path=wrapper_path, command=command)
    context.pop("job_id", None)
    context.pop("remote_job_id", None)
    result = run_remote(command, timeout=30, executor_id=spec.executor_id)
    pid = result.stdout.strip().splitlines()[-1].strip() if result.ok and result.stdout.strip() else ""
    if not result.ok or not re.fullmatch(r"\d+", pid):
        return {"ok": False, **context, "stdout": result.stdout,
                "error": result.stderr or "No PID returned from detached launch"}
    job_id = f"{PID_PREFIX}{pid}"
    saved = _job_view(spec, job_id, "none", work_dir, log_file, log_file, run_dir=run_dir)
    saved.update(provenance_fields(provenance))
    record_job(saved)
    return {"ok": True, **context, **saved,
            "next": (
                f"monitor_remote_slurm_job(job_id='{job_id}', run_dir='{run_dir}', "
                f"executor_id='{spec.executor_id}')"
            )}


def _require(spec_error: tuple[ExecutorSpec | None, str]) -> tuple[ExecutorSpec | None, dict[str, Any] | None]:
    spec, error = spec_error
    if error or spec is None:
        return None, {"ok": False, "error": error or "No executor was selected"}
    return spec, None


def _default_executor_id(target: str) -> str:
    raw = target.strip()
    if raw.lower() in _LOCAL_TARGETS:
        return "local"
    candidate = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip("-") or "ssh"
    if _ID_RE.fullmatch(candidate):
        return candidate
    return f"host-{candidate}"


def _executor_body_from_target(
    target: str,
    *,
    scheduler: str | None = None,
    partition: str = "",
    work_dir: str = "",
    label: str = "",
    ssh_user: str = "",
    ssh_port: int | None = None,
    capabilities: list[str] | None = None,
    connect_timeout: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    raw = target.strip()
    if not raw:
        return None, (
            "target must be non-empty. Examples: local, an SSH config Host alias, "
            "or a hostname/IP OpenSSH can reach."
        )
    caps = [item.strip() for item in (capabilities or []) if str(item).strip()]
    if raw.lower() in _LOCAL_TARGETS:
        try:
            sched = resolve_scheduler(scheduler) if scheduler is not None else "none"
        except ValueError as exc:
            return None, str(exc)
        body: dict[str, Any] = {
            "label": label.strip() or "This machine",
            "transport": "local",
            "scheduler": sched,
            "capabilities": caps or ["bash"],
        }
        if work_dir.strip():
            body["work_dir"] = work_dir.strip()
        if connect_timeout is not None:
            body["connect_timeout"] = int(connect_timeout)
        return body, ""
    try:
        sched = (
            resolve_scheduler(scheduler)
            if scheduler is not None
            else ("slurm" if partition.strip() else "none")
        )
    except ValueError as exc:
        return None, str(exc)
    body = {
        "label": label.strip() or f"SSH {raw}",
        "transport": "ssh",
        "ssh_host": raw,
        "scheduler": sched,
        "capabilities": caps or (["bash", "slurm", "apptainer"] if sched == "slurm" else ["bash"]),
    }
    if partition.strip():
        body["partition"] = partition.strip()
    if work_dir.strip():
        body["work_dir"] = work_dir.strip()
    if ssh_user.strip():
        body["ssh_user"] = ssh_user.strip()
    if ssh_port is not None:
        body["ssh_port"] = int(ssh_port)
    if connect_timeout is not None:
        body["connect_timeout"] = int(connect_timeout)
    return body, ""


@mcp.tool()
def register_executor(
    target: str,
    executor_id: str | None = None,
    scheduler: str | None = None,
    partition: str = "",
    work_dir: str = "",
    label: str = "",
    ssh_user: str = "",
    ssh_port: int | None = None,
    capabilities: list[str] | None = None,
    make_default: bool = False,
    probe: bool = False,
) -> dict[str, Any]:
    """Register or update one executor in HPC_EXECUTORS_FILE.

    Declare where work runs: ``local`` for this machine, or an SSH
  config ``Host`` alias / hostname / IP (for example a jump host already in
  ``~/.ssh/config``). Keys stay in SSH config, not in the registry file.
    Set ``make_default=True`` so later tools may omit ``executor_id``. Pass
    ``partition`` when the host uses Slurm. ``probe=True`` runs ``test_executor``
    after a successful write.
    """
    path = executors_file_path()
    eid = str(executor_id or "").strip() or _default_executor_id(target)
    body, build_error = _executor_body_from_target(
        target,
        scheduler=scheduler,
        partition=partition,
        work_dir=work_dir,
        label=label,
        ssh_user=ssh_user,
        ssh_port=ssh_port,
        capabilities=capabilities,
    )
    if build_error or body is None:
        return {"ok": False, "executor_id": eid, "error": build_error or "invalid target"}
    registry, write_error = upsert_executor_file(
        path, eid, body, make_default=make_default,
    )
    if write_error or registry is None:
        return {
            "ok": False,
            "executor_id": eid,
            "target": target.strip(),
            "error": write_error or "registry was not updated",
        }
    spec = registry.executors[eid]
    payload: dict[str, Any] = {
        "ok": True,
        "written": True,
        "registry_path": path,
        "executor_id": eid,
        "target": target.strip(),
        "default_executor": registry.default_executor,
        "executor": spec.public(),
        "next": (
            "connect_hpc()"
            if registry.default_executor == eid
            else f"connect_hpc(executor_id={eid!r})"
        ),
    }
    if probe:
        probed = test_executor(eid)
        payload["probe"] = probed
        payload["ok"] = bool(probed.get("ok"))
        if not probed.get("ok"):
            payload["error"] = probed.get("error") or "probe failed after registration"
    return payload


@mcp.tool()
def list_executors() -> dict[str, Any]:
    """List configured executors. This does not open a connection."""
    registry, error = active_registry()
    if error or registry is None:
        return {"ok": False, "error": error, "executors": [], "default_executor": None}
    return {
        "ok": True,
        "source": registry.source,
        "default_executor": registry.default_executor,
        "executors": [spec.public() for spec in registry.executors.values()],
    }


@mcp.tool()
def inspect_executor(executor_id: str) -> dict[str, Any]:
    """Show one executor's transport, scheduler, and configuration gaps."""
    spec, error = resolve_executor(executor_id)
    if error or spec is None:
        return {"ok": False, "error": error, "executor_id": executor_id}
    body = spec.public()
    # Values stay out of list_executors. The supervisor command needs them.
    body["remote_env"] = {key: value for key, value in spec.remote_env}
    return {"ok": True, "executor": body}


@mcp.tool()
def test_executor(executor_id: str) -> dict[str, Any]:
    """Run a harmless identity probe on one executor."""
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    result = run_remote(
        "printf 'ok\\n'; hostname; pwd", timeout=max(spec.connect_timeout, 15),
        executor_id=spec.executor_id,
    )
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "host": spec.ssh_host,
        "returncode": result.returncode,
        "details": result.stdout,
        "error": result.stderr if not result.ok else "",
    }


@mcp.tool()
def discover_executor(executor_id: str) -> dict[str, Any]:
    """Probe one executor and report commands it does not have.

    Discovery does not change the executor's scheduler or select another host.
    """
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    script = (
        "printf 'hostname:%s\\n' \"$(hostname)\"; "
        "printf 'user:%s\\n' \"$(id -un)\"; "
        "printf 'pwd:%s\\n' \"$(pwd)\"; "
        "for c in bash python3 sbatch squeue sacct scancel apptainer; do "
        "if command -v \"$c\" >/dev/null 2>&1; then printf 'present:%s\\n' \"$c\"; "
        "else printf 'absent:%s\\n' \"$c\"; fi; done"
    )
    result = run_remote(script, timeout=max(spec.connect_timeout, 20), executor_id=spec.executor_id)
    if not result.ok and not result.stdout:
        return {
            "ok": False,
            "executor_id": spec.executor_id,
            "transport": spec.transport,
            "scheduler": spec.scheduler,
            "host": spec.ssh_host,
            "returncode": result.returncode,
            "present": [],
            "absent": [],
            "missing": [],
            "declared_capabilities": list(spec.capabilities),
            "error": result.stderr or "capability probe failed. No other host was contacted.",
        }
    present: set[str] = set()
    absent: set[str] = set()
    identity: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key == "present":
            present.add(value.strip())
        elif key == "absent":
            absent.add(value.strip())
        else:
            identity[key] = value.strip()
    required = {"bash"}
    if spec.scheduler == "slurm":
        required.update({"sbatch", "squeue", "sacct", "scancel"})
    capability_commands = {
        "bash": "bash",
        "python": "python3",
        "python3": "python3",
        "slurm": "sbatch",
        "apptainer": "apptainer",
    }
    for name in spec.capabilities:
        command = capability_commands.get(name.strip().lower())
        if command:
            required.add(command)
    missing = sorted(command for command in required if command in absent or command not in present)
    return {
        "ok": result.ok and not missing,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "host": spec.ssh_host,
        "returncode": result.returncode,
        "identity": identity,
        "present": sorted(present),
        "absent": sorted(absent),
        "missing": missing,
        "declared_capabilities": list(spec.capabilities),
        "issues": spec.issues(),
        "error": "" if not missing else "missing capabilities: " + ", ".join(missing),
    }


@mcp.tool()
def execute_command(command: str, executor_id: str | None = None, timeout: int = 30,
                    input_text: str | None = None, dry_run: bool = True) -> dict[str, Any]:
    """Run one shell command on the selected executor.

    This can run any remote command, including one that changes the host.
    ``dry_run`` true (the default) returns the command and does not run it.
    A real run needs ``dry_run`` false. The exit code, stdout, and
    stderr come from that host. A failure is returned as-is and is not retried
    locally or on another executor. ``input_text`` is stdin of that command.
    """
    if not str(command or "").strip() or "\x00" in command:
        return {"ok": False, "error": "command must be nonempty text without NUL bytes"}
    if not 1 <= int(timeout) <= 7200:
        return {"ok": False, "error": "timeout must be from 1 to 7200 seconds"}
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    if dry_run:
        return {
            "ok": True,
            "preview": True,
            "executes": False,
            "dry_run": True,
            "executor_id": spec.executor_id,
            "host": spec.ssh_host,
            "command": command,
            "timeout": int(timeout),
        }
    blocked = _effect_refused("execute_command")
    if blocked:
        return blocked
    result = run_user_command(
        command, timeout=int(timeout), input_text=input_text, executor_id=spec.executor_id,
    )
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "host": spec.ssh_host,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": "" if result.ok else (result.stderr or f"command exited {result.returncode}"),
    }


@mcp.tool()
def connect_hpc(executor_id: str | None = None) -> dict[str, Any]:
    """Check one executor. SLURM commands are required only when its scheduler is slurm."""
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return {**failure, "executor_id": executor_id or "", "transport": TRANSPORT} if failure else {
            "ok": False, "error": "No executor was selected",
        }
    probe = "hostname && command -v bash"
    if spec.scheduler == "slurm":
        probe = "hostname && command -v sbatch && command -v squeue && command -v sacct"
    result = run_remote(probe, timeout=max(spec.connect_timeout, 30), executor_id=spec.executor_id)
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "host": spec.ssh_host,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "returncode": result.returncode,
        "details": result.stdout,
        "error": result.stderr if not result.ok else "",
    }


@mcp.tool()
def submit_code(code: str, work_dir: str, interpreter: str = "python3",
                script_args: list[str] | None = None,
                options: dict[str, str] | None = None,
                environment_setup: str = "", dry_run: bool = False,
                scheduler: str | None = None,
                executor_id: str | None = None,
                provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    """Upload code and run it on one executor under SLURM or detached nohup.

    The executor's scheduler is used unless ``scheduler`` is passed for this
    call. ``slurm`` requires ``options['partition']`` or that executor's
    partition. Dry runs preview the launch command without connecting.
    """
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    if not code.strip() or "\x00" in code:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "code must be nonempty text without NUL bytes"}
    if not (re.fullmatch(r"[A-Za-z0-9_.+-]+", interpreter) or
            (interpreter.startswith("/") and not any(c in interpreter for c in "\x00\n\r"))):
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "interpreter must be a single executable name or path"}
    if "\x00" in environment_setup:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "environment_setup contains a NUL byte"}
    if not work_dir.startswith("/") or "\x00" in work_dir or "\n" in work_dir:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "work_dir must be an absolute path"}
    try:
        sched = resolve_scheduler(scheduler) if scheduler is not None and str(scheduler).strip() else spec.scheduler
    except ValueError as exc:
        return {"ok": False, "executor_id": spec.executor_id, "error": str(exc)}
    run_dir = f"{work_dir.rstrip('/')}/.hpc-slurm/{uuid.uuid4().hex}"
    source = f"{run_dir}/source"
    batch_path = f"{run_dir}/job.sh" if sched == "none" else f"{run_dir}/job.sbatch"
    log_file = f"{run_dir}/job.log"
    selected = {"output": f"{run_dir}/slurm-%j.out",
                "error": f"{run_dir}/slurm-%j.err", **(options or {})}
    if sched == "slurm":
        preview = submit_remote_slurm_job(
            batch_path, work_dir, script_args, selected, dry_run=True,
            executor_id=spec.executor_id,
        )
        if not preview["ok"]:
            return preview
    else:
        preview = {"ok": True, "preview": True, "host": spec.ssh_host,
                   "executor_id": spec.executor_id, "transport": spec.transport,
                   "scheduler": "none", "work_dir": work_dir}
        if options:
            preview["warning"] = "SLURM options are ignored when scheduler=none"
    batch = ("#!/bin/bash\nset -euo pipefail\n" + environment_setup + "\n" +
             f"export PYTHONPATH={shlex.quote(work_dir)}${{PYTHONPATH:+:$PYTHONPATH}}\n" +
             f"exec {shlex.quote(interpreter)} {shlex.quote(source)} \"$@\"\n")
    details = {
        "run_dir": run_dir, "source_path": source, "batch_script": batch,
        "executor_id": spec.executor_id, "transport": spec.transport,
        "scheduler": sched, "work_dir": work_dir, "host": spec.ssh_host,
        "stdout_pattern": log_file if sched == "none" else selected["output"],
        "stderr_pattern": log_file if sched == "none" else selected["error"],
    }
    if dry_run:
        if sched == "none":
            preview["command"] = _detached_command(work_dir, batch_path, script_args, run_dir)
        return {**preview, **details, "code": code, "executes": False, "submitted": False}
    blocked = _effect_refused("submit_code")
    if blocked:
        return {**blocked, **details}
    stage = run_remote(
        f"test -d {shlex.quote(work_dir)} && "
        f"mkdir -p {shlex.quote(str(Path(run_dir).parent))} && "
        f"mkdir {shlex.quote(run_dir)} && cat > {shlex.quote(source)}",
        input_text=code,
        executor_id=spec.executor_id,
    )
    if not stage.ok:
        return {"ok": False, **details, "error": stage.stderr, "returncode": stage.returncode,
                "stage": "upload_source"}
    stage = run_remote(
        f"cat > {shlex.quote(batch_path)}", input_text=batch, executor_id=spec.executor_id,
    )
    if not stage.ok:
        return {"ok": False, **details, "error": stage.stderr, "returncode": stage.returncode,
                "stage": "upload_batch"}
    if sched == "slurm":
        result = submit_remote_slurm_job(
            batch_path, work_dir, script_args, selected, executor_id=spec.executor_id,
            provenance=provenance,
        )
        return {**result, **details}
    result = _submit_detached(spec, work_dir, batch_path, script_args, run_dir, provenance)
    return {**result, **details}


@mcp.tool()
def submit_local_script(local_script_path: str, work_dir: str,
                        interpreter: str = "python3",
                        script_args: list[str] | None = None,
                        options: dict[str, str] | None = None,
                        environment_setup: str = "", dry_run: bool = False,
                        scheduler: str | None = None,
                        executor_id: str | None = None,
                        provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read a UTF-8 script on this machine and submit it to one executor."""
    try:
        code = Path(local_script_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return {"ok": False, "error": str(exc)}
    return submit_code(
        code, work_dir, interpreter, script_args, options,
        environment_setup, dry_run, scheduler, executor_id, provenance,
    )


@mcp.tool()
def sync_directory(
    executor_id: str,
    local_dir: str,
    remote_dir: str,
    excludes: list[str] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Copy a local directory to one executor. SSH uses that executor's alias only.

    ``dry_run`` true (the default) does not copy. A real copy needs ``dry_run``
    false.
    """
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    if dry_run:
        return {
            "ok": True, "preview": True, "executes": False,
            "executor_id": spec.executor_id, "local_dir": local_dir, "remote_dir": remote_dir,
        }
    blocked = _effect_refused("sync_directory")
    if blocked:
        return blocked
    if not local_dir or not remote_dir.startswith("/") or "\n" in remote_dir or "\x00" in remote_dir:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "remote_dir must be an absolute path"}
    if spec.transport == "local":
        result = run_remote(
            f"mkdir -p {shlex.quote(remote_dir)} && "
            f"cp -a {shlex.quote(local_dir.rstrip('/'))}/. {shlex.quote(remote_dir)}/",
            timeout=300,
            executor_id=spec.executor_id,
        )
        return _transfer_result(spec, result, local_dir, remote_dir)
    if spec.transport != "ssh":
        return {"ok": False, "executor_id": spec.executor_id,
                "error": f"Unsupported transport {spec.transport!r}"}
    made = run_remote(
        f"mkdir -p {shlex.quote(remote_dir)}", timeout=60, executor_id=spec.executor_id,
    )
    if not made.ok:
        return _transfer_result(spec, made, local_dir, remote_dir)
    argv = ["rsync", "-az", "--delete"]
    for pattern in excludes or []:
        argv.extend(["--exclude", pattern])
    argv.extend([
        "-e", shlex.join(ssh_options(spec)),
        f"{local_dir.rstrip('/')}/",
        f"{ssh_destination(spec)}:{remote_dir.rstrip('/')}/",
    ])
    result = _run_argv(argv, timeout=300)
    return _transfer_result(spec, result, local_dir, remote_dir)


@mcp.tool()
def fetch_remote_file(
    executor_id: str, remote_path: str, local_dir: str, dry_run: bool = True,
) -> dict[str, Any]:
    """Copy one file from one executor onto this machine.

    ``dry_run`` true (the default) does not copy. A real copy needs ``dry_run``
    false.
    """
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    if dry_run:
        return {
            "ok": True, "preview": True, "executes": False,
            "executor_id": spec.executor_id, "remote_path": remote_path, "local_dir": local_dir,
        }
    blocked = _effect_refused("fetch_remote_file")
    if blocked:
        return blocked
    name = Path(remote_path).name
    if not name or not remote_path.startswith("/") or "\n" in remote_path:
        return {"ok": False, "executor_id": spec.executor_id, "error": "remote_path must be an absolute file"}
    try:
        Path(local_dir).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "executor_id": spec.executor_id, "error": str(exc)}
    dest = str(Path(local_dir) / name)
    if spec.transport == "local":
        result = run_remote(
            f"cp -f {shlex.quote(remote_path)} {shlex.quote(dest)}",
            timeout=300,
            executor_id=spec.executor_id,
        )
        body = _transfer_result(spec, result, remote_path, dest)
        body["local_path"] = dest if result.ok else ""
        return body
    argv = [
        "scp", "-q", "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={spec.connect_timeout}",
    ]
    if spec.ssh_port:
        argv.extend(["-P", str(spec.ssh_port)])
    if spec.identity_file:
        argv.extend(["-i", spec.identity_file, "-o", "IdentitiesOnly=yes"])
    argv.extend([f"{ssh_destination(spec)}:{remote_path}", dest])
    result = _run_argv(argv, timeout=300)
    body = _transfer_result(spec, result, remote_path, dest)
    body["local_path"] = dest if result.ok else ""
    return body


def _run_argv(argv: list[str], timeout: int) -> Result:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return Result(False, "", "transfer timed out. No other host was contacted.", 124)
    except OSError as exc:
        return Result(False, "", str(exc), 255)
    return Result(result.returncode == 0, result.stdout.strip(), result.stderr.strip(), result.returncode)


def _transfer_result(spec: ExecutorSpec, result: Result, source: str, dest: str) -> dict[str, Any]:
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "host": spec.ssh_host,
        "source": source,
        "destination": dest,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": "" if result.ok else (result.stderr or f"transfer exited {result.returncode}"),
    }


@mcp.tool()
def read_remote_log(path: str, lines: int = 100,
                    job_id: str | None = None,
                    executor_id: str | None = None) -> dict[str, Any]:
    """Read the end of a log on the executor that owns the job.

    Substitutes ``%j`` (and ``%A`` for an array parent) when ``job_id`` is
    given. A stored job is read from its original executor.
    """
    if not path.startswith("/") or "\x00" in path or not 1 <= lines <= 2000:
        return {"ok": False, "error": "Use an absolute path and 1–2000 lines"}
    if job_id is not None:
        spec, error = executor_for_job(job_id, executor_id)
    else:
        spec, error = resolve_executor(executor_id)
    if error or spec is None:
        return {"ok": False, "error": error or "No executor was selected", "path": path}
    resolved = path
    if job_id is not None:
        if job_id.startswith(PID_PREFIX):
            if "%j" in path or "%A" in path:
                return {"ok": False, "path": path, "executor_id": spec.executor_id,
                        "error": "detached jobs write job.log — pass that path, not a %j pattern"}
        elif not re.fullmatch(r"\d+(?:_\d+)?", job_id):
            return {"ok": False, "executor_id": spec.executor_id,
                    "error": "job_id must look like 12345, 12345_1, or pid:12345"}
        parent = job_id.split("_", 1)[0]
        resolved = path.replace("%j", job_id).replace("%A", parent)
    elif "%j" in path or "%A" in path:
        return {"ok": False, "path": path, "executor_id": spec.executor_id,
                "error": "path contains %j/%A — pass job_id=… to expand it "
                         "(e.g. read_remote_log(path=stdout_pattern, job_id='12345'))"}
    result = run_remote(
        f"tail -n {lines} -- {shlex.quote(resolved)}", executor_id=spec.executor_id,
    )
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "host": spec.ssh_host,
        "transport": spec.transport,
        "path": resolved,
        "requested_path": path,
        "job_id": job_id,
        "returncode": result.returncode,
        "text": result.stdout,
        "error": result.stderr if not result.ok else "",
    }


@mcp.tool()
def submit_remote_slurm_job(script_path: str, work_dir: str,
                            script_args: list[str] | None = None,
                            options: dict[str, str] | None = None,
                            dry_run: bool = False,
                            executor_id: str | None = None,
                            provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    """Submit an existing batch script with sbatch on one executor.

    The partition comes from ``options`` or that executor. A missing partition
    is rejected. ``dry_run`` returns the command without connecting.
    """
    spec, failure = _require(resolve_executor(executor_id))
    if failure or spec is None:
        return failure or {"ok": False, "error": "No executor was selected"}
    options = dict(options or {})
    partition = resolve_partition(options, spec)
    if not partition:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "scheduler slurm requires an explicit partition "
                "via options['partition'] or the executor partition"}
    options["partition"] = partition
    for name, value in (("script_path", script_path), ("work_dir", work_dir)):
        if not value.startswith("/") or "\x00" in value or "\n" in value:
            return {"ok": False, "executor_id": spec.executor_id,
                    "error": f"{name} must be an absolute remote path"}
    allowed = {"job-name", "partition", "cpus-per-task", "mem", "time", "gres",
               "account", "qos", "dependency", "array", "output", "error",
               "nodes", "ntasks"}
    unknown = sorted(set(options) - allowed)
    if unknown:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": f"Unsupported SLURM options: {', '.join(unknown)}"}
    values = list(options.values()) + list(script_args or [])
    if any(not isinstance(v, str) or "\x00" in v or "\n" in v for v in values):
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "Options and arguments must be single-line strings"}
    argv = ["sbatch", "--parsable", f"--chdir={work_dir}"]
    argv.extend(f"--{key}={value}" for key, value in options.items())
    argv.extend([script_path, *(script_args or [])])
    command = (
        f"cd {shlex.quote(work_dir)} && "
        f"test -r {shlex.quote(script_path)} && {shlex.join(argv)}"
    )
    stdout_path = str(options.get("output") or "")
    stderr_path = str(options.get("error") or "")
    context = {
        "host": spec.ssh_host,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "scheduler": "slurm",
        "script_path": script_path,
        "work_dir": work_dir,
        "command": command,
        "stdout_pattern": stdout_path,
        "stderr_pattern": stderr_path,
    }
    if dry_run:
        return {"ok": True, "preview": True, "executes": False, "submitted": False, **context}
    blocked = _effect_refused("submit_remote_slurm_job")
    if blocked:
        return {**blocked, **context}
    result = run_remote(command, timeout=60, executor_id=spec.executor_id)
    job_id = slurm_job_id(result.stdout) if result.ok else None
    if not result.ok or not job_id:
        return {"ok": False, **context, "stdout": result.stdout, "returncode": result.returncode,
                "error": result.stderr or "No valid job ID returned; check the queue before retrying"}
    saved = _job_view(
        spec, job_id, "slurm", work_dir, stdout_path, stderr_path, script_path=script_path,
    )
    saved.update(provenance_fields(provenance))
    record_job(saved)
    return {
        "ok": True, **context, **saved,
        "next": f"monitor_remote_slurm_job(job_id='{job_id}', executor_id='{spec.executor_id}')",
    }


def _monitor_detached(spec: ExecutorSpec, job_id: str, run_dir: str | None) -> dict[str, Any]:
    pid = local_pid(job_id)
    if not pid:
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "detached job_id must look like pid:12345"}
    if run_dir:
        if not run_dir.startswith("/") or "\x00" in run_dir or "\n" in run_dir:
            return {"ok": False, "executor_id": spec.executor_id,
                    "error": "run_dir must be an absolute path"}
        rc = run_remote(
            f"cat {shlex.quote(run_dir)}/job.exitcode 2>/dev/null",
            executor_id=spec.executor_id,
        )
        code = rc.stdout.strip() if rc.ok else ""
        if code.isdigit():
            ok = code == "0"
            return {"ok": True, "host": spec.ssh_host, "executor_id": spec.executor_id,
                    "transport": spec.transport, "scheduler": "none", "job_id": job_id,
                    "remote_job_id": job_id, "work_dir": run_dir,
                    "state": "COMPLETED" if ok else "FAILED",
                    "exit_code": code, "source": "exitcode"}
    proc = run_remote(f"ps -p {pid} -o stat= 2>/dev/null", executor_id=spec.executor_id)
    if proc.ok and proc.stdout.strip():
        return {"ok": True, "host": spec.ssh_host, "executor_id": spec.executor_id,
                "transport": spec.transport, "scheduler": "none", "job_id": job_id,
                "remote_job_id": job_id, "state": "RUNNING",
                "detail": proc.stdout.strip(), "source": "ps"}
    return {"ok": True, "host": spec.ssh_host, "executor_id": spec.executor_id,
            "transport": spec.transport, "scheduler": "none", "job_id": job_id,
            "remote_job_id": job_id, "state": "DONE_OR_GONE",
            "detail": "process gone and no job.exitcode — pass run_dir from submit_code",
            "source": "ps"}


@mcp.tool()
def monitor_remote_slurm_job(job_id: str, run_dir: str | None = None,
                             executor_id: str | None = None) -> dict[str, Any]:
    """Query a job on the executor that submitted it.

    The same numeric id on two hosts stays two jobs. Pass ``executor_id`` when
    this process has no record, or when the id is not unique.
    """
    spec, error = executor_for_job(job_id, executor_id)
    if error or spec is None:
        return {"ok": False, "error": error or "No executor was selected", "job_id": job_id}
    if job_is_detached(job_id, spec.scheduler):
        return _monitor_detached(spec, job_id, run_dir)
    if not re.fullmatch(r"\d+(?:_\d+)?", job_id):
        return {"ok": False, "executor_id": spec.executor_id,
                "error": "Expected a numeric SLURM job ID, jobid_taskid, or pid:N"}
    queue = run_remote(
        f"squeue --array -j {job_id} -h -o '%i|%T|%M|%R'", timeout=30,
        executor_id=spec.executor_id,
    )
    accounting = run_remote(
        f"sacct -j {job_id} -n -X -P -o JobID,State,ExitCode,Elapsed,AllocCPUS,ReqMem",
        timeout=30,
        executor_id=spec.executor_id,
    )

    def rows(output: str, keys: list[str]) -> list[dict[str, str]]:
        parsed = []
        for line in output.splitlines():
            fields = line.strip().split("|")
            if fields and fields[-1] == "":
                fields.pop()
            if len(fields) == len(keys) and re.fullmatch(r"\d+(?:_\d+)?", fields[0]):
                parsed.append(dict(zip(keys, fields)))
        return parsed

    stored = next(
        (item for item in jobs_for(job_id) if item.get("executor_id") == spec.executor_id),
        {},
    )
    return {
        "ok": queue.ok or accounting.ok,
        "host": spec.ssh_host,
        "executor_id": spec.executor_id,
        "transport": spec.transport,
        "scheduler": "slurm",
        "job_id": job_id,
        "remote_job_id": job_id,
        "last_known_status": stored.get("last_known_status"),
        "status_source": "scheduler" if (queue.ok or accounting.ok) else "persisted",
        "queue": rows(queue.stdout, ["job_id", "state", "elapsed", "reason"]),
        "accounting": rows(accounting.stdout,
                           ["job_id", "state", "exit_code", "elapsed", "cpus", "memory"]),
        "errors": {name: result.stderr or result.stdout for name, result in
                   (("squeue", queue), ("sacct", accounting)) if not result.ok},
    }


# Slurm cancel ids accepted by this server: a decimal job id, or job_task
# for an array element (task index may be 0). The cluster suffix from
# `sbatch --parsable` is stripped before an id is stored; it is not part of
# this grammar. Digits are ASCII only so a Unicode digit cannot slip through.
_SLURM_CANCEL_ID = re.compile(r"[0-9]{1,10}(?:_[0-9]{1,10})?\Z")
_SLURM_ID_MAX = 2**32 - 1
_SCHEDULER_NONE_CANCEL = (
    "scheduler none cannot cancel jobs; a job id is not a process id"
)


def _valid_slurm_cancel_id(job_id: object) -> bool:
    """True only for a Slurm id this server already cancels with scancel.

    The job component is a positive uint32. An array task index may be 0
    (`123_0`). Value 0, a blank id, and anything outside that grammar are
    rejected before a command is built.
    """
    if not isinstance(job_id, str) or not _SLURM_CANCEL_ID.fullmatch(job_id):
        return False
    job, sep, task = job_id.partition("_")
    job_number = int(job)
    if job_number < 1 or job_number > _SLURM_ID_MAX:
        return False
    if not sep:
        return True
    task_number = int(task)
    return 0 <= task_number <= _SLURM_ID_MAX


def _cancel_stopped(spec: ExecutorSpec, job_id: str, error: str) -> dict[str, Any]:
    """Structured refusal. No scheduler command and no process signal."""
    return {
        "ok": False,
        "executor_id": spec.executor_id,
        "host": spec.ssh_host,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "job_id": job_id,
        "remote_job_id": job_id,
        "error": error,
    }


def _run_scancel(spec: ExecutorSpec, job_id: str, timeout: int = 30) -> Result:
    """Run scancel as an argument vector. The id is one argument, not shell text.

    Local execution uses ``shell=False``. SSH appends the same two arguments
    after the destination; the id has already passed ``_valid_slurm_cancel_id``,
    so it cannot change the command. A failed scancel is returned as-is.
    """
    if not _valid_slurm_cancel_id(job_id):
        return Result(False, "", "refusing to cancel an id that is not a Slurm job id", 2)
    argv = ["scancel", job_id]
    if spec.transport == "local":
        command = argv
    elif spec.transport == "ssh":
        if not spec.ssh_host:
            return Result(False, "", "ssh executor is missing ssh_host. No other host was contacted.", 2)
        command = [*ssh_options(spec), ssh_destination(spec), *argv]
    else:
        return Result(
            False, "",
            f"Unsupported transport {spec.transport!r}. No fallback was attempted.",
            2,
        )
    try:
        result = subprocess.run(
            command, shell=False, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return Result(
            False, "",
            "Command timed out; submission may have succeeded. "
            "Check the queue before retrying.",
            124,
        )
    except OSError as exc:
        return Result(False, "", str(exc), 255)
    return Result(result.returncode == 0, result.stdout.strip(), result.stderr.strip(), result.returncode)


@mcp.tool()
def cancel_job(job_id: str, executor_id: str | None = None) -> dict[str, Any]:
    """Cancel a job on the executor that owns it. No other host is contacted.

    ``scheduler none`` has no queue. This tool does not signal a process for
    that executor. A Slurm id is passed only to ``scancel``.
    """
    if not isinstance(job_id, str):
        return {"ok": False, "error": "job_id must be a string", "job_id": job_id}
    spec, error = executor_for_job(job_id, executor_id)
    if error or spec is None:
        return {"ok": False, "error": error or "No executor was selected", "job_id": job_id}
    # No queue on this executor. Return before the id can be read as a pid.
    if spec.scheduler == "none":
        return _cancel_stopped(spec, job_id, _SCHEDULER_NONE_CANCEL)
    if spec.scheduler != "slurm":
        return _cancel_stopped(
            spec, job_id,
            "this executor's scheduler has no cancel interface",
        )
    if not _valid_slurm_cancel_id(job_id):
        return _cancel_stopped(
            spec, job_id,
            "job_id is not a Slurm id on this executor",
        )
    result = _run_scancel(spec, job_id, timeout=30)
    return {
        "ok": result.ok,
        "executor_id": spec.executor_id,
        "host": spec.ssh_host,
        "transport": spec.transport,
        "scheduler": spec.scheduler,
        "job_id": job_id,
        "remote_job_id": job_id,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "error": result.stderr if not result.ok else "",
    }


from mcp_footprint.runtime_knowledge import stamp_tool_contracts

stamp_tool_contracts(mcp)


if __name__ == "__main__":
    serve(mcp)
