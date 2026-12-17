"""Execution workdir (runs_root and derived paths) — user confirmation before writes."""

from __future__ import annotations

import hashlib
import json
import os
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any

from .config import Config, config_workdir
from .confirmation_policy import asks
from .workspace_binding import SNAPSHOT_FILENAME
from .workspace_layout import ensure_workspace_dirs, workspace_layout_for_cfg

# Per MCP server process: identities the user confirmed this session.
# Each entry is the grant field tuple from ``_GRANT_FIELDS``.
# A matching grant file restores that same identity after the call ends.
# A different executor, path, checksum, scheduler, runtime, or partition does not match.
_GRANT_FIELDS = (
    "runs_root",
    "config_path",
    "config_sha256",
    "project_root",
    "executor_id",
    "scheduler",
    "container_runtime",
    "partition",
)
_CONFIRMED_IDENTITIES: set[tuple[str, ...]] = set()
# User approved creating directories on disk under this runs_root (not just the path strings).
# Directory creation stays in memory so a restart does not mkdir by itself.
_CONFIRMED_CREATE_ROOTS: set[str] = set()
# Copies private to the tool call. Overlapping calls do not share these sets.
_CALL_IDS: ContextVar[set[tuple[str, ...]] | None] = ContextVar(
    "yeti_call_workdir_ids", default=None,
)
_AUTH_ERROR: ContextVar[str] = ContextVar("yeti_workdir_auth_error", default="")
_CALL_CREATES: ContextVar[set[str] | None] = ContextVar(
    "yeti_call_create_roots", default=None,
)
_GRANT_VERSION = 2


def _identity_set() -> set[tuple[str, ...]]:
    bound = _CALL_IDS.get()
    return bound if bound is not None else _CONFIRMED_IDENTITIES


def _create_set() -> set[str]:
    bound = _CALL_CREATES.get()
    return bound if bound is not None else _CONFIRMED_CREATE_ROOTS


def _remote(cfg: Config) -> bool:
    return str(getattr(getattr(cfg, "execution", None), "mode", "") or "") == "ssh"


def _norm_host(cfg: Config, path: str) -> str:
    """Normalize a path on the host that owns it.

    Remote paths are not resolved on this machine. Local paths still resolve
    so a symlink and its target share one grant.
    """
    text = str(path or "").strip()
    if not text:
        return ""
    if _remote(cfg):
        return text.rstrip("/") if text != "/" else text
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _executor_id(cfg: Config) -> str:
    execution = cfg.execution
    return str(execution.executor_id or execution.ssh_host or "").strip()


def _execution_fields(cfg: Config) -> dict[str, str]:
    execution = cfg.execution
    return {
        "executor_id": _executor_id(cfg),
        "scheduler": str(execution.scheduler or ""),
        "container_runtime": str(execution.container_runtime or ""),
        "partition": str(execution.slurm.partition or ""),
    }


def bind_call_workdir_state() -> tuple[Token[Any], Token[Any]] | None:
    """Give this call its own confirmation sets. Nested calls keep the outer sets."""
    if _CALL_IDS.get() is not None:
        return None
    _AUTH_ERROR.set("")
    return (
        _CALL_IDS.set(set(_CONFIRMED_IDENTITIES)),
        _CALL_CREATES.set(set(_CONFIRMED_CREATE_ROOTS)),
    )


def reset_call_workdir_state(token: tuple[Token[Any], Token[Any]] | None) -> None:
    if token is None:
        return
    ids, creates = token
    _CALL_CREATES.reset(creates)
    _CALL_IDS.reset(ids)


