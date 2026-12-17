"""Pipeline and supervisor execution readiness (separate from independent caller gate)."""

from __future__ import annotations

from typing import Any

from .config import Config
from .execution_probe import probe_execution_environment, probe_stale
from .independent_caller import image_host_paths, observe_execution_host
from .pipeline_benchmark_runner import runner_slug_for_caller, should_use_pipeline_runner
from .pipeline_paths import resolve_pipeline_repo
from .registry import get_caller, load_registry


def _path_states(executor: Any, paths: list[str]) -> dict[str, str]:
    raw = observe_execution_host(executor, paths)
    if raw is None:
        return {path: "unprobed" for path in paths}
    return raw


def assess_pipeline_execution(
    cfg: Config,
    executor: Any,
    *,
    caller: str,
    use_pipeline: bool | None,
    bam: str,
    peaks: str,
    genome_confirmed: bool,
    submit_intent: bool = False,
) -> dict[str, Any]:
    """Readiness for explicit pipeline benchmark submission."""
    use_pipe, pipe_reason = should_use_pipeline_runner(
        cfg, caller=caller, use_pipeline=use_pipeline, run_gwas=False,
    )
    gaps: list[str] = []
    plan_ready = bool(use_pipe)
    if not use_pipe:
        gaps.append(
            pipe_reason
            or "pipeline runner not selected; pass use_pipeline=True explicitly"
        )
    slug = runner_slug_for_caller(caller) if use_pipe else None
    repo = resolve_pipeline_repo(cfg) if use_pipe else ""
    entrypoint = ""
    if slug and repo:
        entrypoint = f"{repo.rstrip('/')}/runners/run_{slug}_benchmark.py"
    paths: list[str] = []
    if repo:
        paths.append(repo)
    if entrypoint:
        paths.append(entrypoint)
    if submit_intent:
        if not str(bam or "").strip():
            gaps.append("bam path is required")
        if not str(peaks or "").strip():
            gaps.append("peaks path is required")
    for path in (bam, peaks):
        if path and str(path).startswith("/"):
            paths.append(path)
    states = _path_states(executor, paths)
    for path in paths:
        if states.get(path) != "present":
            gaps.append(f"path is {states.get(path, 'unprobed')} on execution host: {path}")

    image_path_map: dict[str, str] = {}
    drivers_state = "unprobed"
    try:
        reg = load_registry(cfg.registry_path)
        entry = get_caller(reg, caller)
        for name, path in image_host_paths(cfg, entry):
            if name:
                image_path_map[name] = path
        drivers = str(getattr(cfg, "drivers_dir", "") or "").strip()
        if drivers:
            drivers_state = states.get(drivers, "unprobed")
    except Exception as exc:
        gaps.append(f"registry lookup failed: {exc}")

    probe = probe_execution_environment(
        cfg,
        executor,
        image_host_paths=image_path_map,
        drivers_host_state=drivers_state,
    )
    bind_override = getattr(executor, "container_bind_visible", None)
    if bind_override is True:
        container_bind_visible: bool | None = True
    elif bind_override is False:
        container_bind_visible = False
    else:
        container_bind_visible = probe.get("container_bind_visible")

    runtime = (str(getattr(cfg.execution, "container_runtime", "") or "")).strip().lower()
    if runtime not in {"docker", "apptainer"}:
        gaps.append("container runtime is not docker or apptainer")
    elif container_bind_visible is not True:
        gaps.append(
            "container bind visibility was not verified on the execution environment"
        )
    if not genome_confirmed:
        gaps.append("genome confirmation")

    scheduler = str(getattr(cfg.execution, "scheduler", "") or "none").lower()
    if submit_intent and scheduler == "slurm":
        part = str(getattr(getattr(cfg.execution, "slurm", None), "partition", "") or "").strip()
        if not part:
            gaps.append("slurm partition is not configured")

    execution_ready = plan_ready and not gaps
    return {
        "backend": "pipeline",
        "execution_class": "pipeline_benchmark",
        "caller": caller,
        "use_pipeline": use_pipeline,
        "pipeline_repo": repo,
        "runner_slug": slug,
        "runner_entrypoint": entrypoint,
        "plan_ready": plan_ready,
        "execution_ready": execution_ready,
        "execution_completed": False,
        "missing": gaps,
        "execution_probe": probe,
        "container_bind_visible": container_bind_visible,
        "path_states": states,
    }


