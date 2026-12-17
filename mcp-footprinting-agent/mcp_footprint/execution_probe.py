"""Execution-environment facts for caller submission gates.

Facts are collected on the configured execution host via the Executor. Local
laptop Path checks are not used when mode is ssh. In-container bind visibility
is established only by an explicit in-container probe (or a test double). Host
path presence and launcher bind syntax alone are reported separately and do not
set ``container_bind_visible`` to true.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from typing import Any

from .config import Config

_OFFLINE_GATE = frozenset({"1", "true", "yes", "on"})

# Process-local test authorization. Env vars alone cannot open live transport
# while test isolation is active; callers must call authorize_test_remote_mock.
_TEST_REMOTE_AUTH_MODE: str | None = None
_TEST_REMOTE_AUTH_REASON: str = ""

# yeti-hpc-slurm tools that touch a host (SSH, rsync, Slurm). Registry-only
# list/register/inspect stay available under isolation for local unit tests.
_HOST_SIDE_EFFECT_TOOLS = frozenset({
    "test_executor",
    "connect_hpc",
    "execute_command",
    "sync_directory",
    "fetch_remote_file",
    "read_remote_log",
    "submit_code",
    "submit_local_script",
    "submit_remote_slurm_job",
    "monitor_remote_slurm_job",
    "cancel_job",
})


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _OFFLINE_GATE


def offline_execution_gate_active() -> bool:
    return _env_flag("FOOTPRINT_MCP_OFFLINE_EXECUTION_GATE")


def test_isolation_active() -> bool:
    """True under pytest unit isolation (set by conftest) or an explicit flag."""
    if _env_flag("FOOTPRINT_MCP_TEST_ISOLATION"):
        return True
    return bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())


def authorize_test_remote_mock(*, reason: str) -> None:
    """Allow Executor/HPC tool paths to call a patched fake ``get_client``.

    This does not authorize contact with a real cluster. ``FOOTPRINT_MCP_ALLOW_LIVE_REMOTE``
    alone is not enough under test isolation. Pass a non-empty audit ``reason``.
    """
    text = str(reason or "").strip()
    if not text:
        raise ValueError("authorize_test_remote_mock requires a non-empty reason")
    global _TEST_REMOTE_AUTH_MODE, _TEST_REMOTE_AUTH_REASON
    _TEST_REMOTE_AUTH_MODE = "mock"
    _TEST_REMOTE_AUTH_REASON = text


def clear_test_remote_authorization() -> None:
    """Drop process-local mock/live test authorization."""
    global _TEST_REMOTE_AUTH_MODE, _TEST_REMOTE_AUTH_REASON
    _TEST_REMOTE_AUTH_MODE = None
    _TEST_REMOTE_AUTH_REASON = ""


def test_remote_mock_authorized() -> bool:
    return _TEST_REMOTE_AUTH_MODE == "mock"


def test_remote_auth_reason() -> str:
    return _TEST_REMOTE_AUTH_REASON


def host_side_effect_tool(tool: str) -> bool:
    return str(tool or "").strip() in _HOST_SIDE_EFFECT_TOOLS


def live_remote_allowed() -> bool:
    """Whether Footprint may open yeti-hpc-slurm host transport.

    Under test isolation, only ``authorize_test_remote_mock`` opens the path
    (for a patched fake client). ``FOOTPRINT_MCP_ALLOW_LIVE_REMOTE`` alone never
    lifts isolation. Outside tests, the offline gate still denies unless that
    allow flag is set for an intentional live check.
    """
    if test_isolation_active():
        return test_remote_mock_authorized()
    if offline_execution_gate_active():
        return _env_flag("FOOTPRINT_MCP_ALLOW_LIVE_REMOTE")
    return True


def deny_live_remote_reason() -> str:
    if live_remote_allowed():
        return ""
    if test_isolation_active():
        return (
            "FOOTPRINT_MCP_TEST_ISOLATION blocks live remote executors in tests. "
            "FOOTPRINT_MCP_ALLOW_LIVE_REMOTE alone does not lift isolation. "
            "Call authorize_test_remote_mock(reason=...) after patching get_client. "
            "No host was contacted."
        )
    if offline_execution_gate_active():
        return (
            "FOOTPRINT_MCP_OFFLINE_EXECUTION_GATE blocks SSH via yeti-hpc-slurm "
            "in this process. No host was contacted."
        )
    return "live remote transport denied. No host was contacted."


def execution_context_fingerprint(cfg: Config) -> str:
    """Stable id for the execution slice this probe describes."""
    payload = {
        "mode": str(getattr(cfg.execution, "mode", "") or ""),
        "ssh_host": str(getattr(cfg.execution, "ssh_host", "") or ""),
        "scheduler": str(getattr(cfg.execution, "scheduler", "") or ""),
        "container_runtime": str(getattr(cfg.execution, "container_runtime", "") or ""),
        "drivers_dir": str(getattr(cfg, "drivers_dir", "") or ""),
        "containers_dir": str(getattr(cfg.execution, "containers_dir", "") or ""),
        "runs_root": str(getattr(cfg, "runs_root", "") or ""),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _runtime_binary_state(executor: Any, runtime: str) -> str:
    if runtime not in {"docker", "apptainer"}:
        return "not_applicable"
    binary = "docker" if runtime == "docker" else "apptainer"
    run = getattr(executor, "run", None)
    if not callable(run):
        return "unprobed"
    try:
        res = run(f"command -v {binary}", effect=False, timeout=30)
    except Exception:
        return "transport_error"
    if not getattr(res, "ok", False):
        return "transport_error"
    rc = getattr(res, "returncode", 1)
    if rc is None:
        rc = 1
    return "present" if int(rc) == 0 else "missing"


def probe_container_bind_in_runtime(
    executor: Any,
    cfg: Config,
    *,
    image_path: str,
    drivers_host: str,
    mount_dest: str,
) -> dict[str, Any]:
    """In-container drivers mount check. Does not pull images."""
    runtime = (str(getattr(cfg.execution, "container_runtime", "") or "")).strip().lower()
    mode = str(getattr(cfg.execution, "mode", "") or "local")
    if offline_execution_gate_active():
        return {
            "attempted": False,
            "verification": "skipped_offline_gate",
            "visible": None,
            "detail": "FOOTPRINT_MCP_OFFLINE_EXECUTION_GATE is set; no container exec probe",
        }
    if runtime not in {"docker", "apptainer"}:
        return {
            "attempted": False,
            "verification": "none",
            "visible": None,
            "failed": False,
            "executed": False,
            "needs_input": ["container_runtime"],
            "ask": "Which container runtime should this check use, docker or apptainer?",
            "detail": "container runtime was not set",
        }
    from .workspace_roots import REL_METHODS_DRIVERS, fixed_or_external

    if not drivers_host:
        configured = str(getattr(cfg, "drivers_dir", "") or "").strip()
        if configured:
            drivers_host = configured
        else:
            placed = fixed_or_external(str(getattr(cfg, "runs_root", "") or ""), REL_METHODS_DRIVERS)
            if not placed.get("ok"):
                return {
                    "attempted": False,
                    "verification": "unprobed",
                    "visible": None,
                    "failed": False,
                    "executed": False,
                    "needs_input": placed.get("needs_input"),
                    "ask": placed.get("ask"),
                    "detail": "drivers directory follows the work directory",
                }
            drivers_host = str(placed["path"])
    if not mount_dest:
        mount_dest = str(getattr(cfg.execution, "drivers_mount", "") or "").strip() or "/opt/mcp_drivers"
    if not image_path:
        return {
            "attempted": False,
            "verification": "unprobed",
            "visible": None,
            "failed": False,
            "executed": False,
            "detail": (
                "No image path was given. Pass an absolute image path to check that file. "
                "Images otherwise live under the work directory."
            ),
        }
    binary_state = _runtime_binary_state(executor, runtime)
    if binary_state != "present":
        return {
            "attempted": False,
            "verification": "runtime_missing",
            "visible": None,
            "detail": f"{runtime} executable is {binary_state} on the execution host",
        }
    run = getattr(executor, "run", None)
    if not callable(run):
        return {"attempted": False, "verification": "unprobed", "visible": None, "detail": "no executor.run"}
    bind = f"{drivers_host}:{mount_dest}:ro"
    if runtime == "apptainer":
        cmd = (
            f"apptainer exec --bind {shlex.quote(bind)} "
            f"{shlex.quote(image_path)} test -d {shlex.quote(mount_dest)}"
        )
    else:
        cmd = (
            f"docker run --rm -v {shlex.quote(bind)} "
            f"{shlex.quote(image_path)} test -d {shlex.quote(mount_dest)}"
        )
    try:
        res = run(cmd, effect=False, timeout=120)
    except Exception as exc:
        return {
            "attempted": True,
            "verification": "in_container",
            "visible": False,
            "detail": str(exc),
        }
    if not getattr(res, "ok", False):
        detail = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "probe failed")
        return {
            "attempted": True,
            "verification": "in_container",
            "visible": False,
            "detail": detail,
        }
    rc = getattr(res, "returncode", 1)
    if rc is None:
        rc = 1
    visible = int(rc) == 0
    transport = "ssh" if mode == "ssh" else "local"
    return {
        "attempted": True,
        "verification": "in_container",
        "probe_transport": transport,
        "visible": visible,
        "detail": "mount visible inside container" if visible else "mount not visible inside container",
    }


def probe_execution_environment(
    cfg: Config,
    executor: Any,
    *,
    image_host_paths: dict[str, str],
    drivers_host_state: str,
) -> dict[str, Any]:
    """Structured probe for independent caller execution readiness."""
    from .readiness import _driver_bind_status

    runtime = (str(getattr(cfg.execution, "container_runtime", "") or "")).strip().lower()
    mode = str(getattr(cfg.execution, "mode", "") or "local")
    drivers = str(getattr(cfg, "drivers_dir", "") or "").strip()
    mount = str(getattr(cfg.execution, "drivers_mount", "") or "").strip() or "/opt/mcp_drivers"
    bind_status = _driver_bind_status(cfg, drivers_host_state)
    bind_in_launcher = bool(bind_status.get("occurrences_per_container", 0) > 0 and bind_status.get("spec"))
    runtime_bin = _runtime_binary_state(executor, runtime) if runtime in {"docker", "apptainer"} else "not_applicable"

    primary_image = ""
    for path in image_host_paths.values():
        if path:
            primary_image = path
            break

    bind_probe = probe_container_bind_in_runtime(
        executor,
        cfg,
        image_path=primary_image,
        drivers_host=drivers,
        mount_dest=mount,
    )
    visible = bind_probe.get("visible")
    container_bind_visible: bool | None
    if visible is True:
        container_bind_visible = True
    elif visible is False:
        container_bind_visible = False
    else:
        container_bind_visible = None

    return {
        "fingerprint": execution_context_fingerprint(cfg),
        "probe_scope": "execution_host",
        "execution_mode": mode,
        "ssh_host": str(getattr(cfg.execution, "ssh_host", "") or "") if mode == "ssh" else "",
        "container_runtime": runtime or "",
        "runtime_executable": runtime_bin,
        "drivers_host": drivers,
        "drivers_host_state": drivers_host_state,
        "drivers_bind_spec": bind_status.get("spec") or "",
        "bind_in_launcher": bind_in_launcher,
        "container_bind_probe": bind_probe,
        "container_bind_visible": container_bind_visible,
        "image_host_paths": dict(image_host_paths),
        "offline_gate": offline_execution_gate_active(),
    }


def probe_stale(stored: dict[str, Any] | None, cfg: Config) -> bool:
    """True when stored probe fingerprint does not match current execution config."""
    if not isinstance(stored, dict):
        return True
    return str(stored.get("fingerprint") or "") != execution_context_fingerprint(cfg)