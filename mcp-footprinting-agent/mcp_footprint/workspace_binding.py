"""Per-run workspace config snapshots for manual resume after MCP disconnect.

Each successful ``prepare_run`` writes ``{run_dir}/workspace_snapshot.json``.
Snapshots are **not** shared across tasks and are **not** applied on MCP startup.
To continue after a restart, call ``read_workspace_snapshot`` and set
``FOOTPRINT_MCP_CONFIG`` / related env on the new server process.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .session_record import config_snapshot

SNAPSHOT_SCHEMA = "1.0"
SNAPSHOT_FILENAME = "workspace_snapshot.json"

_ENV_KEYS = (
    "FOOTPRINT_MCP_CONFIG",
    "FOOTPRINT_MCP_RUNS_ROOT",
    "FOOTPRINT_MCP_WORKDIR",
    "FOOTPRINT_MCP_MODE",
    "FOOTPRINT_MCP_SSH_HOST",
    "FOOTPRINT_MCP_SCHEDULER",
    "FOOTPRINT_MCP_CONTAINER_RUNTIME",
)


def _iso_utc(ts: float | None = None) -> str:
    when = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot_path_for_run(run_dir: str) -> str:
    root = str(run_dir or "").strip().rstrip("/")
    return f"{root}/{SNAPSHOT_FILENAME}"


def collect_env_overrides() -> dict[str, str]:
    out: dict[str, str] = {}
    for key in _ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            out[key] = val
    return out


def build_workspace_snapshot(
    cfg: Config,
    *,
    run_dir: str,
    out_name: str | None = None,
    table_a: list[dict[str, str]] | None = None,
    table_b: list[dict[str, str]] | None = None,
    user_inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SNAPSHOT_SCHEMA,
        "saved_at": _iso_utc(),
        "run_dir": str(run_dir or "").strip(),
        "out_name": (out_name or "").strip() or None,
        "site_config_path": getattr(cfg, "config_path", "") or os.environ.get("FOOTPRINT_MCP_CONFIG", ""),
        "env": collect_env_overrides(),
        "config_snapshot": config_snapshot(cfg),
        "table_a": table_a or [],
        "table_b": table_b or [],
        "user_inputs": user_inputs or {},
        "runs_root": cfg.runs_root,
    }


def resume_instructions(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not payload:
        return {"ok": False, "error": "empty snapshot"}
    env = payload.get("env") if isinstance(payload.get("env"), dict) else {}
    site = str(payload.get("site_config_path") or "").strip()
    run_dir = str(payload.get("run_dir") or "").strip()
    return {
        "ok": True,
        "run_dir": run_dir,
        "out_name": payload.get("out_name"),
        "saved_at": payload.get("saved_at"),
        "site_config_path": site,
        "env": env,
        "table_a": payload.get("table_a") or [],
        "table_b": payload.get("table_b") or [],
        "next": (
            "Restart MCP with FOOTPRINT_MCP_CONFIG (and other env keys from env) set to "
            "the saved values. Then plan_workdir(confirm_workdir=True) for this session, "
            f"and continue from submit_job(run_dir={run_dir!r}) or re-prepare if needed. "
            "This snapshot is for this run only — other tasks do not read it."
        ),
    }


def parse_snapshot_body(raw: str) -> dict[str, Any] | None:
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def read_workspace_snapshot_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return parse_snapshot_body(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def read_workspace_snapshot_remote(ex: Any, run_dir: str) -> dict[str, Any] | None:
    host_path = snapshot_path_for_run(run_dir)
    res = ex.read_file(host_path, max_bytes=None)
    if not res.ok:
        return None
    return parse_snapshot_body(res.stdout or "")


def save_workspace_snapshot(
    cfg: Config,
    ex: Any,
    run_dir: str,
    *,
    out_name: str | None = None,
    table_a: list[dict[str, str]] | None = None,
    table_b: list[dict[str, str]] | None = None,
    user_inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = build_workspace_snapshot(
        cfg,
        run_dir=run_dir,
        out_name=out_name,
        table_a=table_a,
        table_b=table_b,
        user_inputs=user_inputs,
    )
    host = snapshot_path_for_run(run_dir)
    body = json.dumps(payload, indent=2, default=str) + "\n"
    if ex is None:
        return {"ok": False, "error": "no executor", "path": host}
    res = ex.write_file(host, body)
    if not res.ok:
        return {
            "ok": False,
            "error": (res.stderr or res.stdout or "workspace_snapshot write failed"),
            "path": host,
        }
    return {"ok": True, "path": host, "saved_at": payload["saved_at"], "resume": resume_instructions(payload)}


# Back-compat alias for tests / imports
build_workspace_binding = build_workspace_snapshot
