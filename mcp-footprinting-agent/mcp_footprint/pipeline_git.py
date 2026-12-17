"""Verify bundled pipeline on the execution host; GitLab is optional upstream."""

from __future__ import annotations

import shlex
from typing import Any

from .pipeline_paths import (
    assess_bundled_on_host,
    bundled_tree_complete,
    resolve_pipeline_repo,
    resolve_pipeline_repo_local,
)

DEFAULT_GITLAB_URL = ""

__all__ = [
    "DEFAULT_GITLAB_URL",
    "resolve_pipeline_git_url",
    "resolve_pipeline_repo",
    "resolve_pipeline_repo_local",
    "verify_pipeline_gitlab",
]


def resolve_pipeline_git_url(cfg) -> str:
    return (getattr(cfg, "pipeline_git_url", "") or "").strip()


def verify_pipeline_gitlab(cfg, ex) -> dict[str, Any]:
    """Check pipeline code on the *execution* host.

    **OK** when ``paths.pipeline_repo`` has bundled marker files (``runners/``,
    ``benchmark_prep_chain.py``, ``config.global.toml``). GitLab ``ls-remote`` is
    reported but **not required** for ``ok`` — keeps MCP self-contained while
    teams can still sync from GitLab when online.
    """
    git_url = resolve_pipeline_git_url(cfg)
    repo = resolve_pipeline_repo(cfg)
    local_bundled = resolve_pipeline_repo_local(cfg)
    out: dict[str, Any] = {
        "ok": False,
        "gitlab_url": git_url,
        "pipeline_repo": repo,
        "bundled_pipeline_local": local_bundled,
        "remote_reachable": False,
        "bundled_complete": False,
    }

    bundled = assess_bundled_on_host(ex, repo)
    out["bundled"] = bundled
    out["bundled_complete"] = bundled["complete"]

    if git_url:
        remote = ex.run(
            f"git ls-remote {shlex.quote(git_url)} HEAD 2>&1 | head -1",
            timeout=120,
            effect=False,
        )
        if remote.ok and remote.stdout.strip():
            out["remote_reachable"] = True
            parts = remote.stdout.strip().split()
            out["remote_head"] = parts[0] if parts else ""
        else:
            out["remote_error"] = (remote.stderr or remote.stdout or "ls-remote failed")
    else:
        out["remote_skipped"] = True

    if bundled["complete"]:
        out["ok"] = True
        stamp = f"{repo}/BUNDLED_SYNC_STAMP.txt"
        if ex.path_exists(stamp):
            r = ex.run(f"head -5 {shlex.quote(stamp)}", timeout=15)
            if r.ok and r.stdout.strip():
                out["bundled_stamp"] = r.stdout.strip()
        if ex.path_exists(f"{repo}/.git"):
            out["checkout_is_git"] = True
            for label, cmd in (
                ("head", f"git -C {shlex.quote(repo)} rev-parse --short HEAD 2>/dev/null"),
                ("branch", f"git -C {shlex.quote(repo)} rev-parse --abbrev-ref HEAD 2>/dev/null"),
            ):
                r = ex.run(cmd, timeout=30)
                if r.ok and r.stdout.strip():
                    out[f"checkout_{label}"] = r.stdout.strip()
        if out.get("remote_reachable"):
            out["next"] = (
                "Bundled pipeline is present on the execution host. GitLab is reachable — "
                "optional: update via scripts/sync_bundled_pipeline.py + sync_bundled_pipeline(), "
                "or your team git pull on a clone."
            )
        else:
            out["next"] = (
                "Bundled pipeline is present; GitLab not reachable (offline OK). "
                "Refresh code from the MCP agent via sync_bundled_pipeline()."
            )
        return out

    if not repo:
        out["next"] = (
            "Set paths.pipeline_repo or run sync_bundled_pipeline() to stage "
            "vendor/benchmark_pipeline on the execution host."
        )
        return out

    missing = [k for k, v in bundled["markers"].items() if not v]
    out["missing_markers"] = missing
    if bundled_tree_complete(local_bundled) and cfg.mode == "ssh":
        out["next"] = (
            f"MCP agent has a bundled tree at {local_bundled} but the execution host "
            f"is missing markers under {repo}. Call sync_bundled_pipeline()."
        )
    elif not bundled_tree_complete(local_bundled):
        out["next"] = (
            "Run scripts/sync_bundled_pipeline.py --apply in the MCP agent repo, then "
            "sync_bundled_pipeline() to the execution host."
        )
    else:
        out["next"] = (
            f"Pipeline checkout incomplete under {repo}. Run sync_bundled_pipeline() or "
            "set paths.pipeline_repo to a full benchmark/pipeline tree."
        )

    if out.get("remote_reachable") and not ex.path_exists(f"{repo}/.git"):
        out["clone_hint"] = f"git clone {git_url} {repo}  # optional; bundled sync preferred"

    return out