def assess_supervisor_execution(
    cfg: Config,
    executor: Any,
    manifest: dict[str, Any],
    *,
    genome_confirmed: bool,
    submit_intent: bool = False,
) -> dict[str, Any]:
    """Readiness before the local Autopilot loop starts remote work."""
    gaps: list[str] = []
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    caller = str(manifest.get("caller") or plan.get("caller") or "").strip()
    use_pipeline = manifest.get("use_pipeline")
    phases = list(manifest.get("phases") or [])
    plan_ready = bool(caller) and bool(phases)
    if not plan_ready:
        gaps.append("supervisor manifest is missing caller or phases")
    if use_pipeline is True and "benchmark" in phases:
        pipe = assess_pipeline_execution(
            cfg,
            executor,
            caller=caller,
            use_pipeline=True,
            bam="",
            peaks="",
            genome_confirmed=genome_confirmed,
            submit_intent=submit_intent,
        )
        gaps.extend(pipe.get("missing") or [])
        probe = pipe.get("execution_probe") or {}
    else:
        if use_pipeline is not True and "benchmark" in phases:
            gaps.append(
                "independent benchmark phase requires use_pipeline=False or unset "
                "(supervisor uses independent/MCP path)"
            )
        drivers = str(getattr(cfg, "drivers_dir", "") or "").strip()
        drivers_state = "unprobed"
        if drivers:
            states = _path_states(executor, [drivers])
            drivers_state = states.get(drivers, "unprobed")
            if submit_intent and drivers_state != "present":
                gaps.append(f"drivers_dir is {drivers_state} on execution host")
        runtime = (str(getattr(cfg.execution, "container_runtime", "") or "")).strip().lower()
        image_paths: dict[str, str] = {}
        if runtime == "apptainer":
            from .runs import resolve_image

            try:
                sif, _pull = resolve_image(
                    cfg,
                    {
                        "apptainer": {
                            "sif": "biotools.sif",
                            "pull": "docker://yetifootprint/biotools:latest",
                        }
                    },
                )
            except Exception:
                sif = ""
            if str(sif).endswith(".sif"):
                image_paths["biotools"] = str(sif)
        probe = probe_execution_environment(
            cfg,
            executor,
            image_host_paths=image_paths,
            drivers_host_state=drivers_state,
        )
        bind = probe.get("container_bind_visible")
        override = getattr(executor, "container_bind_visible", None)
        if override is True:
            bind = True
        elif override is False:
            bind = False
        if submit_intent and runtime in {"docker", "apptainer"} and bind is not True:
            gaps.append(
                "container bind visibility was not verified on the execution environment"
            )

    if submit_intent and not genome_confirmed:
        gaps.append("genome confirmation")
    scheduler = str(getattr(cfg.execution, "scheduler", "") or "none").lower()
    if submit_intent and scheduler == "slurm":
        part = str(getattr(getattr(cfg.execution, "slurm", None), "partition", "") or "").strip()
        if not part:
            gaps.append("slurm partition is not configured")

    execution_ready = plan_ready and not gaps
    return {
        "backend": "pipeline" if use_pipeline is True else "local",
        "execution_class": "workflow",
        "caller": caller,
        "use_pipeline": use_pipeline,
        "phases": phases,
        "plan_ready": plan_ready,
        "execution_ready": execution_ready,
        "execution_completed": False,
        "missing": gaps,
        "execution_probe": probe,
    }


def pipeline_submission_block(assessment: dict[str, Any]) -> dict[str, Any] | None:
    if assessment.get("plan_ready") and assessment.get("execution_ready"):
        return None
    error = "; ".join(assessment.get("missing") or []) or "pipeline execution is not ready"
    return {
        "ok": False,
        "submitted": False,
        "executed": False,
        "execution_completed": False,
        "plan_ready": bool(assessment.get("plan_ready")),
        "execution_ready": False,
        "backend": assessment.get("backend") or "pipeline",
        "error": error,
        "missing": list(assessment.get("missing") or []),
        "execution_probe": assessment.get("execution_probe") or {},
        "resume_hint": (
            "Resolve every missing pipeline prerequisite, then "
            "check_run_readiness(probe=True) on the execution host and "
            "re-submit with the same use_pipeline selection."
        ),
    }


def independent_probe_cannot_authorize_pipeline(
    independent_probe: dict[str, Any] | None,
    pipeline_assessment: dict[str, Any],
) -> str | None:
    """Cross-mode guard: independent caller probe must not bless pipeline submit."""
    if not isinstance(independent_probe, dict):
        return None
    pipe_probe = pipeline_assessment.get("execution_probe")
    if not isinstance(pipe_probe, dict):
        return None
    if independent_probe.get("fingerprint") == pipe_probe.get("fingerprint"):
        if independent_probe.get("container_bind_visible") is True and pipe_probe.get("container_bind_visible") is not True:
            return (
                "independent caller bind evidence cannot authorize pipeline execution; "
                "re-probe with pipeline context"
            )
    return None


def stored_probe_stale_for_cfg(stored: dict[str, Any] | None, cfg: Config) -> bool:
    return probe_stale(stored, cfg)