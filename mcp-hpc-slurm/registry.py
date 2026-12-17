"""Executor registry for yeti-hpc-slurm.

Hosts are data. Nothing in this module names a cluster, a user, or a key.
A file configures every executor. The process environment configures at most
one executor, and only when no file is set.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ROOT_KEYS = {"default_executor", "executors"}
_EXECUTOR_KEYS = {
    "transport",
    "ssh_host",
    "ssh_user",
    "ssh_port",
    "identity_file",
    "scheduler",
    "work_dir",
    "partition",
    "capabilities",
    "connect_timeout",
    "remote_env",
    "label",
}
_HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*")
_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_MARKERS = ("PRIVATE KEY", "BEGIN OPENSSH", "BEGIN RSA")


@dataclass(frozen=True)
class ExecutorSpec:
    executor_id: str
    transport: str
    ssh_host: str = ""
    ssh_user: str = ""
    ssh_port: int | None = None
    identity_file: str = ""
    scheduler: str = "none"
    work_dir: str = ""
    partition: str = ""
    capabilities: tuple[str, ...] = ()
    connect_timeout: int = 10
    remote_env: tuple[tuple[str, str], ...] = ()
    label: str = ""

    def issues(self) -> list[str]:
        """Configuration gaps that do not by themselves reject the file."""
        found: list[str] = []
        if self.scheduler == "slurm" and not self.partition:
            found.append(
                "scheduler is slurm but partition is unset; "
                "submit requires options.partition or this executor's partition"
            )
        if self.transport == "ssh" and not self.ssh_host:
            found.append("transport is ssh but ssh_host is empty")
        return found

    def public(self) -> dict[str, Any]:
        """Caller-visible settings. Credential paths and env values stay out."""
        return {
            "executor_id": self.executor_id,
            "label": self.label,
            "transport": self.transport,
            "ssh_host": self.ssh_host,
            "ssh_user": self.ssh_user,
            "ssh_port": self.ssh_port,
            "identity_file_configured": bool(self.identity_file),
            "scheduler": self.scheduler,
            "work_dir": self.work_dir,
            "partition": self.partition,
            "capabilities": list(self.capabilities),
            "connect_timeout": self.connect_timeout,
            "remote_env_keys": [key for key, _value in self.remote_env],
            "issues": self.issues(),
        }


@dataclass(frozen=True)
class ExecutorRegistry:
    executors: dict[str, ExecutorSpec]
    default_executor: str | None
    source: str

    def resolve(self, executor_id: str | None) -> tuple[ExecutorSpec | None, str]:
        """Select one executor. Never substitutes a different id."""
        requested = str(executor_id or "").strip()
        if requested:
            spec = self.executors.get(requested)
            if spec is None:
                known = ", ".join(sorted(self.executors)) or "(none)"
                return None, (
                    f"Unknown executor_id {requested!r}. Configured: {known}. "
                    "No other host was contacted."
                )
            return spec, ""
        if self.default_executor:
            spec = self.executors.get(self.default_executor)
            if spec is None:
                return None, (
                    f"default_executor {self.default_executor!r} is not configured. "
                    "No host was selected."
                )
            return spec, ""
        if not self.executors:
            return None, "No executors are configured. No host was selected."
        return None, (
            "executor_id is required. Multiple executors are configured and "
            "default_executor is unset. No host was selected."
        )


def _secret(value: str) -> bool:
    text = value.upper()
    return any(marker in text for marker in _SECRET_MARKERS)


def _clean_scheduler(value: Any) -> str:
    text = str("none" if value is None else value).strip().lower()
    if text == "local":
        text = "none"
    return text


def parse_registry(data: Any, *, source: str) -> tuple[ExecutorRegistry | None, str]:
    if not isinstance(data, dict):
        return None, f"{source} must be an object with an executors map"
    unknown = sorted(set(data) - _ROOT_KEYS)
    if unknown:
        return None, f"{source} has unknown keys: {', '.join(unknown)}"
    raw_executors = data.get("executors")
    if not isinstance(raw_executors, dict) or not raw_executors:
        return None, f"{source} needs a non-empty executors object"
    default_raw = data.get("default_executor")
    default = str(default_raw or "").strip() or None
    specs: dict[str, ExecutorSpec] = {}
    errors: list[str] = []
    for key, body in raw_executors.items():
        executor_id = str(key or "").strip()
        if not _ID_RE.fullmatch(executor_id or ""):
            errors.append(f"executor id {key!r} must match {_ID_RE.pattern}")
            continue
        if executor_id in specs:
            errors.append(f"duplicate executor id {executor_id}")
            continue
        spec, error = _parse_executor(executor_id, body)
        if error:
            errors.append(error)
            continue
        assert spec is not None
        specs[executor_id] = spec
    if default and default not in specs and not errors:
        errors.append(
            f"default_executor {default!r} is not one of: {', '.join(sorted(specs))}"
        )
    if errors:
        return None, f"{source} is invalid: " + "; ".join(errors)
    if default and default not in specs:
        return None, f"{source} default_executor {default!r} is not configured"
    return ExecutorRegistry(specs, default, source), ""


def _parse_executor(executor_id: str, body: Any) -> tuple[ExecutorSpec | None, str]:
    if not isinstance(body, dict):
        return None, f"{executor_id} must be an object"
    unknown = sorted(set(body) - _EXECUTOR_KEYS)
    if unknown:
        return None, f"{executor_id} has unknown keys: {', '.join(unknown)}"
    transport = str(body.get("transport") or "").strip().lower()
    if transport not in {"local", "ssh"}:
        return None, f"{executor_id} transport must be local or ssh"
    scheduler = _clean_scheduler(body.get("scheduler", "none"))
    if scheduler not in {"none", "slurm"}:
        return None, f"{executor_id} scheduler must be none or slurm"
    ssh_host = str(body.get("ssh_host") or "").strip()
    ssh_user = str(body.get("ssh_user") or "").strip()
    identity = str(body.get("identity_file") or "").strip()
    work_dir = str(body.get("work_dir") or "").strip()
    partition = str(body.get("partition") or "").strip()
    label = str(body.get("label") or "").strip()
    for name, value in (
        ("ssh_host", ssh_host),
        ("ssh_user", ssh_user),
        ("identity_file", identity),
        ("work_dir", work_dir),
        ("partition", partition),
        ("label", label),
    ):
        if _secret(value) or "\n" in value or "\x00" in value:
            return None, f"{executor_id} {name} contains a secret or a newline"
    if transport == "ssh":
        if not ssh_host:
            return None, f"{executor_id} transport ssh requires ssh_host (an SSH config alias)"
        if not _HOST_RE.fullmatch(ssh_host):
            return None, f"{executor_id} ssh_host is not an SSH alias"
        if ssh_user and not _HOST_RE.fullmatch(ssh_user):
            return None, f"{executor_id} ssh_user is not a single token"
    elif any((ssh_host, ssh_user, identity, body.get("ssh_port"))):
        return None, f"{executor_id} transport local cannot set SSH connection fields"
    port = body.get("ssh_port")
    ssh_port: int | None = None
    if port not in (None, ""):
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return None, f"{executor_id} ssh_port must be an integer from 1 to 65535"
        ssh_port = port
    timeout = body.get("connect_timeout", 10)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 120:
        return None, f"{executor_id} connect_timeout must be an integer from 1 to 120"
    if work_dir and (not work_dir.startswith("/") or any(c in work_dir for c in "\n\x00")):
        return None, f"{executor_id} work_dir must be an absolute path"
    capabilities = body.get("capabilities") or []
    if not isinstance(capabilities, list) or not all(isinstance(item, str) and item.strip() for item in capabilities):
        return None, f"{executor_id} capabilities must be a list of strings"
    remote_env_raw = body.get("remote_env") or {}
    if not isinstance(remote_env_raw, dict):
        return None, f"{executor_id} remote_env must be an object of environment names"
    remote_env: list[tuple[str, str]] = []
    for env_key, env_value in remote_env_raw.items():
        if not _ENV_RE.fullmatch(str(env_key)):
            return None, f"{executor_id} remote_env key {env_key!r} is not an environment name"
        text = str(env_value)
        if _secret(text) or "\n" in text or "\x00" in text:
            return None, f"{executor_id} remote_env {env_key} contains a secret or a newline"
        remote_env.append((str(env_key), text))
    return ExecutorSpec(
        executor_id=executor_id,
        transport=transport,
        ssh_host=ssh_host if transport == "ssh" else "",
        ssh_user=ssh_user if transport == "ssh" else "",
        ssh_port=ssh_port if transport == "ssh" else None,
        identity_file=identity if transport == "ssh" else "",
        scheduler=scheduler,
        work_dir=work_dir,
        partition=partition,
        capabilities=tuple(dict.fromkeys(item.strip() for item in capabilities)),
        connect_timeout=timeout,
        remote_env=tuple(remote_env),
        label=label,
    ), ""


_BOOTSTRAP_REGISTRY: dict[str, Any] = {
    "default_executor": "local",
    "executors": {
        "local": {
            "label": "This machine",
            "transport": "local",
            "scheduler": "none",
            "work_dir": "",
            "capabilities": ["bash"],
        }
    },
}


def _checkout_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _inside_checkout(path: Path) -> bool:
    resolved = path.expanduser().resolve()
    root = _checkout_root()
    return resolved == root or root in resolved.parents


def default_executors_path() -> Path:
    """Writable registry on this machine, outside the checkout.

    ``YETI_HOST_STATE_DIR`` selects the directory. Otherwise the file is
    ``~/.cache/yeti-mcp/executors.local.json``. A registry that already exists
    inside the checkout is copied once when the host file is missing.
    """
    raw = os.environ.get("YETI_HOST_STATE_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".cache" / "yeti-mcp"
    path = (base / "executors.local.json").resolve()
    if _inside_checkout(path):
        raise RuntimeError("executor registry must stay outside the YETI-MCP checkout")
    legacy = Path(__file__).resolve().parent / "config" / "executors.local.json"
    if not path.exists() and legacy.is_file():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(legacy.read_bytes())
        except OSError:
            pass
    return path


def resolve_executors_path(explicit: str = "") -> Path:
    """Use an explicit registry. ``executors.local.json`` inside the checkout is not used."""
    text = str(explicit or "").strip()
    if text:
        raw = Path(text).expanduser()
        resolved = raw.resolve() if raw.is_absolute() else (_checkout_root() / raw).resolve()
        if resolved.name != "executors.local.json" or not _inside_checkout(resolved):
            return resolved
    return default_executors_path()


def bootstrap_executors_file(path: str | Path) -> tuple[ExecutorRegistry | None, str]:
    """Create a minimal local-only registry when the configured file is missing."""
    file = Path(path)
    if file.suffix.lower() != ".json":
        return None, (
            f"executor registry must be a .json file: {path}. "
            "No executor was written."
        )
    if file.is_file():
        return load_executors_file(str(file))
    registry, parse_error = parse_registry(_BOOTSTRAP_REGISTRY, source=str(file))
    if parse_error or registry is None:
        return None, parse_error or f"{path} bootstrap is invalid"
    file.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_BOOTSTRAP_REGISTRY, indent=2, ensure_ascii=False) + "\n"
    try:
        file.write_text(text, encoding="utf-8")
    except OSError as exc:
        return None, f"could not create {file}: {exc}"
    return registry, ""


def upsert_executor_file(
    path: str,
    executor_id: str,
    body: dict[str, Any],
    *,
    make_default: bool = False,
) -> tuple[ExecutorRegistry | None, str]:
    """Merge one executor into the on-disk registry and rewrite the file."""
    eid = str(executor_id or "").strip()
    if not _ID_RE.fullmatch(eid or ""):
        return None, f"executor_id {executor_id!r} must match {_ID_RE.pattern}"
    spec, error = _parse_executor(eid, body)
    if error or spec is None:
        return None, error or f"{eid} could not be parsed"
    file = Path(path)
    if file.suffix.lower() != ".json":
        return None, (
            f"HPC_EXECUTORS_FILE must be a .json file to register executors: {path}. "
            "No executor was written."
        )
    data: dict[str, Any]
    if file.is_file():
        try:
            loaded = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"HPC_EXECUTORS_FILE could not be read: {exc}. No executor was written."
        if not isinstance(loaded, dict):
            return None, f"HPC_EXECUTORS_FILE {path} must be a JSON object. No executor was written."
        data = loaded
    else:
        file.parent.mkdir(parents=True, exist_ok=True)
        data = {"default_executor": None, "executors": {}}
    if not isinstance(data.get("executors"), dict):
        data["executors"] = {}
    data["executors"][eid] = body
    if make_default:
        data["default_executor"] = eid
    registry, parse_error = parse_registry(data, source=str(file))
    if parse_error or registry is None:
        return None, parse_error or f"{path} is invalid after update. No executor was written."
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = file.with_name(file.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(file)
    except OSError as exc:
        return None, f"HPC_EXECUTORS_FILE could not be written: {exc}. No executor was written."
    return registry, ""


def load_executors_file(path: str) -> tuple[ExecutorRegistry | None, str]:
    """Load a registry. A missing or invalid file is an error, not a local fallback."""
    file = Path(path)
    if not file.is_file():
        return None, (
            f"HPC_EXECUTORS_FILE does not exist: {path}. "
            "No executor was selected."
        )
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"HPC_EXECUTORS_FILE could not be read: {exc}. No executor was selected."
    suffix = file.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(text)
        else:
            data = _load_yaml_document(text, str(file))
    except ValueError as exc:
        return None, f"HPC_EXECUTORS_FILE {path} could not be parsed: {exc}. No executor was selected."
    return parse_registry(data, source=str(file))


def _load_yaml_document(text: str, path: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise ValueError(
            f"{path} is YAML but PyYAML is not installed for yeti-hpc-slurm. "
            "Use a .json registry, as in config/executors.example.json."
        ) from exc
    loaded = yaml.safe_load(text)
    if loaded is None:
        raise ValueError("document is empty")
    return loaded
