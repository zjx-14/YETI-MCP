"""Bundled benchmark/pipeline paths (GitLab optional)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import REPO_ROOT

BUNDLED_PIPELINE_REL = Path("vendor") / "benchmark_pipeline"
BUNDLED_PIPELINE_LOCAL = (REPO_ROOT / BUNDLED_PIPELINE_REL).resolve()

# In-container mount for the full benchmark/pipeline checkout (all callers).
PIPELINE_CONTAINER_ROOT = "/benchmark_pipeline"

# Minimal files that prove the bundled tree is runnable for prep delegation.
BUNDLED_MARKERS: tuple[str, ...] = (
    "runners/run_hint_benchmark.py",
    "pipelines/benchmark_prep_chain.py",
    "config.global.toml",
)

# Same tree benchmark AccessAtacPipeline binds over /access_atac/vendor in the SIF.
ACCESS_ATAC_VENDOR_REL = Path("pipelines") / "access_atac" / "vendor"
ACCESS_ATAC_VENDOR_MARKERS: tuple[str, ...] = (
    "preprocessing/bam_to_bw_access.py",
    "footprinting/get_footprints.py",
    "footprinting/estimate_footprint_score.py",
)


def bundled_pipeline_local() -> Path:
    return BUNDLED_PIPELINE_LOCAL


def marker_paths(root: str | Path) -> list[Path]:
    base = Path(root)
    return [base / rel for rel in BUNDLED_MARKERS]


def bundled_tree_complete(root: str | Path) -> bool:
    return all(p.is_file() for p in marker_paths(root))


def resolve_pipeline_repo(cfg) -> str:
    """Execution-host pipeline root: explicit config, else staged default."""
    explicit = (getattr(cfg, "pipeline_repo", "") or "").strip()
    if explicit:
        return explicit
    staged = (getattr(cfg, "pipeline_repo_staged", "") or "").strip()
    return staged


def resolve_pipeline_repo_local(cfg) -> str:
    """Bundled copy inside the MCP agent git tree (sync source for SSH)."""
    override = (getattr(cfg, "bundled_pipeline_local", "") or "").strip()
    if override:
        return override
    return str(bundled_pipeline_local())


def resolve_access_atac_vendor_dir(cfg) -> str:
    """Host path to the MCP-owned ACCESS-ATAC vendor tree, not a pipeline checkout."""
    drivers = str(getattr(cfg, "drivers_dir", "") or "").strip()
    base = Path(drivers) if drivers else (REPO_ROOT / "drivers")
    return str(base / "access_atac" / "vendor")


def pipeline_repo_bind_spec(cfg) -> str | None:
    """Apptainer/Docker bind: host pipeline checkout -> PIPELINE_CONTAINER_ROOT."""
    repo = resolve_pipeline_repo(cfg).strip()
    if not repo:
        return None
    return f"{repo}:{PIPELINE_CONTAINER_ROOT}:ro"


def assess_bundled_on_host(ex, repo: str) -> dict[str, Any]:
    markers = {rel: ex.path_exists(str(Path(repo) / rel)) for rel in BUNDLED_MARKERS}
    complete = all(markers.values())
    return {"repo": repo, "markers": markers, "complete": complete}
