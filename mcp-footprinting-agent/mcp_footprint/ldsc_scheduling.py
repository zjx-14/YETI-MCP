"""LDSC Slurm / batch scheduling helpers (MCP agent)."""

from __future__ import annotations

from pathlib import Path

from .config import Config


def default_munged_root(cfg: Config) -> Path:
    """Trait-level munged sumstats shared across footprint×trait jobs."""
    root = (cfg.runs_root or "./runs").strip()
    return Path(root).resolve() / "gwas_s25" / "munged_ldsc"


def ldsc_munged_root_param(cfg: Config) -> str:
    return str(default_munged_root(cfg))