def _norm(path: str) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def grant_path_for(cfg: Config) -> Path | None:
    """Grant file beside the config that produced ``cfg``.

    On an SSH executor the path is on that host and is not resolved locally.
    ``FOOTPRINT_WORKDIR_GRANT`` overrides the location for tests and is local.
    """
    override = os.environ.get("FOOTPRINT_WORKDIR_GRANT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    config_path = _norm_host(cfg, str(getattr(cfg, "config_path", "") or ""))
    if not config_path:
        return None
    if _remote(cfg):
        return Path(str(Path(config_path).parent)) / ".workdir-grant.json"
    return Path(config_path).expanduser().resolve().parent / ".workdir-grant.json"


def _grant_is_local(cfg: Config) -> bool:
    return bool(os.environ.get("FOOTPRINT_WORKDIR_GRANT", "").strip()) or not _remote(cfg)


def _fingerprint(cfg: Config) -> tuple[str, str]:
    """SHA-256 of the config file on the execution host, plus an error when it is empty."""
    config_path = _norm_host(cfg, str(getattr(cfg, "config_path", "") or ""))
    if not config_path:
        return "", "configuration path is empty"
    from .executor import Executor

    try:
        digest = Executor(cfg.execution).file_sha256(config_path, timeout=60)
    except OSError as exc:
        return "", f"configuration fingerprint failed: {exc}"
    if not digest or len(digest) != 64:
        if _remote(cfg):
            return "", (
                "configuration fingerprint is empty: "
                f"configuration file is not readable on the execution host: {config_path}"
            )
        return "", (
            "configuration fingerprint is empty: "
            f"configuration file is not readable: {config_path}"
        )
    return digest, ""


def _config_sha256(cfg: Config) -> str:
    digest, _error = _fingerprint(cfg)
    return digest


def _grant_identity(cfg: Config) -> dict[str, str] | None:
    root = _norm_host(cfg, str(cfg.runs_root or ""))
    config_path = _norm_host(cfg, str(getattr(cfg, "config_path", "") or ""))
    project = _norm(str(getattr(cfg, "config_workdir", "") or "")) or _norm(str(config_workdir()))
    digest, error = _fingerprint(cfg)
    if error:
        _AUTH_ERROR.set(error)
    if not root or not config_path or not digest or not project:
        return None
    identity = {
        "runs_root": root,
        "config_path": config_path,
        "config_sha256": digest,
        "project_root": project,
    }
    identity.update(_execution_fields(cfg))
    return identity


def _parse_grants(text: str) -> list[dict[str, str]]:
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, UnicodeError):
        return []
    if not isinstance(payload, dict) or payload.get("version") != _GRANT_VERSION:
        return []
    rows = payload.get("grants")
    if not isinstance(rows, list):
        return []
    required = ("runs_root", "config_path", "config_sha256", "project_root")
    out: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = {key: str(row.get(key) or "") for key in _GRANT_FIELDS}
        if not all(item[key] for key in required):
            continue
        if len(item["config_sha256"]) != 64:
            continue
        out.append(item)
    return out


def _read_grant_text(cfg: Config, path: Path) -> str | None:
    if _grant_is_local(cfg):
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None
    from .executor import Executor

    res = Executor(cfg.execution).read_file(str(path), max_bytes=1_000_000)
    if not res.ok:
        return None
    return res.stdout


def _write_grant_text(cfg: Config, path: Path, text: str) -> bool:
    if _grant_is_local(cfg):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError:
            return False
        return True
    from .executor import Executor

    res = Executor(cfg.execution).write_file(str(path), text, mkdir=True)
    return bool(res.ok)


def _grant_rows(cfg: Config) -> list[dict[str, str]]:
    path = grant_path_for(cfg)
    if path is None:
        return []
    text = _read_grant_text(cfg, path)
    if not text:
        return []
    return _parse_grants(text)


