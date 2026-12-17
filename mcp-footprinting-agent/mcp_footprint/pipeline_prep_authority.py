"""Prep backend metadata (parity-by-design; no gap-based delegation)."""

from __future__ import annotations

from typing import Any

from .prep_parity import prep_authority_metadata
from .pipeline_paths import resolve_pipeline_repo

# Legacy opt-in only — external GitLab runner on a staged tree
_LEGACY_BACKENDS = frozenset({"pipeline", "pipeline_gitlab", "gitlab"})


def _pipeline_sample_name(dataset: str, spec: dict[str, Any] | None) -> str:
    if spec and spec.get("pipeline_sample"):
        return str(spec["pipeline_sample"])
    return dataset


def pipeline_delegate_commands(
    cfg,
    *,
    dataset: str,
    spec: dict[str, Any] | None = None,
    tool: str = "hint_benchmark",
    pct: int = 100,
    seed: int = 0,
) -> list[str]:
    """Legacy external-runner commands (``benchmark_prep_backend`` legacy mode only)."""
    from .workspace_roots import DEFAULT_PIPELINE_REPO_STAGED

    repo = resolve_pipeline_repo(cfg) or DEFAULT_PIPELINE_REPO_STAGED
    sample = _pipeline_sample_name(dataset, spec)
    t = tool.replace("-", "_").removesuffix(".py")
    if t.startswith("run_"):
        runner = f"{t}.py"
    elif t.endswith("_benchmark"):
        runner = f"run_{t}.py"
    else:
        runner = f"run_{t}_benchmark.py"
    return [
        f"cd {repo} && python3 runners/{runner} run "
        f"--global-config config.global.mcp.toml "
        f"--samples-dir config.samples.d "
        f"--sample {sample} --down-sampling-pct {int(pct)} --seed {int(seed)} "
        f"--phase all"
    ]


def assess_prep_backend(
    plan: dict[str, Any],
    cfg,
    *,
    spec: dict[str, Any] | None = None,
    downsample_pct: int = 100,
) -> dict[str, Any]:
    """Attach prep backend metadata. Default: MCP drivers ≡ reference prep chain."""
    force = str(getattr(cfg, "benchmark_prep_backend", "") or "parity").strip().lower()
    if force in _LEGACY_BACKENDS:
        dataset = str(plan.get("dataset") or "")
        return {
            "recommended_backend": "legacy_external_runner",
            "legacy": True,
            "prep_authority": prep_authority_metadata(),
            "pipeline_repo": resolve_pipeline_repo(cfg),
            "pipeline_sample": _pipeline_sample_name(dataset, spec),
            "commands": pipeline_delegate_commands(
                cfg, dataset=dataset, spec=spec, pct=downsample_pct,
            ),
            "doc": "docs/legacy_prep.md",
            "note": "Legacy opt-in only; normal runs use MCP drivers per prep_parity_contract.md.",
        }
    meta = prep_authority_metadata()
    return {
        "recommended_backend": "mcp_drivers",
        "prep_authority": meta,
        "doc": meta["doc"],
        "note": (
            "MCP drivers implement the same prep chain as the shipped reference; "
            "maintain drivers via scripts/sync_vendor_pipeline.py when the reference changes."
        ),
    }
