"""Dedicated subdirectories under ``runs_root`` for bootstrap artifacts and logs.

Per-run outputs stay in ``{runs_root}/{out_name}/``. Shared env setup uses
``_setup/``. Container images are pulled only via MCP ``pull_container_images``
(into ``containers/``); no ad-hoc shell scripts are generated under runs_root.
"""

from __future__ import annotations

import shlex
from typing import Any

from .config import Config
from .executor import CommandResult, Executor
from .workspace_roots import (
    REL_BENCHMARK_DATA,
    REL_CONFIG,
    REL_METHODS_DRIVERS,
    REL_METHODS_PIPELINE,
    REL_RESOURCES,
    REL_RUNS_PIPELINE,
    REL_RUNS_UNITS,
    REL_SETUP,
    REL_WORKSPACE,
)

WORKSPACE_REL = REL_WORKSPACE


def workspace_layout(*, runs_root: str, containers_dir: str) -> dict[str, Any]:
    root = str(runs_root or "").strip().rstrip("/")
    if not root:
        return {"ok": False, "error": "runs_root empty"}
    base = f"{root}/{WORKSPACE_REL}"
    containers = str(containers_dir or "").strip() or f"{base}/containers"
    layout = {
        "ok": True,
        "runs_root": root,
        "workspace_root": base,
        "containers": containers.rstrip("/"),
        "apptainer_tmp": f"{base}/apptainer_tmp",
        "apptainer_cache": f"{base}/apptainer_cache",
        "oci_work": f"{base}/oci_work",
        "logs": f"{base}/logs",
        "locks": f"{base}/locks",
        "image_lock_json": f"{base}/locks/image-lock.json",
    }
    layout["roles"] = {
        "config": f"{root}/{REL_CONFIG} — site-generated pipeline config (e.g. config.global.mcp-<timestamp>-<id>.toml)",
        "resources": f"{root}/{REL_RESOURCES} — reference cache (FIMO, genome, motifs, …)",
        "methods_drivers": f"{root}/{REL_METHODS_DRIVERS} — staged drivers/ (sync_drivers)",
        "methods_pipeline": f"{root}/{REL_METHODS_PIPELINE} — staged prep tree (sync_bundled_pipeline)",
        "runs_pipeline": f"{root}/{REL_RUNS_PIPELINE} — HPC benchmark units (pipeline_runs_root)",
        "runs_units": f"{root}/{REL_RUNS_UNITS}/<out_name>/ — prepare_run / downstream jobs",
        "containers": "Apptainer .sif staging (execution.containers_dir); fill via pull_container_images",
        "apptainer_tmp": "APPTAINER_TMPDIR for MCP image pulls",
        "apptainer_cache": "APPTAINER_CACHEDIR for MCP image pulls",
        "oci_work": "Optional OCI/tar intermediates (e.g. dev/pull_mirror_lock.py)",
        "logs": "Optional bootstrap logs; per-image pull progress uses _setup/checkpoints/",
        "locks": "Optional exported image-lock metadata",
        "_setup": f"{root}/{REL_SETUP} — environment setup progress",
        "benchmark_data": f"{root}/{REL_BENCHMARK_DATA} — fetched ENCODE/SRA fixtures",
    }
    layout["pull_images"] = "Use MCP pull_container_images / pull_images_for_caller — not shell scripts."
    return layout


def workspace_layout_for_cfg(cfg: Config) -> dict[str, Any]:
    return workspace_layout(
        runs_root=str(cfg.runs_root or ""),
        containers_dir=str(cfg.execution.containers_dir or ""),
    )


def workspace_dir_paths(layout: dict[str, Any]) -> list[str]:
    keys = (
        "containers",
        "apptainer_tmp",
        "apptainer_cache",
        "oci_work",
        "logs",
        "locks",
    )
    return [str(layout[k]) for k in keys if layout.get(k)]


def apptainer_shell_prefix(layout: dict[str, Any]) -> str:
    tmp = str(layout.get("apptainer_tmp") or "")
    cache = str(layout.get("apptainer_cache") or "")
    if not tmp or not cache:
        return ""
    return (
        f"mkdir -p {shlex.quote(tmp)} {shlex.quote(cache)} && "
        f"export APPTAINER_TMPDIR={shlex.quote(tmp)} "
        f"APPTAINER_CACHEDIR={shlex.quote(cache)}; "
    )


def ensure_workspace_dirs(ex: Executor, layout: dict[str, Any]) -> CommandResult:
    dirs = workspace_dir_paths(layout)
    if not dirs:
        return CommandResult(False, 1, "", "no workspace dirs", "")
    cmd = "mkdir -p " + " ".join(shlex.quote(d) for d in dirs)
    return ex.run(cmd, timeout=120)