def _read_grants(path: Path) -> list[dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return _parse_grants(text)


def _write_grants(cfg: Config, path: Path, grants: list[dict[str, str]]) -> bool:
    payload = json.dumps({"version": _GRANT_VERSION, "grants": grants}, indent=2) + "\n"
    return _write_grant_text(cfg, path, payload)


def _identity_key(identity: dict[str, str]) -> tuple[str, ...]:
    return tuple(identity[key] for key in _GRANT_FIELDS)


def _matching_grant(cfg: Config) -> dict[str, str] | None:
    identity = _grant_identity(cfg)
    if identity is None:
        return None
    for row in _grant_rows(cfg):
        if row == identity:
            return row
    return None


def _stale_grant(cfg: Config, identity: dict[str, str]) -> bool:
    for row in _grant_rows(cfg):
        same_slot = (
            row["runs_root"] == identity["runs_root"]
            and row["config_path"] == identity["config_path"]
            and row["executor_id"] == identity["executor_id"]
        )
        if same_slot and row["config_sha256"] != identity["config_sha256"]:
            return True
    return False


def _persist_grant(cfg: Config, identity: dict[str, str]) -> bool:
    """Write the grant and read it back. An empty fingerprint is not stored."""
    if len(identity.get("config_sha256") or "") != 64:
        _AUTH_ERROR.set("configuration fingerprint is empty")
        return False
    path = grant_path_for(cfg)
    if path is None:
        _AUTH_ERROR.set("workdir authorization was not persisted: configuration path is empty")
        return False
    rows = _grant_rows(cfg)
    if identity not in rows:
        kept = [
            row for row in rows
            if not (
                row["runs_root"] == identity["runs_root"]
                and row["config_path"] == identity["config_path"]
                and row["executor_id"] == identity["executor_id"]
            )
        ]
        kept.append(identity)
        if not _write_grants(cfg, path, kept):
            _AUTH_ERROR.set("workdir authorization was not persisted")
            return False
    matched = _matching_grant(cfg)
    if matched != identity:
        _AUTH_ERROR.set("workdir authorization was not persisted")
        return False
    _AUTH_ERROR.set("")
    return True


def confirm_workdir(cfg: Config, *, persist: bool = False) -> str:
    """Remember this workdir for the rest of this call.

    The identity is the work directory, config path, config checksum, project
    root, executor, scheduler, container runtime, and partition. An empty
    checksum is not recorded. ``persist=True`` writes that identity and reads
    it back before the call is treated as confirmed.
    """
    _AUTH_ERROR.set("")
    root = _norm_host(cfg, str(cfg.runs_root or ""))
    identity = _grant_identity(cfg)
    if identity is None:
        return ""
    if persist and not _persist_grant(cfg, identity):
        return ""
    _identity_set().add(_identity_key(identity))
    return root


def revoke_workdir_grant(cfg: Config) -> None:
    """Drop this executor's approval for this workdir and config path."""
    from .runtime_guard import checkpoint_execution
    checkpoint_execution("workdir_grant")
    identity = _grant_identity(cfg)
    root = identity["runs_root"] if identity is not None else _norm_host(cfg, str(cfg.runs_root or ""))
    config_path = identity["config_path"] if identity is not None else _norm_host(
        cfg, str(getattr(cfg, "config_path", "") or ""),
    )
    executor_id = identity["executor_id"] if identity is not None else _executor_id(cfg)
    stale = {
        key for key in _identity_set()
        if key[0] == root and key[1] == config_path and key[4] == executor_id
    }
    _identity_set().difference_update(stale)
    path = grant_path_for(cfg)
    if path is None:
        return
    grants = [
        row for row in _grant_rows(cfg)
        if not (
            row["runs_root"] == root
            and row["config_path"] == config_path
            and row["executor_id"] == executor_id
        )
    ]
    if not grants and _grant_is_local(cfg):
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                return
        return
    if grants or not _grant_is_local(cfg):
        _write_grants(cfg, path, grants)


def workdir_is_confirmed(cfg: Config) -> bool:
    identity = _grant_identity(cfg)
    if identity is None:
        return False
    if _identity_key(identity) in _identity_set():
        return True
    return _matching_grant(cfg) is not None


def snapshot_workdir_confirmation() -> tuple[set[tuple[str, ...]], set[str]]:
    return set(_CONFIRMED_IDENTITIES), set(_CONFIRMED_CREATE_ROOTS)


def restore_workdir_confirmation(
    identities: set[tuple[str, ...]],
    creates: set[str],
) -> None:
    _CONFIRMED_IDENTITIES.clear()
    _CONFIRMED_IDENTITIES.update(identities)
    _CONFIRMED_CREATE_ROOTS.clear()
    _CONFIRMED_CREATE_ROOTS.update(creates)


def authorization_status(cfg: Config) -> dict[str, Any]:
    """Explain whether this executor's approval matches the current config file."""
    digest, error = _fingerprint(cfg)
    identity = _grant_identity(cfg) if digest else None
    matched = None
    if identity is not None:
        for row in _grant_rows(cfg):
            if row == identity:
                matched = row
                break
        if matched is None and _stale_grant(cfg, identity):
            error = error or (
                "configuration fingerprint changed; confirm the work directory again"
            )
    note = _AUTH_ERROR.get()
    confirmed = False
    if identity is not None and (
        _identity_key(identity) in _identity_set() or matched is not None
    ):
        confirmed = True
    if not confirmed and note:
        error = error or note
    fields = _execution_fields(cfg)
    return {
        "confirmed": confirmed,
        "persisted": matched is not None and confirmed,
        "runs_root": _norm_host(cfg, str(cfg.runs_root or "")),
        "config_path": _norm_host(cfg, str(getattr(cfg, "config_path", "") or "")),
        "config_sha256": digest,
        "project_root": _norm(str(getattr(cfg, "config_workdir", "") or "")),
        "executor_id": fields["executor_id"],
        "scheduler": fields["scheduler"],
        "container_runtime": fields["container_runtime"],
        "partition": fields["partition"],
        "error": error or None,
    }


def reset_workdir_confirmation_for_tests() -> None:
    _CONFIRMED_IDENTITIES.clear()
    _CONFIRMED_CREATE_ROOTS.clear()
    ids = _CALL_IDS.get()
    if ids is not None:
        ids.clear()
    creates = _CALL_CREATES.get()
    if creates is not None:
        creates.clear()


def confirm_workspace_create(cfg: Config) -> str:
    root = str(cfg.runs_root or "").strip()
    if root:
        _create_set().add(root)
    return root


def workspace_create_is_confirmed(cfg: Config) -> bool:
    root = str(cfg.runs_root or "").strip()
    return bool(root) and root in _create_set()


def missing_workdir_request(runs: str, directory_exists: bool | None) -> dict[str, Any]:
    """Ask the user for a path when none is configured or the path is not on the host.

    A configured path that is merely not created yet still needs the user to
    provide or accept it. Callers must not invent a directory.
    """
    if not runs:
        question = (
            "There is no work directory. Ask the user for the absolute path on the execution host. "
            "Do not choose a directory, reuse a path from another machine, or create a directory."
        )
        return {"needs_input": True, "missing": ["workdir"], "question": question}
    if directory_exists is False:
        question = (
            f"Work directory {runs} does not exist on the execution host. Ask the user which absolute path to use. "
            "You may mention this candidate, but do not switch to another directory or create or confirm it before the user answers."
        )
        return {
            "needs_input": True,
            "missing": ["workdir"],
            "candidate": runs,
            "question": question,
        }
    return {}


def plan_workdir(
    cfg: Config,
    *,
    directory_exists: bool | None = None,
    user_named: bool = False,
) -> dict[str, Any]:
    """Resolved execution workspace paths (show the user before any run writes data)."""
    runs = str(cfg.runs_root or "").strip()
    warnings: list[str] = []
    if not runs:
        warnings.append("paths.runs_root is empty — ask the user for an absolute work directory.")
    elif not runs.startswith("/"):
        warnings.append("runs_root is not absolute — ask the user for an absolute path on the execution host.")
    env_runs = os.environ.get("FOOTPRINT_MCP_RUNS_ROOT", "").strip()
    if env_runs:
        warnings.append(
            "FOOTPRINT_MCP_RUNS_ROOT overrides paths.runs_root when the MCP server starts."
        )
    if user_named and directory_exists is False:
        warnings.append(
            f"{runs} is the directory the user named. It is not on the execution host yet. "
            "Show this path in the plan. Creating it is part of the one plan agreement, "
            "with image pulls, environment installation, reference and other downloads, "
            "and job submission. Pass confirm_create_dirs=True from that agreement. "
            "Do not ask separately, and do not substitute another directory."
        )

    needs = bool(runs) and not workdir_is_confirmed(cfg)
    # A path the user already named is the answer. A missing directory is created
    # after confirm_workdir and confirm_create_dirs, not by asking for another path.
    # A portable local default is not a named path and is not a submission choice.
    from .execution_session import open_execution_question, public_execution

    path_request = (
        {} if user_named and runs.startswith("/")
        else missing_workdir_request(runs, directory_exists)
    )
    pending = open_execution_question(cfg)
    if pending:
        missing = list(pending["missing"])
        for item in path_request.get("missing") or []:
            if item not in missing:
                missing.append(item)
        request = {
            "needs_input": True,
            "missing": missing,
            "question": pending["question"],
        }
        if path_request.get("candidate") and "workdir" not in pending["missing"]:
            request["candidate"] = path_request["candidate"]
            request["question"] = path_request["question"]
    else:
        request = path_request
    next_step = (
        request["question"]
        if request
        else (
            "Show workdir.* and workspace.* to the user. After the user provides or accepts the path: "
            "plan_workdir(confirm_workdir=True). "
            "After the user agrees to create directories: confirm_create_dirs=True on plan_workdir, "
            "prepare_run, fetch_benchmark_data, or pull_container_images. "
            "Per-run resume config is saved under runs/units/<out_name>/workspace_snapshot.json on prepare_run."
        )
    )
    return {
        "ok": bool(runs),
        "needs_confirmation": needs,
        "confirmed": workdir_is_confirmed(cfg),
        "workspace_snapshots": {
            "per_run_file": SNAPSHOT_FILENAME,
            "location": f"{runs}/runs/units/<out_name>/{SNAPSHOT_FILENAME}",
            "note": (
                "Written on prepare_run for that out_name only. Not loaded automatically; "
                "use read_workspace_snapshot after MCP restart."
            ),
        },
        "workdir": {
            "runs_root": runs,
            "reference_cache_dir": cfg.reference_cache_dir,
            "benchmark_data_dir": cfg.benchmark_data_dir,
            "drivers_dir": cfg.drivers_dir,
            "pipeline_repo": cfg.pipeline_repo,
            "containers_dir": cfg.execution.containers_dir,
            "config_workdir": getattr(cfg, "config_workdir", "") or str(config_workdir()),
        },
        "workspace": workspace_layout_for_cfg(cfg),
        "execution": public_execution(cfg),
        "env_overrides": {
            "FOOTPRINT_MCP_RUNS_ROOT": env_runs or None,
            "FOOTPRINT_MCP_CONFIG": os.environ.get("FOOTPRINT_MCP_CONFIG") or None,
            "FOOTPRINT_MCP_WORKDIR": os.environ.get("FOOTPRINT_MCP_WORKDIR") or None,
        },
        "warnings": warnings,
        "directory_exists": directory_exists,
        "needs_input": bool(request.get("needs_input")),
        "missing": list(request.get("missing") or []),
        "candidate": request.get("candidate"),
        "question": request.get("question"),
        "authorization": authorization_status(cfg),
        "needs_create_confirmation": (
            asks("workspace_create")
            and workdir_is_confirmed(cfg)
            and not workspace_create_is_confirmed(cfg)
        ),
        "next": next_step,
    }


def workdir_gate(
    cfg: Config,
    *,
    confirm: bool = False,
    skip: bool = False,
    stage: str = "run",
) -> dict[str, Any] | None:
    """Return a blocking response dict when workdir is not confirmed; else None.

    ``skip=True`` does not turn the question off. Only a persisted waiver does.
    """
    if not asks("workdir"):
        return None
    if confirm:
        from .execution_session import open_execution_question

        pending = open_execution_question(cfg)
        if pending:
            plan = plan_workdir(cfg)
            return {
                "ok": False,
                "needs_input": True,
                "missing": list(pending["missing"]),
                "error": pending["question"],
                "question": pending["question"],
                "workdir_plan": plan,
                "next": pending["question"],
            }
        if not str(cfg.runs_root or "").strip():
            plan = plan_workdir(cfg)
            return {
                "ok": False,
                "needs_input": True,
                "missing": ["workdir"],
                "error": "execution workdir is missing; ask the user for an absolute path",
                "question": plan.get("question"),
                "workdir_plan": plan,
                "next": plan.get("next"),
            }
        confirm_workdir(cfg, persist=True)
        if not workdir_is_confirmed(cfg):
            status = authorization_status(cfg)
            plan = plan_workdir(cfg)
            reason = str(
                status.get("error")
                or "workdir authorization was not recorded"
            )
            return {
                "ok": False,
                "needs_confirmation": True,
                "confirmed": False,
                "error": reason,
                "authorization": status,
                "workdir_plan": plan,
                "next": reason,
            }
        return None
    if workdir_is_confirmed(cfg):
        return None
    plan = plan_workdir(cfg)
    return {
        "ok": False,
        "needs_confirmation": True,
        "error": f"execution workdir not confirmed ({stage})",
        "workdir_plan": plan,
        "next": plan.get("next"),
    }


def workspace_create_gate(
    cfg: Config,
    *,
    confirm: bool = False,
    stage: str = "run",
) -> dict[str, Any] | None:
    """Block mkdir under runs_root until the user confirms directory creation."""
    if not asks("workspace_create"):
        return None
    if asks("workdir") and not workdir_is_confirmed(cfg):
        return workdir_gate(cfg, confirm=False, skip=False, stage=stage)
    if confirm:
        confirm_workspace_create(cfg)
        return None
    if workspace_create_is_confirmed(cfg):
        return None
    plan = plan_workdir(cfg)
    return {
        "ok": False,
        "needs_confirmation": True,
        "error": f"save directories not approved for creation ({stage})",
        "workdir_plan": plan,
        "next": plan.get("next"),
    }


def touch_workspace_dirs(
    cfg: Config,
    ex: Any,
    *,
    confirm_create_dirs: bool = False,
    stage: str = "run",
) -> dict[str, Any] | None:
    """Create ``_workspace/*`` after gate; return block dict when creation is not allowed."""
    blocked = workspace_create_gate(cfg, confirm=confirm_create_dirs, stage=stage)
    if blocked:
        return blocked
    layout = workspace_layout_for_cfg(cfg)
    if not layout.get("ok"):
        return {"ok": False, "error": layout.get("error") or "bad workspace layout"}
    res = ensure_workspace_dirs(ex, layout)
    if not res.ok:
        return {"ok": False, "error": (res.stderr or res.stdout or "mkdir failed")}
    return None
