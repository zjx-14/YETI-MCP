"""Confirm what the user wants before any environment setup or download.

Each tool call uses the ``request_plan`` passed on that call. The server does
not keep a plan, and it does not write one for a later call to pick up.
"""

from __future__ import annotations

import json
from contextvars import ContextVar, Token
from typing import Any

from .omitted_inputs import apply_omitted_plan_defaults
from .registry import normalize_assay

INPUT_MODES = ("call_with_registry", "evaluate_external_only")
DATA_SOURCES = ("user_paths", "encode_search", "sra_search", "benchmark_template")
GOALS = (
    "footprint_only",
    "footprint_motif",
    "footprint_evaluate",
    "gwas_ldsc",
    "gwas_gchromvar",
    "gwas_full",
)
GENOMES = ("hg38", "hg19", "mm39", "mm10", "GRCm39", "GRCh37", "GRCm38")

_GOAL_STAGES: dict[str, tuple[str, ...]] = {
    "footprint_only": ("caller",),
    "footprint_motif": ("caller", "motif"),
    "footprint_evaluate": ("caller", "motif", "evaluate"),
    "gwas_ldsc": ("caller", "motif", "ldsc"),
    "gwas_gchromvar": ("caller", "motif", "finemapping", "gchromvar"),
    "gwas_full": ("caller", "motif", "finemapping", "ldsc", "gchromvar"),
}

_STAGE_GROUP = {
    "motif_import": "motif",
    "footprint_consensus": "motif",
    "unannotated_consensus": "motif",
}

_CALL_PLAN: ContextVar[dict[str, Any] | None] = ContextVar("yeti_call_plan", default=None)


def reset_request_plan_for_tests() -> None:
    _CALL_PLAN.set(None)


def confirm_open_plan_for_tests() -> None:
    """Unit tests are not a questionnaire conversation. Allow every setup tool."""
    _CALL_PLAN.set({"open": True, "confirmed": True})


def bind_call_plan(plan: dict[str, Any] | None) -> Token[dict[str, Any] | None]:
    """Install this call's plan, then let the caller reset to the previous one.

    A missing plan keeps whatever this thread already bound, such as an
    autopilot worker's frozen plan. Resetting the token drops changes made
    during the call, including a plan injected on this same thread.
    """
    if isinstance(plan, dict):
        return _CALL_PLAN.set(dict(plan))
    current = _CALL_PLAN.get()
    return _CALL_PLAN.set(None if current is None else dict(current))


def reset_call_plan(token: Token[dict[str, Any] | None]) -> None:
    _CALL_PLAN.reset(token)


def current_request_plan() -> dict[str, Any] | None:
    plan = _CALL_PLAN.get()
    return None if plan is None else dict(plan)


def _visible_plan(plan: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if isinstance(plan, dict):
        return plan
    return _CALL_PLAN.get()


def retarget_setup_steps() -> dict[str, Any] | None:
    """Rebuild setup steps after the execution host or container runtime changes."""
    plan = _CALL_PLAN.get()
    if not isinstance(plan, dict):
        return None
    stages = [str(item) for item in (plan.get("stages") or [])]
    raw_inputs = plan.get("user_inputs")
    steps = _setup_steps(
        input_mode=str(plan.get("input_mode") or ""),
        data_source=str(plan.get("data_source") or ""),
        caller=plan.get("caller"),
        stages=stages,
        assay=plan.get("assay"),
        genome=plan.get("genome"),
        user_inputs=raw_inputs if isinstance(raw_inputs, dict) else None,
    )
    updated = {
        **plan,
        "setup_steps": steps,
        "setup_tools": [step["tool"] for step in steps],
    }
    estimates = _step_estimates(updated)
    resolved = list(estimates.pop("resolved_setup_steps", steps))
    updated["setup_steps"] = resolved
    updated["setup_tools"] = [step["tool"] for step in resolved]
    updated["step_estimates"] = estimates
    _CALL_PLAN.set(updated)
    return dict(updated)


def stamp_user_inputs(**fields: Any) -> dict[str, Any] | None:
    """Update inputs on this call's plan. Does not create a plan or a ledger."""
    plan = _CALL_PLAN.get()
    if plan is None:
        return None
    inputs = dict(plan.get("user_inputs") or {})
    paths = dict(inputs.get("paths") or {})
    sources = dict(inputs.get("sources") or {})
    extra_paths = fields.pop("paths", None)
    extra_sources = fields.pop("sources", None)
    if isinstance(extra_paths, dict):
        for key, value in extra_paths.items():
            if value in (None, ""):
                continue
            paths[str(key)] = str(value)
            sources.setdefault(f"paths.{key}", "user_provided")
    if isinstance(extra_sources, dict):
        sources.update(extra_sources)
    inputs.update(fields)
    inputs["paths"] = paths
    inputs["sources"] = sources
    _CALL_PLAN.set({**plan, "user_inputs": inputs})
    return dict(inputs)


def autopilot_plan_path(runs_root: str, task_id: str | None = None) -> str:
    """Confirmed plan path. A bound task does not use the shared historical file."""
    from .task_continuation import confirmed_plan_path

    return confirmed_plan_path(runs_root, task_id)


def persist_confirmed_plan(runs_root: str, plan: dict[str, Any], task_id: str | None = None) -> str | None:
    """Write confirmed plan onto the execution host so a new process can read it.

    When a task id is bound, the write goes to that task's file only.
    """
    from .task_continuation import bound_task_id

    chosen = task_id if task_id is not None else bound_task_id()
    path = autopilot_plan_path(runs_root, chosen) if chosen else autopilot_plan_path(runs_root)
    if not path:
        return None
    from .runtime_guard import checkpoint_execution
    checkpoint_execution("request_plan")
    stored = {**plan, "confirmed": True}
    if chosen:
        stored["task_id"] = chosen
    body = json.dumps(stored, indent=2) + "\n"
    try:
        from .config import load_config
        from .executor import Executor

        cfg = load_config()
        if str(cfg.runs_root or "").rstrip("/") == str(runs_root or "").rstrip("/"):
            ex = Executor(cfg.execution)
            parent = path.rsplit("/", 1)[0]
            ex.mkdirs(parent)
            written = ex.write_file(path, body)
            if written.ok:
                return path
    except Exception:
        pass
    from pathlib import Path

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(body, encoding="utf-8")
    return path


def inject_plan_for_autopilot(plan: dict[str, Any], *, open_plan: bool = False) -> None:
    """Let this worker thread see a frozen plan. Other calls do not."""
    _CALL_PLAN.set({**plan, "confirmed": True, "open": bool(open_plan)})


def _positive_count(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _stated_count(*candidates: Any) -> float | None:
    """First positive count. An explicit user value is listed before a demo default."""
    for value in candidates:
        number = _positive_count(value)
        if number is not None:
            return number
    return None


def _chroms_from_snap(snap: dict[str, Any]) -> str:
    """Chromosomes this plan will actually subset, if it already says so."""
    chroms = str(snap.get("chroms") or "").strip()
    if chroms:
        return chroms
    region = str(snap.get("region") or "").strip()
    if region and region.lower() not in {"all", "genome", "whole"}:
        head = region.split(":", 1)[0].strip()
        if head:
            return head
    ordered: list[str] = []
    for key in ("train_chroms", "test_chroms"):
        for part in str(snap.get(key) or "").replace(";", ",").split(","):
            token = part.strip()
            if token and token not in ordered:
                ordered.append(token)
    return ",".join(ordered)


def _n_tfs_from_snap(snap: dict[str, Any]) -> float | None:
    direct = _positive_count(snap.get("n_tfs"))
    if direct:
        return direct
    motifs = snap.get("motifs")
    if isinstance(motifs, (list, tuple)) and motifs:
        return float(len(motifs))
    return _positive_count(snap.get("max_motifs"))


def _demo_for_plan(plan: dict[str, Any], snap: dict[str, Any]) -> dict[str, Any] | None:
    """Demo workload when this plan is the scenario just selected.

    An explicit chromosome range on the plan wins. A different assay, genome,
    or data source keeps the ordinary full-scope estimate.
    """
    from .demo_packages import active_demo_compute
    from .registry import normalize_assay

    demo = active_demo_compute()
    if not demo:
        return None
    if str(plan.get("data_source") or "user_paths") != "user_paths":
        return None
    if normalize_assay(str(plan.get("assay") or "")) != normalize_assay(str(demo.get("assay") or "")):
        return None
    if str(plan.get("genome") or "") != str(demo.get("genome") or ""):
        return None
    explicit = str(snap.get("chroms") or "").strip()
    if explicit and explicit != str(demo.get("chroms") or ""):
        return None
    return demo


def estimation_context_for_plan(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Identity of the inputs that make a saved step estimate current."""
    body = plan if isinstance(plan, dict) else {}
    snap = body.get("user_inputs") if isinstance(body.get("user_inputs"), dict) else {}
    execution = body.get("execution") if isinstance(body.get("execution"), dict) else {}
    from .step_eta import _current_executor_id

    def _num(key: str):
        value = snap.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if float(value) > 0 else None

    return {
        "caller": str(body.get("caller") or ""),
        "assay": str(body.get("assay") or ""),
        "n_reads": _num("n_reads"),
        "n_fragments": _num("n_fragments"),
        "n_barcodes": _num("n_barcodes"),
        "n_cut_sites": _num("n_cut_sites"),
        "executor_id": str(execution.get("executor_id") or snap.get("executor_id") or _current_executor_id()),
        "environment": str(execution.get("container_runtime") or snap.get("runtime") or ""),
        "container_runtime": str(execution.get("container_runtime") or snap.get("container_runtime") or ""),
        "image": str(execution.get("image") or snap.get("image") or ""),
        "caller_version": str(execution.get("caller_version") or snap.get("caller_version") or ""),
        "cpus": execution.get("cpus") if execution.get("cpus") not in (None, "") else snap.get("cpus"),
    }


def reconcile_step_estimates(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Recompute step estimates when the caller, scale, or executor changed.

    A confirmed plan keeps the table the user signed. Progress and later
    steps read that table instead of pricing the work again.
    """
    if not isinstance(plan, dict):
        return {}
    stored = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    locked = stored.get("locked_steps") if isinstance(stored, dict) else None
    if plan.get("confirmed") and isinstance(locked, list) and locked:
        return plan
    # A snapshot with no stored context is already the locked estimate.
    if not isinstance(stored.get("estimation_context"), dict):
        return plan
    if stored.get("estimation_context") == estimation_context_for_plan(plan):
        return plan
    fresh = _step_estimates(plan)
    plan["step_estimates"] = fresh
    return plan


# Downloads and host preparation. Calling, submit, and the work directory stay
# run steps. A tool leaves this set only when every one of its rows is already
# on disk.
_DOWNLOAD_PREP_TOOLS = frozenset({
    "install_remote_apptainer",
    "prepare_demo",
    "sync_drivers",
    "fetch_benchmark_data",
    "search_then_download",
    "ensure_references",
    "ensure_hint_rgtdata",
    "bootstrap_scprinter_offline_cache",
    "ensure_scprinter_cache",
    "build_peakseq_mapdir",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "plan_fimo_cache_staging",
    "stage_benchmark_fimo_cache",
    "plan_evaluate_ground_truth",
    "stage_benchmark_reference_set",
    "import_evaluate_reference_set_cache",
    "plan_chip_union_staging",
    "stage_benchmark_chip_unions",
    "import_chip_union_beds",
    "pull_container_images",
})


def _prep_tool_name(row: dict[str, Any]) -> str:
    tool = str(row.get("tool") or "")
    if tool:
        return tool
    ident = str(row.get("id") or "")
    if ":" in ident:
        return ident.split(":", 1)[0]
    return ident


def _already_present(row: dict[str, Any]) -> bool:
    from .plan_majors import _already_present as present

    return present(row)


def _drop_present_downloads(
    forecast: dict[str, Any],
    setup: list[dict[str, Any]],
    *,
    workdir_confirmed: bool = False,
) -> dict[str, Any]:
    """Keep the plan list to steps that will run.

    Environment setup and preprocessing stay two different majors. A step
    that is already finished or will be skipped is left off both.
    """
    from .plan_majors import major_id, omit_from_plan

    locked = forecast.get("locked_steps")
    rows = [row for row in locked if isinstance(row, dict)] if isinstance(locked, list) else []
    items: list[dict[str, Any]] = []
    tools_seen: set[str] = set()
    runnable_tools: set[str] = set()
    kept_locked: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for row in rows:
        tool = _prep_tool_name(row)
        if tool:
            tools_seen.add(tool)
        if omit_from_plan(row, drop_finished=True):
            state = str(row.get("state") or "").lower()
            if _already_present(row) or state in {"done", "complete", "ok", "finished"}:
                completed.append({
                    "id": str(row.get("id") or tool),
                    "name": str(row.get("name") or tool),
                    "tool": tool,
                    "state": "done",
                    "note": str(row.get("note") or "already complete; not part of the remaining run"),
                })
            continue
        if workdir_confirmed and tool == "plan_workdir":
            continue
        if tool:
            runnable_tools.add(tool)
        row = dict(row)
        row["major"] = major_id(row)
        kept_locked.append(row)
        if tool in _DOWNLOAD_PREP_TOOLS:
            items.append({
                "id": str(row.get("id") or tool),
                "name": str(row.get("name") or tool),
                "tool": tool,
                "major": row["major"],
                "status": "needed",
                "enters_run": True,
                "note": str(row.get("note") or ""),
            })
    kept: list[dict[str, Any]] = []
    for step in setup:
        if not isinstance(step, dict):
            continue
        tool = str(step.get("tool") or "")
        if workdir_confirmed and tool == "plan_workdir":
            continue
        if tool in tools_seen and tool not in runnable_tools:
            continue
        copied = dict(step)
        copied["major"] = major_id({"tool": tool, "id": tool})
        kept.append(copied)
    if not any(str(step.get("tool") or "") in _DOWNLOAD_PREP_TOOLS for step in kept):
        kept = [step for step in kept if step.get("tool") != "run_setup_environment"]
    forecast["resolved_setup_steps"] = kept
    forecast["locked_steps"] = kept_locked
    forecast["completed_steps"] = completed
    completed_lines = ["| Item | State |", "| --- | --- |"]
    if completed:
        for item in completed:
            completed_lines.append(f"| {item['name']} | already complete |")
    else:
        completed_lines.append("| (none) | nothing already complete |")
    forecast["completed_markdown_table"] = "\n".join(completed_lines)
    lines = [
        "| Item | Status | Run step |",
        "| --- | --- | --- |",
    ]
    if items:
        for item in items:
            lines.append(
                f"| {item['name']} | {item['status']} | {'yes' if item['enters_run'] else 'no'} |"
            )
    else:
        lines.append("| (none) | nothing left to download or prepare | no |")
    needed = [item["name"] for item in items if item["enters_run"]]
    present = [item["name"] for item in items if not item["enters_run"]]
    forecast["downloads_and_prep"] = {
        "rows": items,
        "needed": needed,
        "already_present": present,
        "markdown_table": "\n".join(lines),
    }
    return forecast


def _step_estimates(
    plan: dict[str, Any],
    *,
    env: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Wall time for each step the user is about to accept or reject.

    The numbers follow the work this plan will run: chromosomes, library
    count, and library size when those are already known. TF count scales
    motif and a motif-informed caller, not a motif-agnostic caller. A selected
    demo fills only the fields the plan itself left empty, and its package
    sizes replace the full-genome archives.
    """
    from .job_health import _plan_for
    from .step_eta import forecast_steps, launch_context

    raw = plan.get("user_inputs")
    snap = dict(raw) if isinstance(raw, dict) else {}
    stated_chroms = _chroms_from_snap(snap)
    if stated_chroms:
        snap["chroms"] = stated_chroms
    stated_tfs = _n_tfs_from_snap(snap)
    if stated_tfs:
        snap["n_tfs"] = stated_tfs
    demo = _demo_for_plan(plan, snap)
    table = None
    if demo:
        if not str(snap.get("chroms") or "").strip():
            snap["chroms"] = demo.get("chroms")
        if snap.get("n_tfs") in (None, ""):
            snap["n_tfs"] = demo.get("n_tfs")
        if snap.get("n_libraries") in (None, "") and demo.get("n_libraries"):
            snap["n_libraries"] = demo.get("n_libraries")
        for key in ("n_reads", "n_fragments", "n_barcodes"):
            if snap.get(key) in (None, "") and demo.get(key):
                snap[key] = demo.get(key)
        if not snap.get("cell_line") and demo.get("cell_line"):
            snap["cell_line"] = demo.get("cell_line")
        downloads = demo.get("downloads") if isinstance(demo.get("downloads"), list) else []
        from .step_eta import load_step_table

        table = dict(load_step_table())
        table["download_bytes"] = {
            str(row.get("tool")): int(row.get("bytes") or 0)
            for row in downloads
            if row.get("tool") and not row.get("id")
        }
        table["download_notes"] = {
            str(row.get("tool")): str(row.get("note") or "")
            for row in downloads
            if row.get("tool") and not row.get("id")
        }
        table["download_items"] = [
            row for row in downloads if row.get("id")
        ]
    image_keys: list[str] = []
    try:
        from .step_eta import plan_image_keys

        image_keys = plan_image_keys(plan.get("caller"))
    except Exception:
        image_keys = []
    chroms = snap.get("chroms")
    runtime = snap.get("runtime")
    resources = snap.get("resources") if isinstance(snap.get("resources"), dict) else {}
    raw_cpus = resources.get("cpus")
    cpus = int(raw_cpus) if isinstance(raw_cpus, (int, float)) and int(raw_cpus) > 0 else None
    raw_libraries = snap.get("n_libraries")
    n_libraries = (
        float(raw_libraries)
        if isinstance(raw_libraries, (int, float)) and float(raw_libraries) > 0
        else None
    )
    launch = launch_context(
        scheduler=str(runtime) if runtime else None,
        chroms=str(chroms) if chroms else None,
        genome=plan.get("genome"),
        cpus=cpus,
    )
    steps = _plan_for(plan.get("caller"), list(plan.get("stages") or []))
    phenotypes = snap.get("phenotype_data")
    n_traits = len(phenotypes) if isinstance(phenotypes, list) and phenotypes else None
    assume = bool(snap.get("assume_reconfigure"))
    setup = [step for step in (plan.get("setup_steps") or []) if isinstance(step, dict)]
    judged = env if isinstance(env, dict) else None
    if (
        judged is None
        and not assume
        and _container_runtime() == "apptainer"
        and any(step.get("tool") == "plan_setup_environment" for step in setup)
    ):
        import os

        if not os.environ.get("PYTEST_CURRENT_TEST"):
            from .step_eta import probe_environment

            judged = probe_environment()
    setup = resolve_setup_steps(setup, assume_reconfigure=assume, env=judged)
    try:
        forecast = forecast_steps(
            caller=plan.get("caller"),
            assay=plan.get("assay"),
            depth=str(snap.get("depth")) if snap.get("depth") else None,
            n_reads=_positive_count(snap.get("n_reads")),
            n_fragments=_positive_count(snap.get("n_fragments")),
            n_barcodes=_positive_count(snap.get("n_barcodes")),
            n_cut_sites=_positive_count(snap.get("n_cut_sites")),
            plan=steps,
            launch=launch,
            setup_steps=setup,
            n_groups=snap.get("n_tfs"),
            n_traits=n_traits,
            n_libraries=n_libraries,
            cell_line=str(snap.get("cell_line")) if snap.get("cell_line") else None,
            sample=str(snap.get("sample")) if snap.get("sample") else None,
            assume_reconfigure=assume,
            table=table,
            image_keys=image_keys or None,
            environment=judged,
        )
        forecast["resolved_setup_steps"] = setup
        forecast["image_keys"] = list(image_keys)
        forecast["estimation_context"] = estimation_context_for_plan(plan)
        forecast["workload"] = {
            "source": "demo" if demo else "plan",
            "scenario": demo.get("scenario") if demo else None,
            "chroms": snap.get("chroms") or None,
            "n_tfs": snap.get("n_tfs"),
            "n_libraries": n_libraries,
        }
        prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else None
        return _drop_present_downloads(
            _include_preparation_estimates(forecast, prepared),
            setup,
            workdir_confirmed=bool(snap.get("workdir_confirmed") or plan.get("workdir_confirmed")),
        )
    except Exception as exc:
        return {
            "available": False,
            "steps": [],
            "text": f"step times could not be computed: {exc}",
        }


def _stages(goal: str, input_mode: str, metrics_axis: str | None) -> list[str]:
    stages = [s for s in _GOAL_STAGES[goal] if not (input_mode == "evaluate_external_only" and s == "caller")]
    axis = (metrics_axis or "").strip().lower()
    if axis in {"mpbs_peak", "both", "mpbs"} and "mpbs_peak" not in stages:
        stages.append("mpbs_peak")
    return stages


def _container_runtime() -> str:
    try:
        from .config import load_config

        return str(load_config().execution.container_runtime or "").strip().lower()
    except Exception:
        return ""


_INSTALL_STEP = {
    "tool": "install_remote_apptainer",
    "reason": (
        "the execution host has no Apptainer; install under ~/.local/apptainer/<version>, "
        "not the workdir"
    ),
}


def _without_install(steps: list[dict[str, str]]) -> list[dict[str, str]]:
    return [step for step in steps if step.get("tool") != "install_remote_apptainer"]


def resolve_setup_steps(
    steps: list[dict[str, str]],
    *,
    assume_reconfigure: bool = False,
    env: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Keep steps this request needs. Omit a step only after it is judged unnecessary.

    Apptainer install is listed when a reconfigure or a probe says the binary
    is missing. A probe that finds the binary leaves that step off the plan.
    Until there is a judgment, the plan lists the probe and not the install.
    A file that is already present is left off the plan list later.
    """
    steps = _without_install(steps)
    if _container_runtime() != "apptainer":
        return steps
    if not any(step.get("tool") == "plan_setup_environment" for step in steps):
        return steps
    needed = False
    if assume_reconfigure:
        needed = True
    elif isinstance(env, dict) and env.get("ok"):
        needed = not bool(env.get("apptainer"))
    if not needed:
        return steps
    out: list[dict[str, str]] = []
    for step in steps:
        out.append(step)
        if step.get("tool") == "plan_setup_environment":
            out.append(dict(_INSTALL_STEP))
    return out


def apply_apptainer_judgment(
    *,
    present: bool,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Refresh a plan after the Apptainer probe. Does not store a new plan."""
    current = plan if isinstance(plan, dict) else _CALL_PLAN.get()
    if not isinstance(current, dict):
        return None
    raw = current.get("user_inputs")
    assume = bool(raw.get("assume_reconfigure")) if isinstance(raw, dict) else False
    env = {"ok": True, "apptainer": bool(present)}
    steps = resolve_setup_steps(
        [step for step in (current.get("setup_steps") or []) if isinstance(step, dict)],
        assume_reconfigure=assume,
        env=env,
    )
    tools = [step["tool"] for step in steps]
    if tools == list(current.get("setup_tools") or []):
        return dict(current)
    updated = {**current, "setup_steps": steps, "setup_tools": tools}
    estimates = _step_estimates(updated, env=env)
    resolved = list(estimates.pop("resolved_setup_steps", steps))
    updated["setup_steps"] = resolved
    updated["setup_tools"] = [step["tool"] for step in resolved]
    updated["step_estimates"] = estimates
    if plan is None and _CALL_PLAN.get() is not None:
        _CALL_PLAN.set(updated)
    return dict(updated)


def _motif_uses_fimo(caller: str | None) -> bool:
    """True when the downstream motif stage scans FIMO.

    This is not the calling input. TOBIAS, PIQ, and CENTIPEDE call from a
    motif database. BinDNase and msCentipede call from FIMO intervals.
    """
    from .runs import motif_stage_for_caller

    return motif_stage_for_caller(caller or "") == "motif"


def _calling_motif_requirement(caller: str | None) -> str | None:
    from .runs import calling_motif_requirement

    return calling_motif_requirement(caller or "")


def _shipped_fimo_scan(
    assay: str | None,
    genome: str | None,
    data_source: str,
    user_inputs: dict[str, Any] | None,
) -> bool:
    """A matching demo that already shipped the chr19 scan does not scan again."""
    demo = _demo_for_plan(
        {"assay": assay, "genome": genome, "data_source": data_source},
        user_inputs or {},
    )
    packages = demo.get("packages") if isinstance(demo, dict) else None
    return isinstance(packages, list) and "fimo_chr19" in packages


def _setup_steps(
    *,
    input_mode: str,
    data_source: str,
    caller: str | None,
    stages: list[str],
    assay: str | None = None,
    genome: str | None = None,
    user_inputs: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    if caller:
        from .method_identity import canonical_method_id

        caller = canonical_method_id(str(caller).strip()) or str(caller).strip()
    runtime = _container_runtime()
    needs_containers = any(
        s in stages
        for s in ("caller", "motif", "evaluate", "mpbs_peak", "ldsc", "gchromvar")
    )
    demo = _demo_for_plan(
        {"assay": assay, "genome": genome, "data_source": data_source},
        user_inputs or {},
    )
    if demo and demo.get("scenario"):
        packages = "、".join(str(name) for name in (demo.get("packages") or []))
        steps.append({
            "tool": "prepare_demo",
            "reason": f"this scenario is demo {demo['scenario']}; install {packages} in the original order",
        })
    steps.append({
        "tool": "plan_workdir",
        "reason": "confirm runs_root. If the directory is missing, ask the user for an absolute path; do not choose or create one",
    })
    # Single Agent-facing environment-planning MCP tool. Runtime probe
    # (Apptainer/Docker) runs inside plan_setup_environment / the orchestrator.
    setup_reason = "list the environment items to configure (images, references, drivers) for the user to confirm"
    if runtime == "docker":
        setup_reason = (
            "probe Docker and list environment items (images, references, drivers) for the user to confirm"
        )
    elif runtime == "apptainer":
        setup_reason = (
            "probe Apptainer on the execution host and list environment items "
            "(install under $HOME/.local, not runs_root) for the user to confirm"
        )
    steps.append({
        "tool": "plan_setup_environment",
        "kind": "mcp",
        "reason": setup_reason,
    })
    steps.append({
        "tool": "run_setup_environment",
        "reason": "pull images, download references, and sync drivers as planned, and write setup progress",
    })
    if data_source == "benchmark_template":
        steps.append({
            "tool": "fetch_benchmark_data",
            "reason": "the plan chose a benchmark example; download only that example",
        })
    elif data_source in {"encode_search", "sra_search"}:
        steps.append({
            "tool": "search_then_download",
            "reason": "search and let the user pick a sample, then download that one; do not download the whole benchmark first",
        })

    if "caller" in stages and caller:
        steps.append({
            "tool": "check_run_readiness",
            "reason": f"check which references {caller} still needs, and fill only this path",
        })
        motif_need = _calling_motif_requirement(caller)
        reference_reason = "fill the hosted files this path is missing, such as the genome and blacklist"
        if motif_need in {"motif_database", "motif_database_scan"}:
            reference_reason = (
                "fill the hosted files this call needs, including the motif database, genome, and blacklist"
            )
        steps.append({
            "tool": "ensure_references",
            "reason": reference_reason,
        })
        if caller == "HINT":
            steps.append({"tool": "ensure_hint_rgtdata", "reason": "RGT-HINT needs rgtdata"})
        if caller.startswith("scPrinter"):
            steps.append({
                "tool": "bootstrap_scprinter_offline_cache",
                "reason": "this caller needs the scPrinter cache; an empty cache is cold-started",
            })
            steps.append({
                "tool": "ensure_scprinter_cache",
                "reason": "this caller needs the six core cache files",
            })
        if caller == "DNase2TF":
            steps.append({"tool": "build_peakseq_mapdir", "reason": "DNase2TF needs the PeakSeq reference"})
        if motif_need == "fimo_intervals" and not _shipped_fimo_scan(
            assay, genome, data_source, user_inputs,
        ):
            steps.append({
                "tool": "ensure_fimo",
                "reason": "this call reads FIMO intervals; an existing fimo.tsv is reused",
            })
            if data_source == "benchmark_template":
                steps.append({
                    "tool": "plan_fimo_cache_staging",
                    "reason": "for a benchmark template, see which FIMO intervals this call is missing",
                })
                steps.append({
                    "tool": "stage_benchmark_fimo_cache",
                    "reason": "after the user confirms, download the FIMO intervals this call uses",
                })
        if motif_need == "motif_database":
            prepare_reason = "call using the motif database; the footprint BED carries those labels"
        elif motif_need == "motif_database_scan":
            prepare_reason = "call scans motif sites from the motif database; the footprint BED carries those labels"
        elif motif_need == "fimo_intervals":
            prepare_reason = "call reads the FIMO intervals; the footprint BED carries those labels"
        else:
            prepare_reason = "prepare calling after the environment and data are ready"
        steps.append({"tool": "prepare_run", "reason": prepare_reason})

    # A listed tool is one this request needs. A step judged unnecessary is
    # omitted. A file already on disk is left off the plan list.
    # A native-label call already required its motif database or FIMO intervals.
    # When this goal includes motif annotation, the later step only writes the
    # annotation table from labels that call produced.
    # The benchmark FIMO cache and reference-set downloads run only for a
    # benchmark template. A demo that already shipped the scan does not scan again.
    native_annotations = bool(caller) and "motif" in stages and not _motif_uses_fimo(caller)
    fimo_stage = (
        ("motif" in stages or "evaluate" in stages or "mpbs_peak" in stages)
        and _motif_uses_fimo(caller)
        and not _shipped_fimo_scan(assay, genome, data_source, user_inputs)
    )
    catalog = data_source == "benchmark_template"
    if fimo_stage:
        steps.append({"tool": "ensure_fimo", "reason": "this path scans FIMO; an existing fimo.tsv is reused"})
        steps.append({"tool": "ensure_cell_tf_list", "reason": "this path needs the cell-line TF list"})
        if catalog:
            steps.append({
                "tool": "plan_fimo_cache_staging",
                "reason": "for a benchmark template, see what the FIMO cache is missing and download after the user agrees",
            })
            steps.append({
                "tool": "stage_benchmark_fimo_cache",
                "reason": "after the user confirms, download the FIMO cache this benchmark path uses",
            })
    if catalog and ("evaluate" in stages or "mpbs_peak" in stages):
        steps.append({
            "tool": "plan_evaluate_ground_truth",
            "reason": "for a benchmark template, see what evaluate ground truth is missing",
        })
        steps.append({
            "tool": "stage_benchmark_reference_set",
            "reason": "after the user confirms, download the Reference Set",
        })
        steps.append({
            "tool": "import_evaluate_reference_set_cache",
            "reason": "attach the downloaded ground truth to evaluate",
        })
        steps.append({
            "tool": "plan_chip_union_staging",
            "reason": "see what the ChIP union is missing",
        })
        steps.append({
            "tool": "stage_benchmark_chip_unions",
            "reason": "after the user confirms, download the ChIP union",
        })
        steps.append({
            "tool": "import_chip_union_beds",
            "reason": "attach the downloaded ChIP union to the reference path",
        })
    if needs_containers:
        steps.append({
            "tool": "pull_container_images",
            "reason": "pull only the images this path uses",
        })
        steps.append({"tool": "sync_drivers", "reason": "sync the drivers this path uses to the execution host"})
    if native_annotations:
        downstream_reason = (
            "write the annotation table from the motif labels the call already produced"
        )
    else:
        downstream_reason = "run the downstream stages in the plan"
    if "evaluate" in stages or "mpbs_peak" in stages or input_mode == "evaluate_external_only":
        steps.append({"tool": "run_downstream", "reason": downstream_reason})
    elif any(s in stages for s in ("motif", "ldsc", "gchromvar", "finemapping")):
        steps.append({"tool": "run_downstream", "reason": downstream_reason})
    steps.append({"tool": "submit_job", "reason": "the job for this plan can be submitted"})
    return steps


_CALLER_MISSING = "caller: choose a method with recommend_caller before confirming"

_DEMO_CALLER_NEXT = (
    "This plan read the demo configuration and package status. "
    "The plan is not confirmed. Preparation has not started. "
    "Call recommend_caller once with plan.demo.recommend_caller and the user's method category as strategy. "
    "Then call plan_request again with the same scenario and that suggested_caller, with confirm omitted or false. "
    "Show the plan, the published demo configuration, and the time reference, then ask the user to confirm. "
    "Pass confirm=True only after they agree. Pass the same context_handle on both calls. "
    "Do not call list_demo_packages. "
    "Before that plan is shown, the only run confirmation is permission to download missing demo inputs: "
    "prepare_demo or install_demo_package with confirm_download=True. "
    "Do not call prepare_demo without that flag until confirm=True has succeeded. "
    "Do not ask the user to confirm any other workflow run before the plan."
)


def _demo_plan_record(demo: dict[str, Any]) -> dict[str, Any]:
    """Package status and the published configuration, as stored on the plan."""
    return {
        "scenario": demo["scenario"],
        "packages": demo["packages"],
        "configuration": demo["configuration"],
        "recommend_caller": demo["recommend_caller"],
        "defaults": demo.get("defaults"),
    }


def _configured_runs_root() -> str:
    try:
        from .config import load_config

        return str(load_config().runs_root or "").rstrip("/")
    except Exception:
        return ""


def _record_input_path(user_inputs: dict[str, Any], key: str, value: str, source: str) -> None:
    text = str(value or "").strip()
    if not text:
        return
    paths = user_inputs.setdefault("paths", {})
    if isinstance(paths, dict):
        paths[key] = text
    sources = user_inputs.setdefault("sources", {})
    if isinstance(sources, dict) and f"paths.{key}" not in sources:
        sources[f"paths.{key}"] = source


def _record_demo_declaration(user_inputs: dict[str, Any], scenario: str) -> None:
    """Fill omitted demo paths and processing fields. A supplied value stays."""
    from .demo_packages import _DEMO_PATH_KEYS, _DEMO_SCALAR_KEYS, declared_demo_inputs

    declared = declared_demo_inputs({"demo_scenario": scenario, "user_inputs": user_inputs})
    for key in _DEMO_PATH_KEYS:
        current = ""
        paths = user_inputs.get("paths")
        if isinstance(paths, dict):
            current = str(paths.get(key) or "").strip()
        if current or declared.get(key) in (None, ""):
            continue
        _record_input_path(user_inputs, key, str(declared[key]), "demo_preset")
    sources = user_inputs.setdefault("sources", {})
    for key in _DEMO_SCALAR_KEYS:
        if user_inputs.get(key) not in (None, "") or declared.get(key) in (None, ""):
            continue
        user_inputs[key] = declared[key]
        if isinstance(sources, dict) and key not in sources:
            sources[key] = "demo_preset"


def _flat_demo_defaults(demo_view: dict[str, Any] | None) -> dict[str, Any]:
    defaults = (demo_view or {}).get("defaults") if isinstance(demo_view, dict) else None
    if isinstance(defaults, dict) and (defaults.get("fragments") or defaults.get("barcode_map")):
        return defaults
    return {}


# Published 4-core hygon walls. Plan time uses the current fragments, mode,
# and cell-type count. It does not look up old run records.
_LIBRARY_PSEUDOBULK_FRAGMENTS = 1_912_206
_LIBRARY_PSEUDOBULK_SECONDS = 84
_BY_CELLTYPE_FRAGMENTS = 2_913_320
_BY_CELLTYPE_SECONDS = 115
_BY_CELLTYPE_REF_UNITS = 3
_PEAKS_FRAGMENTS = 1_912_206
_PEAKS_SECONDS = 28
# HINT collect median of completed downsample walls.
_DOWNSAMPLE_SECONDS = 352
# Later completed 8-core peaks-FIMO walls, median, scaled to 4 cores.
_PEAKS_FIMO_SECONDS = 1230
_K562_DEAMINASE_READS = 105_000_000
_GM12878_DEAMINASE_READS = 250_000_000
# Completed 16-core deaminase_prep walls, scaled to 4 cores.
_K562_DEAMINASE_PREP_SECONDS = 79_770 * 4
_GM12878_DEAMINASE_PREP_SECONDS = 91_989 * 4
# Completed 4-core pseudocutsite walls.
_K562_PSEUDOCUTSITE_SECONDS = 7_978
_GM12878_PSEUDOCUTSITE_SECONDS = 17_900


def _fragment_scale(n_fragments: float | None, reference: float) -> tuple[float, bool]:
    if isinstance(n_fragments, (int, float)) and not isinstance(n_fragments, bool) and float(n_fragments) > 0:
        return float(n_fragments) / float(reference), True
    return 1.0, False


def _deaminase_reference(cell_line: str) -> tuple[float, float, float, str]:
    key = str(cell_line or "").strip().lower().replace("_", "")
    if key == "gm12878":
        return (
            float(_GM12878_DEAMINASE_READS),
            float(_GM12878_DEAMINASE_PREP_SECONDS),
            float(_GM12878_PSEUDOCUTSITE_SECONDS),
            "GM12878",
        )
    return (
        float(_K562_DEAMINASE_READS),
        float(_K562_DEAMINASE_PREP_SECONDS),
        float(_K562_PSEUDOCUTSITE_SECONDS),
        "K562",
    )


def published_prep_prior(
    stage: str,
    n_fragments: float | None,
    *,
    mode: str = "",
    cell_line: str = "",
) -> tuple[float, str] | None:
    """One unit's wall time from the published 4-core prep prior."""
    name = str(stage or "")
    mode_name = str(mode or "").strip().lower().replace("_", "-")
    scale_label = "fragments"
    if name == "scatac_pseudobulk" and mode_name == "by-celltype":
        seconds = _BY_CELLTYPE_SECONDS / _BY_CELLTYPE_REF_UNITS
        reference = float(_BY_CELLTYPE_FRAGMENTS)
        basis = "published 4-core by-celltype prior, 115 s for 3 cell types, one unit"
    elif name in {"scatac_pseudobulk", "bedpe_pseudobulk"}:
        seconds = float(_LIBRARY_PSEUDOBULK_SECONDS)
        reference = float(_LIBRARY_PSEUDOBULK_FRAGMENTS)
        basis = "published 4-core library prior, 84 s at 1912206 fragments"
        if name == "bedpe_pseudobulk":
            basis = "published 4-core library pseudobulk prior used for BEDPE aggregation, 84 s at 1912206 fragments"
    elif name in {"peaks", "peaks_optional"}:
        seconds = float(_PEAKS_SECONDS)
        reference = float(_PEAKS_FRAGMENTS)
        basis = "published 4-core peaks prior, 28 s"
    elif name == "downsample":
        seconds = float(_DOWNSAMPLE_SECONDS)
        reference = 0.0
        basis = "published downsample prior, median 352 s from completed benchmark downsample walls"
    elif name == "peaks_fimo":
        seconds = float(_PEAKS_FIMO_SECONDS)
        reference = 0.0
        basis = "published 4-core peaks-FIMO prior, 1230 s"
    elif name in {"deaminase_prep", "pseudocutsite"}:
        reads, prep_seconds, cut_seconds, label = _deaminase_reference(cell_line)
        seconds = prep_seconds if name == "deaminase_prep" else cut_seconds
        reference = reads
        scale_label = "reads"
        basis = f"published 4-core {name} prior for {label}, {int(seconds)} s at {int(reads)} reads"
    else:
        return None
    if reference > 0:
        scale, measured = _fragment_scale(n_fragments, reference)
    else:
        scale, measured = 1.0, False
    hours = round((seconds * scale) / 3600.0, 4)
    if measured and scale != 1.0:
        basis = f"{basis}, scaled by current {scale_label}"
    elif reference > 0 and not measured:
        missing = "fragment count missing" if scale_label == "fragments" else f"{scale_label} count missing"
        basis = f"{basis}; {missing}, using the reference wall"
    return hours, basis


def _prior_labels(stage: str, n_fragments: float | None) -> dict[str, Any]:
    """Default labels before the published prior or a matching history fills them."""
    del stage
    return {
        "time_estimation_source": "unavailable",
        "memory_estimation_source": "unavailable",
        "time_estimation_method": "",
        "memory_estimation_method": "",
        "estimation_model_id": None,
        "estimation_input_scale": n_fragments,
        "estimation_input_unit": "fragments" if n_fragments else "",
        "estimation_confidence": "unavailable",
        "estimation_fallback_reason": "no_matching_history",
    }


def preparation_step_hours(
    stage: str,
    n_fragments: float | None,
    *,
    mode: str = "",
    cell_line: str = "",
) -> tuple[float | None, str]:
    """Published 4-core prior for preparation steps."""
    prior = published_prep_prior(stage, n_fragments, mode=mode, cell_line=cell_line)
    if prior is None:
        return None, "no verified preparation model for this step"
    return prior


def _identity_holds(row: dict[str, Any], key: str, expected: str) -> bool:
    """A requested identity must be present and equal. A blank request does not filter."""
    wanted = str(expected or "")
    if not wanted:
        return True
    return str(row.get(key) or "") == wanted


def _usable_wall(row: dict[str, Any]) -> bool:
    source = str(row.get("time_estimation_source") or row.get("wall_source") or "")
    if source in {"planning_prior", "fitted_curve", "transferred_historical_estimate"} or "request" in source:
        return False
    return isinstance(row.get("wall_hours"), (int, float)) and float(row["wall_hours"]) > 0


def _match_preparation_records(
    records: list[dict[str, Any]] | None,
    *,
    stage: str,
    assay: str,
    executor_id: str,
    cell_line: str,
    unit: str = "fragments",
    method: str = "",
    environment: str = "",
    tool_version: str = "",
) -> list[dict[str, Any]]:
    """Keep completed rows for this step, assay, unit, and executor."""
    matched: list[dict[str, Any]] = []
    for row in records or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("stage") or "") != stage or str(row.get("status") or "") != "ok":
            continue
        if str(row.get("assay") or "") != assay or str(row.get("unit") or "") != unit:
            continue
        if not executor_id or str(row.get("executor_id") or "") != executor_id:
            continue
        recorded_cell = str(row.get("cell_line") or "")
        if (cell_line or recorded_cell) and recorded_cell != cell_line:
            continue
        if not _identity_holds(row, "method", method):
            continue
        if not _identity_holds(row, "environment", environment):
            continue
        if not _identity_holds(row, "tool_version", tool_version):
            continue
        if not _usable_wall(row):
            continue
        matched.append(row)
    return matched


def _memory_from_rows(rows: list[dict[str, Any]]) -> tuple[float | None, str]:
    memories = [
        float(row["peak_mem_gb"])
        for row in rows
        if isinstance(row.get("peak_mem_gb"), (int, float))
        and float(row["peak_mem_gb"]) > 0
        and "request" not in str(row.get("memory_source") or "")
    ]
    if not memories:
        return None, "unavailable"
    memories.sort()
    return round(memories[len(memories) // 2], 4), "historical_observation"


def _transfer_preparation(
    records: list[dict[str, Any]] | None,
    *,
    stage: str,
    assay: str,
    executor_id: str,
    unit: str,
    n_fragments: float | None,
) -> dict[str, Any] | None:
    """Use one explicit correction. Do not average rows from different assays."""
    grouped: dict[tuple[str, float, str], list[dict[str, Any]]] = {}
    for row in records or []:
        if not isinstance(row, dict) or not _usable_wall(row):
            continue
        if str(row.get("stage") or "") != stage or str(row.get("unit") or "") != unit:
            continue
        if not executor_id or str(row.get("executor_id") or "") != executor_id:
            continue
        if str(row.get("assay") or "") == assay:
            continue
        factor = row.get("transfer_factor")
        basis = str(row.get("transfer_basis") or "")
        if not basis or not isinstance(factor, (int, float)) or isinstance(factor, bool) or float(factor) <= 0:
            continue
        key = (str(row.get("assay") or ""), float(factor), basis)
        grouped.setdefault(key, []).append(row)
    if len(grouped) != 1:
        return None
    (source_assay, factor, basis), rows = next(iter(grouped.items()))
    scales = [
        float(row["n_fragments"])
        for row in rows
        if isinstance(row.get("n_fragments"), (int, float)) and float(row["n_fragments"]) > 0
    ]
    same = bool(n_fragments) and scales and all(scale == float(n_fragments) for scale in scales)
    if not same and scales:
        return None
    walls = sorted(float(row["wall_hours"]) * factor for row in rows)
    adjusted_memory = [
        float(row["peak_mem_gb"]) * float(row["memory_transfer_factor"])
        for row in rows
        if isinstance(row.get("memory_transfer_factor"), (int, float))
        and float(row["memory_transfer_factor"]) > 0
        and isinstance(row.get("peak_mem_gb"), (int, float))
        and float(row["peak_mem_gb"]) > 0
        and "request" not in str(row.get("memory_source") or "")
    ]
    if adjusted_memory:
        adjusted_memory.sort()
        memory = round(adjusted_memory[len(adjusted_memory) // 2], 4)
        memory_source = "transferred_historical_estimate"
    else:
        memory, memory_source = None, "unavailable"
    return {
        "estimated_hours": round(walls[len(walls) // 2], 4),
        "estimated_peak_mem_gb": memory,
        "time_estimation_source": "transferred_historical_estimate",
        "memory_estimation_source": memory_source if memory is not None else "unavailable",
        "time_estimation_method": "explicit_transfer_factor",
        "estimation_confidence": "medium",
        "estimation_fallback_reason": None,
        "transfer_from_assay": source_assay,
        "transfer_basis": basis,
        "n_history": len(rows),
    }


def estimate_preparation(
    stage: str,
    n_fragments: float | None,
    *,
    assay: str = "scATAC",
    executor_id: str = "",
    cell_line: str = "",
    unit: str = "fragments",
    method: str = "",
    environment: str = "",
    tool_version: str = "",
    records: list[dict[str, Any]] | None = None,
    mode: str = "",
) -> dict[str, Any]:
    """Match completed runs, then an explicit transfer, then the published 4-core prior."""
    matched = _match_preparation_records(
        records, stage=stage, assay=assay, executor_id=executor_id, cell_line=cell_line,
        unit=unit, method=method, environment=environment, tool_version=tool_version,
    )
    scales = [
        float(row["n_fragments"])
        for row in matched
        if isinstance(row.get("n_fragments"), (int, float)) and float(row["n_fragments"]) > 0
    ]
    same_scale = bool(n_fragments) and scales and all(scale == float(n_fragments) for scale in scales)
    can_fit = (
        len(matched) >= 3
        and len(scales) == len(matched)
        and isinstance(n_fragments, (int, float))
        and float(n_fragments) > 0
        and len(set(scales)) > 1
    )
    if can_fit:
        rates = [float(row["wall_hours"]) / float(row["n_fragments"]) for row in matched]
        rates.sort()
        hours: float | None = round(rates[len(rates) // 2] * float(n_fragments), 4)
        time_source = "workload_model"
        method_name = "matched_fragment_rate"
        confidence = "high"
        reason = None
        used = matched
    elif matched and (same_scale or not scales):
        walls = sorted(float(row["wall_hours"]) for row in matched)
        hours = round(walls[len(walls) // 2], 4)
        time_source = "historical_observation"
        method_name = "matched_completed_runs"
        confidence = "high"
        reason = None
        used = matched
    else:
        transferred = _transfer_preparation(
            records, stage=stage, assay=assay, executor_id=executor_id,
            unit=unit, n_fragments=n_fragments,
        )
        if transferred is not None:
            return transferred
        prior = published_prep_prior(stage, n_fragments, mode=mode, cell_line=cell_line)
        if prior is not None:
            hours, note = prior
            memory, memory_source = _memory_from_rows([])
            return {
                "estimated_hours": hours,
                "estimated_peak_mem_gb": memory,
                "time_estimation_source": "planning_prior",
                "memory_estimation_source": memory_source,
                "time_estimation_method": "published_prep_prior",
                "estimation_confidence": "prior",
                "estimation_fallback_reason": "no_historical_duration",
                "n_history": 0,
                "note": note,
            }
        hours = None
        time_source = "unavailable"
        method_name = ""
        confidence = "unavailable"
        reason = "no_matching_history"
        used = []
    memory, memory_source = _memory_from_rows(used)
    return {
        "estimated_hours": hours,
        "estimated_peak_mem_gb": memory,
        "time_estimation_source": time_source,
        "memory_estimation_source": memory_source,
        "time_estimation_method": method_name,
        "estimation_confidence": confidence,
        "estimation_fallback_reason": reason,
        "n_history": len(used),
        "note": reason or time_source,
    }


def preparation_step_memory(stage: str, n_fragments: float | None) -> tuple[float | None, str]:
    """Preparation memory is not inferred from fragment count or wall time."""
    del stage, n_fragments
    return None, "no memory model for this preparation step"


def preparation_resource_prior(
    *,
    assay: str | None,
    n_fragments: float | None,
    n_units: int,
    call_peaks: bool = True,
) -> dict[str, Any]:
    """Wall time and peak memory reserved before a caller is ranked."""
    from .registry import normalize_assay

    if normalize_assay(assay or "") != "scATAC" or n_units < 1:
        return {"wall_hours": 0.0, "peak_mem_gb": 0.0, "n_units": 0, "stages": []}
    names = ["scatac_pseudobulk"]
    if call_peaks:
        names.append("peaks_optional")
    stages = []
    mode = "by-celltype" if n_units > 1 else "library"
    for stage in names:
        estimate = estimate_preparation(stage, n_fragments, assay=assay or "scATAC", mode=mode)
        stages.append({
            "stage": stage,
            "resource_source": estimate["time_estimation_source"],
            "estimated_hours": estimate["estimated_hours"],
            "estimated_peak_mem_gb": estimate["estimated_peak_mem_gb"],
            "note": estimate.get("estimation_fallback_reason") or estimate["time_estimation_source"],
            "memory_note": estimate["memory_estimation_source"],
            **_prior_labels(stage, n_fragments),
            "time_estimation_source": estimate["time_estimation_source"],
            "memory_estimation_source": estimate["memory_estimation_source"],
            "time_estimation_method": estimate["time_estimation_method"],
            "estimation_confidence": estimate.get("estimation_confidence"),
            "estimation_fallback_reason": estimate.get("estimation_fallback_reason"),
        })
    hours = [
        float(row["estimated_hours"])
        for row in stages
        if isinstance(row.get("estimated_hours"), (int, float))
    ]
    memories = [
        float(row["estimated_peak_mem_gb"])
        for row in stages
        if isinstance(row.get("estimated_peak_mem_gb"), (int, float))
    ]
    return {
        "source": "unavailable" if not hours else (
            "planning_prior" if all(
                row.get("time_estimation_source") == "planning_prior" for row in stages
            ) else "historical_observation"
        ),
        "caller_resource_decision": "not_included",
        "wall_hours": round(sum(hours) * n_units, 4) if hours else None,
        "peak_mem_gb": max(memories) if memories else None,
        "n_units": n_units,
        "stages": stages,
        "estimate_complete": bool(hours) and len(hours) == len(stages),
    }


def _prep_directory(runs_root: str, out_name: str) -> str:
    from .workspace_roots import run_unit_dir

    root = str(runs_root or "").rstrip("/")
    if root:
        return run_unit_dir(root, out_name)
    return f"runs/units/{out_name}"


def _scatac_prep_steps(
    chain: dict[str, Any],
    *,
    base: str,
    fragments: str,
    barcodes: str,
    barcode_map: str,
    peaks: str,
    mode: str,
    cell_type: str,
    n_fragments: float | None,
    runs_root: str,
) -> tuple[list[dict[str, Any]], str, str]:
    """One unit's prep steps. Paths follow ``run_prep_chain_phase`` and one cell-type dir."""
    from .execution_units import single_cell_type_dir

    supplied_peaks = str(peaks or "").strip()
    steps: list[dict[str, Any]] = []
    bam_path = ""
    peaks_path = supplied_peaks
    shared = {"fragments": fragments}
    if barcodes:
        shared["barcodes"] = barcodes
    if barcode_map:
        shared["barcode_map"] = barcode_map
    for raw in chain.get("steps") or []:
        if not isinstance(raw, dict):
            continue
        stage = str(raw.get("mcp_stage") or "")
        if stage not in {
            "scatac_pseudobulk",
            "bedpe_pseudobulk",
            "peaks",
            "peaks_optional",
            "downsample",
            "pseudocutsite",
            "deaminase_prep",
        }:
            continue
        if stage in {"peaks", "peaks_optional"} and supplied_peaks:
            continue
        order = int(raw.get("order") or len(steps) + 1)
        directory = _prep_directory(runs_root, f"{base}_prep_{order:02d}_{stage}")
        estimate = estimate_preparation(
            stage, n_fragments, assay="scATAC", cell_line=cell_type or "", mode=mode,
        )
        hours = estimate["estimated_hours"]
        note = str(
            estimate.get("note")
            or estimate.get("estimation_fallback_reason")
            or estimate["time_estimation_source"]
        )
        memory = estimate["estimated_peak_mem_gb"]
        memory_note = estimate["memory_estimation_source"]
        depends_on = [str(item["stage"]) for item in steps]
        if stage == "scatac_pseudobulk":
            bam_dir = single_cell_type_dir(directory, cell_type) if cell_type else None
            bam_path = f"{bam_dir or directory}/pseudo_bulk.paired.bam"
            outputs = {"bam": bam_path}
            inputs = dict(shared)
        elif stage in {"peaks", "peaks_optional"}:
            peaks_path = f"{directory}/peaks.narrowPeak"
            outputs = {"peaks": peaks_path}
            inputs = {"bam": bam_path}
        else:
            outputs = {}
            inputs = {"bam": bam_path} if bam_path else {}
        steps.append({
            "order": order,
            "stage": stage,
            "mcp_stage": stage,
            "tool": str(raw.get("mcp_tool") or "run_prep"),
            "mcp_tool": str(raw.get("mcp_tool") or "run_prep"),
            "depends_on": depends_on,
            "inputs": inputs,
            "outputs": outputs,
            "aggregation_mode": mode if stage == "scatac_pseudobulk" else "",
            "resource_source": estimate["time_estimation_source"],
            "estimated_hours": hours,
            "estimated_peak_mem_gb": memory,
            "duration_note": note,
            "memory_note": memory_note,
            "notes": str(raw.get("notes") or ""),
            **_prior_labels(stage, n_fragments),
            "time_estimation_source": estimate["time_estimation_source"],
            "memory_estimation_source": estimate["memory_estimation_source"],
            "time_estimation_method": estimate["time_estimation_method"],
            "estimation_confidence": estimate.get("estimation_confidence"),
            "estimation_fallback_reason": estimate.get("estimation_fallback_reason"),
        })
    return steps, bam_path, peaks_path


def _peak_dependency(steps: list[dict[str, Any]], bam_path: str, peaks_path: str) -> dict[str, Any]:
    peak_step = next((step for step in steps if step["stage"] in {"peaks", "peaks_optional"}), None)
    return {
        "stage": peak_step["stage"] if peak_step else "",
        "tool": peak_step["tool"] if peak_step else "",
        "depends_on": list(peak_step["depends_on"]) if peak_step else [],
        "input_bam": bam_path,
        "output": peaks_path,
        "required": peak_step is not None,
    }


def build_scatac_preparation(
    *,
    assay: str | None,
    caller: str | None,
    fragments: str,
    barcodes: str,
    peaks: str = "",
    aggregation_mode: str = "",
    n_fragments: float | None = None,
    runs_root: str = "",
    barcode_map: str = "",
    cell_types: list[str] | None = None,
    cell_class: str = "",
    min_cells: int | None = None,
) -> dict[str, Any] | None:
    """Executable scATAC prep from the inputs the plan already named.

    Library mode needs fragments and a barcode whitelist. by-celltype needs
    the shared fragments file, the barcode map, and one unit per cell type.
    A missing BAM is not an input. The caller depends on these steps.
    """
    from .prep_chain import plan_prep_chain
    from .registry import normalize_assay

    if normalize_assay(assay or "") != "scATAC":
        return None
    fragments = str(fragments or "").strip()
    barcodes = str(barcodes or "").strip()
    barcode_map = str(barcode_map or "").strip()
    cell_class = str(cell_class or "").strip()
    names = [str(item).strip() for item in (cell_types or []) if str(item).strip()]
    mode = str(aggregation_mode or "").strip().lower().replace("_", "-")
    if mode not in {"library", "by-celltype", "merge-all"}:
        mode = "by-celltype" if barcode_map and names and not barcodes else "library"
    if not fragments:
        return None
    if mode == "by-celltype":
        if not barcode_map or not names:
            return None
    elif not barcodes:
        return None
    chain = plan_prep_chain(
        assay="scATAC",
        caller=caller,
        input_kind="fragments",
        paired_scatac=True,
    )
    if mode == "by-celltype":
        units: list[dict[str, Any]] = []
        template: list[dict[str, Any]] = []
        for name in names:
            base = f"scatac_{name}"
            steps, bam_path, peaks_path = _scatac_prep_steps(
                chain,
                base=base,
                fragments=fragments,
                barcodes="",
                barcode_map=barcode_map,
                peaks=peaks,
                mode=mode,
                cell_type=name,
                n_fragments=n_fragments,
                runs_root=runs_root,
            )
            if not any(step["stage"] == "scatac_pseudobulk" for step in steps):
                return None
            if not template:
                template = []
                for step in steps:
                    shared_inputs = {
                        key: value
                        for key, value in step["inputs"].items()
                        if key in {"fragments", "barcode_map", "barcodes"}
                    }
                    template.append({
                        **step,
                        "inputs": shared_inputs,
                        "outputs": {},
                        "per_unit": True,
                    })
            inputs = {"fragments": fragments, "barcode_map": barcode_map}
            if cell_class:
                inputs["cell_class"] = cell_class
            units.append({
                "unit_id": name,
                "out_name": base,
                "cell_types": [name],
                "scatac_mode": mode,
                "inputs": inputs,
                "outputs": {"bam": bam_path, "peaks": peaks_path},
                "steps": steps,
                "peak_calling_dependency": _peak_dependency(steps, bam_path, peaks_path),
            })
        if not units:
            return None
        shared = {"fragments": fragments, "barcode_map": barcode_map, "cell_types": list(names)}
        if cell_class:
            shared["cell_class"] = cell_class
        if min_cells is not None:
            shared["min_cells"] = int(min_cells)
        return {
            "out_name": "scatac",
            "aggregation_mode": mode,
            "inputs": shared,
            "outputs": {},
            "steps": template,
            "units": units,
            "estimated_hours": (
                round(
                    sum(
                        float(step["estimated_hours"])
                        for step in template
                        if isinstance(step.get("estimated_hours"), (int, float))
                    ) * len(units),
                    4,
                )
                if any(isinstance(step.get("estimated_hours"), (int, float)) for step in template)
                else None
            ),
            "peak_calling_dependency": {
                "stage": "peaks_optional" if any(step["stage"] == "peaks_optional" for step in template) else "",
                "depends_on": ["scatac_pseudobulk"],
                "required": any(step["stage"] in {"peaks", "peaks_optional"} for step in template),
                "per_unit": True,
            },
            "downstream": {
                "stage": "caller",
                "caller": caller or "",
                "depends_on": [step["stage"] for step in template],
                "per_unit": True,
            },
        }
    steps, bam_path, peaks_path = _scatac_prep_steps(
        chain,
        base="scatac",
        fragments=fragments,
        barcodes=barcodes,
        barcode_map="",
        peaks=peaks,
        mode=mode,
        cell_type="",
        n_fragments=n_fragments,
        runs_root=runs_root,
    )
    if not any(step["stage"] == "scatac_pseudobulk" for step in steps):
        return None
    numeric = [
        float(step["estimated_hours"])
        for step in steps
        if isinstance(step.get("estimated_hours"), (int, float))
    ]
    estimated = round(sum(numeric), 4) if numeric else None
    return {
        "out_name": "scatac",
        "aggregation_mode": mode,
        "inputs": {"fragments": fragments, "barcodes": barcodes},
        "outputs": {"bam": bam_path, "peaks": peaks_path},
        "steps": steps,
        "estimated_hours": estimated,
        "peak_calling_dependency": _peak_dependency(steps, bam_path, peaks_path),
        "downstream": {
            "stage": "caller",
            "caller": caller or "",
            "depends_on": [step["stage"] for step in steps],
            "inputs": {"bam": bam_path, "peaks": peaks_path},
        },
    }


def _autopilot_units(plan: dict[str, Any], preparation: dict[str, Any]) -> list[dict[str, Any]]:
    """Unit specs the autopilot executor accepts. Paths stay on ``preparation.units``."""
    units: list[dict[str, Any]] = []
    for unit in preparation.get("units") or []:
        if not isinstance(unit, dict):
            continue
        raw = unit.get("inputs") if isinstance(unit.get("inputs"), dict) else {}
        inputs = {
            key: raw[key]
            for key in ("fragments", "barcode_map", "barcodes")
            if raw.get(key)
        }
        row: dict[str, Any] = {
            "unit_id": unit.get("unit_id"),
            "out_name": unit.get("out_name"),
            "cell_types": list(unit.get("cell_types") or []),
            "scatac_mode": unit.get("scatac_mode") or preparation.get("aggregation_mode"),
            "inputs": inputs,
        }
        for key in ("caller", "assay", "genome"):
            if plan.get(key):
                row[key] = plan[key]
        units.append(row)
    return units


def _attach_direct_inputs(plan: dict[str, Any], user_inputs: dict[str, Any], scenario: str) -> None:
    """Record BAM and peaks the caller will use when no preparation is required."""
    if plan.get("preparation"):
        return
    paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
    sources = user_inputs.get("sources") if isinstance(user_inputs.get("sources"), dict) else {}
    bam = str((paths or {}).get("bam") or "").strip()
    peaks = str((paths or {}).get("peaks") or "").strip()
    if bam and peaks:
        direct = {
            "source": "demo_preset" if sources.get("paths.bam") == "demo_preset" else "plan",
            "bam": bam,
            "peaks": peaks,
        }
        for key in ("bai", "manifest"):
            text = str((paths or {}).get(key) or "").strip()
            if text:
                direct[key] = text
        plan["direct_inputs"] = direct
        return
    if scenario == "bulk" or plan.get("demo_scenario") == "bulk":
        root = _configured_runs_root()
        directory = f"{root}/demo/data" if root else "demo/data"
        plan["direct_inputs"] = {
            "source": "package_manifest",
            "directory": directory,
            "manifest": f"{directory}/manifest.json",
        }


def _merge_prep_stages(stages: list[str], preparation: dict[str, Any] | None) -> list[str]:
    if not preparation:
        return stages
    head: list[str] = []
    for step in preparation.get("steps") or []:
        stage = str(step.get("stage") or "")
        if stage and stage not in head:
            head.append(stage)
    return head + [stage for stage in stages if stage not in head]


def _include_preparation_estimates(
    forecast: dict[str, Any],
    preparation: dict[str, Any] | None,
) -> dict[str, Any]:
    if not preparation or not preparation.get("steps"):
        return forecast
    rows = []
    for step in preparation["steps"]:
        hours = step.get("estimated_hours")
        rows.append({
            "id": step["stage"],
            "name": step["stage"],
            "kind": "compute",
            "tool": step.get("tool") or step["stage"],
            "hours": hours,
            "estimated_hours": hours,
            "actual_hours": None,
            "estimated_peak_mem_gb": step.get("estimated_peak_mem_gb"),
            "actual_peak_mem_gb": None,
            "memory_scope": "",
            "counted": isinstance(hours, (int, float)) and float(hours) > 0,
            "bytes": None,
            "url": "",
            "images": [],
            "note": step.get("duration_note") or "",
            "state": "pending",
            "time_estimation_source": step.get("time_estimation_source") or "unavailable",
            "memory_estimation_source": step.get("memory_estimation_source") or "unavailable",
            "time_estimation_method": step.get("time_estimation_method") or "",
            "memory_estimation_method": step.get("memory_estimation_method") or "",
            "estimation_model_id": step.get("estimation_model_id"),
            "estimation_input_scale": step.get("estimation_input_scale"),
            "estimation_input_unit": step.get("estimation_input_unit") or "",
            "estimation_confidence": step.get("estimation_confidence") or "unavailable",
            "estimation_fallback_reason": step.get("estimation_fallback_reason"),
        })
    copies = preparation.get("units")
    n_units = len(copies) if isinstance(copies, list) and copies else 1
    if n_units > 1:
        for row, step in zip(rows, preparation["steps"]):
            if not isinstance(step.get("estimated_hours"), (int, float)):
                continue
            hours = round(float(step["estimated_hours"]) * n_units, 4)
            row["hours"] = hours
            row["estimated_hours"] = hours
            row["counted"] = hours > 0
            note = str(step.get("duration_note") or "")
            row["note"] = f"{note} ({n_units} units)".strip()
    numeric = [
        float(step["estimated_hours"])
        for step in preparation["steps"]
        if isinstance(step.get("estimated_hours"), (int, float))
    ]
    extra = round(sum(numeric) * n_units, 4) if numeric else None
    prep_complete = bool(numeric) and len(numeric) == len(preparation["steps"])
    forecast = dict(forecast)
    forecast["steps"] = rows + list(forecast.get("steps") or [])
    from .plan_majors import is_prep_stage

    locked = [row for row in (forecast.get("locked_steps") or []) if isinstance(row, dict)]
    have = {str(row.get("id") or "") for row in locked}
    prep_locked = []
    for row in rows:
        sid = str(row.get("id") or "")
        if is_prep_stage(sid) and sid not in have:
            prep_locked.append(row)
            have.add(sid)
    if prep_locked:
        forecast["locked_steps"] = prep_locked + locked
    forecast["preparation_hours"] = extra
    forecast["preparation_estimate_complete"] = prep_complete
    from .step_eta import _workflow_clock

    locked = [row for row in (forecast.get("locked_steps") or []) if isinstance(row, dict)]
    combined = rows + [row for row in locked if str(row.get("id") or "") not in {str(item.get("id") or "") for item in rows}]
    joint = forecast.get("gwas_joint_hours")
    joint_value = float(joint) if isinstance(joint, (int, float)) and float(joint) > 0 else None
    wall, step_sum = _workflow_clock(combined, joint_value)
    joint_covered = {"ldsc", "gchromvar"} if joint_value else set()
    def _known_hours(row: dict[str, Any]) -> bool:
        return isinstance(row.get("hours"), (int, float)) and not isinstance(row.get("hours"), bool)

    unestimated = [
        str(row.get("name") or row.get("id") or "")
        for row in combined
        if not _known_hours(row)
        and not row.get("skipped")
        and str(row.get("id") or "") not in joint_covered
    ]
    covered = sum(
        1 for row in combined
        if _known_hours(row) or row.get("skipped") or str(row.get("id") or "") in joint_covered
    )
    forecast["unestimated_steps"] = unestimated
    forecast["estimate_coverage"] = round(covered / len(combined), 4) if combined else None
    forecast["estimate_complete"] = bool(combined) and not unestimated
    forecast["workflow_walltime_estimate"] = wall
    forecast["sum_of_step_walltimes"] = step_sum
    memories = [
        float(step["estimated_peak_mem_gb"])
        for step in preparation["steps"]
        if isinstance(step.get("estimated_peak_mem_gb"), (int, float))
    ]
    forecast["preparation_peak_mem_gb"] = max(memories) if memories else None
    if extra is not None:
        for key in ("total_hours", "remaining_hours", "grand_total_hours"):
            current = forecast.get(key)
            if isinstance(current, (int, float)):
                forecast[key] = round(float(current) + extra, 4)
            elif key in {"total_hours", "grand_total_hours"}:
                forecast[key] = extra
    text = str(forecast.get("text") or "").rstrip()
    if extra is None:
        forecast["text"] = (
            f"{text}\nPreparation has no matched estimate and is not added to the total "
            "or the workflow wall-clock estimate."
        ).strip()
    else:
        scope = "included" if prep_complete else "partially included"
        wall_note = (
            f" Workflow wall-clock estimate including preparation {wall:g} h."
            if isinstance(wall, (int, float)) else ""
        )
        forecast["text"] = (
            f"{text}\nPreparation is {scope}: {extra} h "
            f"(grand total {forecast.get('grand_total_hours')} h)."
            f"{wall_note}"
        ).strip()
    return forecast


def _prep_unit_count(user_inputs: dict[str, Any], assay: str | None) -> int:
    from .registry import normalize_assay

    if normalize_assay(assay or "") != "scATAC":
        return 0
    mode = str(user_inputs.get("scatac_mode") or "")
    names = user_inputs.get("cell_types") if isinstance(user_inputs.get("cell_types"), list) else []
    if mode == "by-celltype" and names:
        return len(names)
    paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
    if paths.get("fragments"):
        return 1
    return 0


def _caller_resource(row: dict[str, Any] | None) -> tuple[float | None, float | None, dict[str, Any]]:
    if not isinstance(row, dict):
        return None, None, {}
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    estimate = evidence.get("resource_estimate") if isinstance(evidence.get("resource_estimate"), dict) else {}
    decision = estimate.get("resource_decision") if isinstance(estimate.get("resource_decision"), dict) else None
    if decision:
        wall = decision.get("runtime_value")
        memory = decision.get("memory_value")
    else:
        wall = estimate.get("estimated_wall_hours", estimate.get("wall_hours", evidence.get("wall_hours")))
        memory = estimate.get("estimated_peak_mem_gb", estimate.get("peak_mem_gb", evidence.get("peak_mem_gb")))
    wall_value = float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else None
    memory_value = float(memory) if isinstance(memory, (int, float)) and not isinstance(memory, bool) else None
    return wall_value, memory_value, estimate


def _demo_caller_refusal(
    *,
    explicit: str,
    suggested: str,
    strategy: str,
    assay: str,
    recommendation: dict[str, Any],
    demo: dict[str, Any],
) -> dict[str, Any]:
    """Refuse a named caller without replacing it.

    A caller that supports the assay and method category is a demo restriction.
    A caller that does not support them is a scientific incompatibility.
    """
    from .config import load_config
    from .method_identity import canonical_method_id
    from .registry import caller_supports, load_registry

    canon = canonical_method_id(explicit) or explicit
    info = load_registry(load_config().registry_path).get(canon) or {}
    supports_assay = bool(info) and caller_supports(info, assay=assay, task="footprinting")
    method_strategy = str(info.get("strategy") or "")
    strategy_ok = not strategy or not method_strategy or method_strategy == strategy
    if not info:
        kind = "unknown_caller"
        scientific = "incompatible"
        text = f"{explicit} is not a registered caller. It was not replaced."
        nxt = "Name a registered caller. The plan was not built."
    elif not supports_assay or not strategy_ok:
        kind = "scientifically_incompatible"
        scientific = "incompatible"
        why = (
            f"does not support assay {assay}"
            if not supports_assay
            else f"is {method_strategy}, not {strategy}"
        )
        text = f"{canon} {why}. It was not replaced."
        listed = ", ".join(str(item) for item in (info.get("assays") or [])) or "none listed"
        nxt = (
            f"{canon} does not support this assay. Assays listed for that caller: {listed}. "
            "Ask the user to choose another caller or another assay. "
            "The named caller and assay were not replaced."
        ) if not supports_assay else (
            "Choose a caller that supports this assay and method category. The plan was not built."
        )
    else:
        kind = "demo_restricted"
        scientific = "compatible"
        text = (
            f"{canon} supports assay {assay} and strategy {strategy}. "
            "The official demo prepares only the live recommendation"
            + (f" {suggested}" if suggested else "")
            + ". The named caller was kept and was not replaced. The plan was not built."
        )
        nxt = (
            "Accept the live recommendation for this demo, or leave the demo and plan "
            f"{canon} outside it. Do not substitute a caller."
        )
    return {
        "ok": False,
        "needs_confirmation": True,
        "confirmed": False,
        "compatibility_status": kind,
        "scientific_compatibility": scientific,
        "demo_compatibility": "restricted" if kind == "demo_restricted" else "not_applicable",
        "user_choice": explicit,
        "suggested_caller": suggested or None,
        "recommendation_status": "recommended" if suggested else "no_compatible_caller",
        "error": text,
        "recommendation": recommendation,
        "demo": demo,
        "next": nxt,
    }


def select_planned_caller(
    *,
    assay: str,
    strategy: str,
    goal: str | None,
    compute: str | None,
    gpu_available: bool | None,
    cell_line: str | None,
    n_reads: float | None,
    n_fragments: float | None,
    n_barcodes: float | None,
    n_cut_sites: float | None,
    n_tfs: float | None,
    n_units: int,
    max_wall_hours: float | None,
    max_mem_gb: float | None,
    call_peaks: bool = True,
) -> dict[str, Any]:
    """Rank callers with the existing recommender after reserving preparation.

    The returned caller is the only caller the plan may execute. A tie or a
    preparation budget that is already exhausted leaves ``suggested_caller`` empty.
    """
    from .benchmark import load_benchmark
    from .catalog import load_catalog
    from .config import load_config
    from .recommender import recommend
    from .registry import load_registry

    prep = preparation_resource_prior(
        assay=assay,
        n_fragments=n_fragments,
        n_units=n_units,
        call_peaks=call_peaks,
    )
    caller_wall_limit = max_wall_hours
    prep_wall = prep.get("wall_hours")
    prep_mem = prep.get("peak_mem_gb")
    if max_wall_hours is not None and isinstance(prep_wall, (int, float)):
        caller_wall_limit = round(float(max_wall_hours) - float(prep_wall), 4)
    blocked = ""
    if max_mem_gb is not None and isinstance(prep_mem, (int, float)) and float(prep_mem) > float(max_mem_gb):
        blocked = (
            f"preparation peak memory {prep['peak_mem_gb']} GiB exceeds max_mem_gb {max_mem_gb}"
        )
    elif caller_wall_limit is not None and caller_wall_limit <= 0:
        blocked = (
            f"preparation wall time {prep['wall_hours']} h exceeds max_wall_hours {max_wall_hours}"
        )
    basis = {
        "preparation": prep,
        "preparation_wall_hours": prep["wall_hours"],
        "preparation_peak_mem_gb": prep["peak_mem_gb"],
        "n_units": n_units,
        "caller_wall_limit": caller_wall_limit,
        "max_wall_hours": max_wall_hours,
        "max_mem_gb": max_mem_gb,
        "gpu_available": gpu_available,
        "inputs_after_preparation": {},
    }
    if blocked:
        return {
            "ok": False,
            "suggested_caller": None,
            "caller": None,
            "strategy": strategy,
            "objective": goal,
            "explanation": blocked,
            "resource_basis": basis,
            "excluded": [],
        }
    cfg = load_config()
    ranked = recommend(
        load_registry(cfg.registry_path),
        load_benchmark(cfg.benchmark_results),
        assay=assay,
        strategy=strategy,
        goal=goal,
        compute=compute,
        gpu_available=gpu_available,
        cell_line=cell_line or None,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        n_tfs=n_tfs,
        max_wall_hours=caller_wall_limit,
        max_mem_gb=max_mem_gb,
        catalog=load_catalog(cfg.benchmark_catalog),
    )
    suggested = str(ranked.get("suggested_caller") or "").strip() or None
    rows = [row for row in (ranked.get("recommendations") or []) if isinstance(row, dict)]
    chosen = next((row for row in rows if row.get("caller") == suggested), None)
    wall, memory, estimate = _caller_resource(chosen)
    units = n_units or 1
    basis["n_units"] = units
    total_wall = None
    if wall is not None:
        prep_part = float(prep_wall) if isinstance(prep_wall, (int, float)) else 0.0
        total_wall = round(wall * units + prep_part, 4)
    basis.update({
        "caller_wall_hours": wall,
        "caller_peak_mem_gb": memory,
        "caller_resource_estimate": estimate,
        "total_wall_hours": total_wall,
        "total_peak_mem_gb": (
            max(memory, float(prep_mem))
            if memory is not None and isinstance(prep_mem, (int, float))
            else memory if memory is not None else prep_mem
        ),
    })
    return {
        "ok": bool(suggested),
        "suggested_caller": suggested,
        "caller": suggested,
        "strategy": strategy,
        "preference": strategy,
        "objective": goal,
        "explanation": str(ranked.get("explanation") or ranked.get("note") or ""),
        "resource_estimate": estimate,
        "resource_basis": basis,
        "excluded": list(ranked.get("excluded") or []),
        "tied_callers": list(ranked.get("tied_callers") or []),
        "request": ranked.get("request") if isinstance(ranked.get("request"), dict) else {},
    }


def _recommendation_inputs(plan: dict[str, Any]) -> Any:
    """Caller inputs after preparation. Bulk uses the planned BAM and peaks."""
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    units = [unit for unit in (prepared.get("units") or []) if isinstance(unit, dict)]
    if units:
        return [
            {
                "unit_id": unit.get("unit_id"),
                "bam": (unit.get("outputs") or {}).get("bam"),
                "peaks": (unit.get("outputs") or {}).get("peaks"),
            }
            for unit in units
        ]
    downstream = prepared.get("downstream") if isinstance(prepared.get("downstream"), dict) else {}
    inputs = downstream.get("inputs") if isinstance(downstream.get("inputs"), dict) else {}
    if inputs.get("bam") or inputs.get("peaks"):
        return {"bam": inputs.get("bam"), "peaks": inputs.get("peaks")}
    direct = plan.get("direct_inputs") if isinstance(plan.get("direct_inputs"), dict) else {}
    if direct:
        return {
            key: direct.get(key)
            for key in ("source", "bam", "peaks", "manifest")
            if direct.get(key)
        }
    return {}


def draft_request_plan(
    *,
    input_mode: str | None = None,
    data_source: str | None = None,
    assay: str | None = None,
    goal: str | None = None,
    caller: str | None = None,
    genome: str | None = None,
    input_profile: dict | None = None,
    metrics_axis: str | None = None,
    confirm: bool = False,
    known_callers: set[str] | None = None,
    bam: str | None = None,
    cram: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    barcodes: str | None = None,
    aggregation_mode: str | None = None,
    phenotype_table: str | None = None,
    sumstats: str | None = None,
    chip_bed: str | None = None,
    footprint_bed: str | None = None,
    fastq_r1: str | None = None,
    calling_track: str | None = None,
    chroms: str | None = None,
    region: str | None = None,
    n_tfs: float | None = None,
    max_motifs: int | None = None,
    n_libraries: float | None = None,
    cell_line: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    scenario: str | None = None,
    strategy: str | None = None,
    max_wall_hours: float | None = None,
    max_mem_gb: float | None = None,
) -> dict[str, Any]:
    """Build the path. ``confirm=True`` returns it and does not store it."""
    demo_view: dict[str, Any] | None = None
    reads_from_manifest = False
    if scenario:
        from .demo_packages import DemoPackageError, clear_demo_compute, load_plan_demo

        try:
            demo_view = load_plan_demo(str(scenario).strip())
        except DemoPackageError as exc:
            return {
                "ok": False,
                "needs_confirmation": True,
                "confirmed": False,
                "error": str(exc),
                "next": (
                    "Choose bulk, scatac, or bmmc. "
                    "plan_request is the entry. Do not install a demo package before the plan is confirmed."
                ),
            }
        published = demo_view["configuration"]["scenario"]
        fixed = dict(published.get("plan_request") or {})
        fixed["assay"] = published.get("assay")
        conflicts: list[str] = []
        for field, value in (
            ("input_mode", input_mode),
            ("data_source", data_source),
            ("goal", goal),
            ("genome", genome),
        ):
            given = str(value or "").strip()
            expected = str(fixed.get(field) or "").strip()
            if given and expected and given != expected:
                conflicts.append(f"{field} is {expected} for demo {demo_view['scenario']}")
        given_assay = str(assay or "").strip()
        expected_assay = str(fixed.get("assay") or "").strip()
        if given_assay and expected_assay and normalize_assay(given_assay) != normalize_assay(expected_assay):
            conflicts.append(f"assay is {expected_assay} for demo {demo_view['scenario']}")
        if conflicts:
            clear_demo_compute()
            return {
                "ok": False,
                "needs_confirmation": True,
                "confirmed": False,
                "error": "; ".join(conflicts),
                "demo": _demo_plan_record(demo_view),
                "next": "Call plan_request with this scenario. The published demo already sets those fields.",
            }
        if not input_mode:
            input_mode = fixed.get("input_mode")
        if not data_source:
            data_source = fixed.get("data_source")
        if not assay:
            assay = fixed.get("assay")
        if not goal:
            goal = fixed.get("goal")
        if not genome:
            genome = fixed.get("genome")
        compute = demo_view.get("compute") if isinstance(demo_view.get("compute"), dict) else {}
        shared = demo_view["configuration"].get("shared") if isinstance(demo_view["configuration"].get("shared"), dict) else {}
        recommend = demo_view.get("recommend_caller") if isinstance(demo_view.get("recommend_caller"), dict) else {}
        if not cell_line and recommend.get("cell_line"):
            cell_line = str(recommend["cell_line"])
        if not chroms and compute.get("chroms"):
            chroms = str(compute["chroms"])
        if not region and shared.get("region"):
            region = str(shared["region"])
        if n_tfs is None and compute.get("n_tfs"):
            n_tfs = float(compute["n_tfs"])
        if n_libraries is None and compute.get("n_libraries"):
            n_libraries = float(compute["n_libraries"])
        reads_from_manifest = False
        if n_reads is None and compute.get("n_reads"):
            n_reads = float(compute["n_reads"])
            scale = compute.get("library_scale") if isinstance(compute.get("library_scale"), dict) else {}
            reads_from_manifest = scale.get("status") == "present"
        if n_fragments is None and compute.get("n_fragments"):
            n_fragments = float(compute["n_fragments"])
        if n_barcodes is None and compute.get("n_barcodes"):
            n_barcodes = float(compute["n_barcodes"])
    data_source, supplied_genome, defaults_applied = apply_omitted_plan_defaults(
        input_mode=input_mode, data_source=data_source, genome=genome,
    )
    from .genome_refs import explicit_genome_build, genome_from_input_profile

    explicit = explicit_genome_build(supplied_genome) if supplied_genome else None
    invalid_genome = bool(supplied_genome) and explicit is None
    if explicit:
        genome = explicit
        genome_status = "confirmed"
    elif invalid_genome:
        genome = None
        genome_status = "unresolved"
    else:
        genome = genome_from_input_profile(input_profile)
        genome_status = "inferred" if genome else "unresolved"
    if caller:
        from .method_identity import canonical_method_id

        caller = canonical_method_id(str(caller).strip()) or str(caller).strip()
    missing: list[str] = []
    if input_mode not in INPUT_MODES:
        missing.append("input_mode: call again, or only evaluate existing footprints")
    if data_source not in DATA_SOURCES:
        missing.append("data_source: invalid (user_paths, encode_search, sra_search, or benchmark_template)")
    if not assay:
        missing.append("assay: DNase-seq, ATAC-seq, scATAC-seq, or deaminase-based assay")
    if goal not in GOALS:
        missing.append("goal: footprints only, plus motif, evaluate, or GWAS")
    if input_mode == "call_with_registry" and not caller:
        missing.append(_CALLER_MISSING)
    if input_mode == "evaluate_external_only" and goal == "footprint_only":
        missing.append("goal: with existing footprints, choose motif, evaluate, or GWAS")
    if genome not in {"hg38", "hg19", "mm39", "mm10"}:
        missing.append("genome: hg38, hg19, mm39, or mm10")
    caller_pending = bool(demo_view) and missing == [_CALLER_MISSING]
    if missing and not caller_pending:
        refused: dict[str, Any] = {
            "ok": False,
            "needs_confirmation": True,
            "confirmed": False,
            "genome": genome,
            "genome_status": genome_status,
            "missing": missing,
            "next": (
                "Ask for the missing requirements first. Do not configure the environment or download data. "
                "Call plan_request again once they are collected, and show the user the planned path."
            ),
        }
        if demo_view:
            refused["demo"] = _demo_plan_record(demo_view)
        return refused
    if caller and known_callers is not None and caller not in known_callers:
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": f"unknown caller {caller}",
            "known_callers": sorted(known_callers),
        }

    assert input_mode is not None and data_source is not None and goal is not None
    from .user_inputs import collect_user_inputs

    user_inputs = collect_user_inputs(
        assay=normalize_assay(assay) if assay else None,
        caller=caller,
        genome=genome,
        genome_status=genome_status,
        paths={
            "bam": bam or "",
            "cram": cram or "",
            "peaks": peaks or "",
            "fragments": fragments or "",
            "phenotype_table": phenotype_table or "",
            "sumstats": sumstats or "",
            "chip_bed": chip_bed or "",
            "footprint_bed": footprint_bed or "",
            "fastq_r1": fastq_r1 or "",
            "calling_track": calling_track or "",
        },
    )
    for key, value in (
        ("chroms", chroms),
        ("region", region),
        ("n_tfs", n_tfs),
        ("max_motifs", max_motifs),
        ("n_libraries", n_libraries),
        ("cell_line", cell_line),
        ("n_reads", n_reads),
        ("n_fragments", n_fragments),
        ("n_barcodes", n_barcodes),
        ("n_cut_sites", n_cut_sites),
    ):
        if value in (None, ""):
            continue
        user_inputs[key] = value
        sources = user_inputs.setdefault("sources", {})
        if isinstance(sources, dict):
            if key == "n_reads" and reads_from_manifest:
                sources[key] = "demo_dataset_manifest"
            else:
                sources[key] = "user_provided"
    demo_defaults = _flat_demo_defaults(demo_view)
    if not str(fragments or "").strip() and demo_defaults.get("fragments"):
        fragments = str(demo_defaults["fragments"])
        _record_input_path(user_inputs, "fragments", fragments, "demo_defaults")
    if not str(barcodes or "").strip() and demo_defaults.get("barcodes"):
        barcodes = str(demo_defaults["barcodes"])
        _record_input_path(user_inputs, "barcodes", barcodes, "demo_defaults")
    if str(fragments or "").strip():
        _record_input_path(user_inputs, "fragments", str(fragments), "user_provided")
    if str(barcodes or "").strip():
        _record_input_path(user_inputs, "barcodes", str(barcodes), "user_provided")
    if not str((user_inputs.get("paths") or {}).get("barcode_map") or "") and demo_defaults.get("barcode_map"):
        _record_input_path(user_inputs, "barcode_map", str(demo_defaults["barcode_map"]), "demo_defaults")
    if not str((user_inputs.get("paths") or {}).get("cell_class") or "") and demo_defaults.get("cell_class"):
        _record_input_path(user_inputs, "cell_class", str(demo_defaults["cell_class"]), "demo_defaults")
    if not user_inputs.get("cell_types") and demo_defaults.get("cell_types"):
        user_inputs["cell_types"] = list(demo_defaults["cell_types"])
    if user_inputs.get("min_cells") is None and demo_defaults.get("min_cells") is not None:
        user_inputs["min_cells"] = demo_defaults["min_cells"]
    mode = str(aggregation_mode or demo_defaults.get("mode") or "").strip()
    if str(barcodes or "").strip() and not mode:
        mode = "library"
    if mode:
        user_inputs["scatac_mode"] = mode.strip().lower().replace("_", "-")
        sources = user_inputs.setdefault("sources", {})
        if isinstance(sources, dict):
            if aggregation_mode:
                sources["scatac_mode"] = "user_provided"
            elif demo_defaults.get("mode"):
                sources["scatac_mode"] = "demo_defaults"
            else:
                sources["scatac_mode"] = "default_library"
    if isinstance(demo_view, dict) and str(demo_view.get("scenario") or "").strip():
        _record_demo_declaration(user_inputs, str(demo_view.get("scenario") or ""))
    stages = _stages(goal, input_mode, metrics_axis)
    recommendation: dict[str, Any] | None = None
    # strategy is the category. It does not name the method, and this call
    # does not measure image downloads until the user has named a caller.
    if demo_view and strategy and str(caller or "").strip():
        published = demo_view.get("recommend_caller") if isinstance(demo_view.get("recommend_caller"), dict) else {}
        compute = demo_view.get("compute") if isinstance(demo_view.get("compute"), dict) else {}
        paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
        recommendation = select_planned_caller(
            assay=str(published.get("assay") or assay or ""),
            strategy=str(strategy),
            goal=str(published.get("goal") or "balanced"),
            compute=str(published.get("compute") or "") or None,
            gpu_available=published.get("gpu_available") if "gpu_available" in published else None,
            cell_line=str(published.get("cell_line") or user_inputs.get("cell_line") or "") or None,
            n_reads=_stated_count(user_inputs.get("n_reads"), published.get("n_reads"), compute.get("n_reads")),
            n_fragments=_stated_count(user_inputs.get("n_fragments"), published.get("n_fragments"), compute.get("n_fragments")),
            n_barcodes=_stated_count(user_inputs.get("n_barcodes"), published.get("n_barcodes"), compute.get("n_barcodes")),
            n_cut_sites=_stated_count(user_inputs.get("n_cut_sites")),
            n_tfs=_stated_count(user_inputs.get("n_tfs"), published.get("n_tfs"), compute.get("n_tfs")),
            n_units=_prep_unit_count(user_inputs, str(published.get("assay") or assay or "")),
            max_wall_hours=max_wall_hours,
            max_mem_gb=max_mem_gb,
            call_peaks=not str(paths.get("peaks") or "").strip(),
        )
        suggested = str(recommendation.get("suggested_caller") or "").strip()
        explicit = str(caller or "").strip()
        if explicit and explicit != suggested:
            return _demo_caller_refusal(
                explicit=explicit,
                suggested=suggested,
                strategy=str(strategy),
                assay=str(published.get("assay") or assay or ""),
                recommendation=recommendation,
                demo=_demo_plan_record(demo_view),
            )
        if suggested:
            caller = suggested
            caller_pending = False
        else:
            return {
                "ok": False,
                "needs_confirmation": True,
                "confirmed": False,
                "error": str(recommendation.get("explanation") or "no caller satisfied the resource limits"),
                "recommendation": recommendation,
                "demo": _demo_plan_record(demo_view),
                "next": (
                    "The recommendation did not name one caller. "
                    "Do not start preparation or the footprint caller."
                ),
            }
    preparation = build_scatac_preparation(
        assay=normalize_assay(assay) if assay else None,
        caller=caller,
        fragments=str((user_inputs.get("paths") or {}).get("fragments") or ""),
        barcodes=str((user_inputs.get("paths") or {}).get("barcodes") or ""),
        peaks=str((user_inputs.get("paths") or {}).get("peaks") or ""),
        aggregation_mode=str(user_inputs.get("scatac_mode") or ""),
        n_fragments=_positive_count(user_inputs.get("n_fragments")),
        runs_root=_configured_runs_root(),
        barcode_map=str((user_inputs.get("paths") or {}).get("barcode_map") or ""),
        cell_types=list(user_inputs.get("cell_types") or []) if isinstance(user_inputs.get("cell_types"), list) else None,
        cell_class=str((user_inputs.get("paths") or {}).get("cell_class") or ""),
        min_cells=user_inputs.get("min_cells") if isinstance(user_inputs.get("min_cells"), int) else None,
    )
    stages = _merge_prep_stages(stages, preparation)
    steps = _setup_steps(
        input_mode=input_mode,
        data_source=data_source,
        caller=caller,
        stages=stages,
        assay=normalize_assay(assay) if assay else None,
        genome=genome,
        user_inputs=user_inputs,
    )
    estimates = _step_estimates({
        "caller": caller,
        "assay": normalize_assay(assay),
        "genome": genome,
        "data_source": data_source,
        "stages": stages,
        "setup_steps": steps,
        "user_inputs": user_inputs,
        "preparation": preparation,
    })
    steps = list(estimates.pop("resolved_setup_steps", steps))
    plan = {
        "input_mode": input_mode,
        "data_source": data_source,
        "assay": normalize_assay(assay),
        "goal": goal,
        "caller": caller,
        "genome": genome,
        "genome_status": genome_status,
        "metrics_axis": metrics_axis,
        "stages": stages,
        "motif_stage": (
            "motif_import"
            if caller and "motif" in stages and not _motif_uses_fimo(caller)
            else ("motif" if "motif" in stages else None)
        ),
        "setup_steps": steps,
        "setup_tools": [step["tool"] for step in steps],
        "user_inputs": user_inputs,
        "step_estimates": estimates,
        "strategy": str(strategy).strip() or None,
        "runs_root": _configured_runs_root() or None,
    }
    if recommendation:
        basis = recommendation.get("resource_basis") if isinstance(recommendation.get("resource_basis"), dict) else {}
        if isinstance(estimates, dict):
            prep_hours = estimates.get("preparation_hours")
            prep_mem = estimates.get("preparation_peak_mem_gb")
            if isinstance(prep_hours, (int, float)):
                basis["preparation_wall_hours"] = prep_hours
            elif preparation and preparation.get("steps"):
                basis["preparation_wall_hours"] = None
            if isinstance(prep_mem, (int, float)):
                basis["preparation_peak_mem_gb"] = prep_mem
            elif preparation and preparation.get("steps"):
                basis["preparation_peak_mem_gb"] = None
            wall = basis.get("caller_wall_hours")
            units = int(basis.get("n_units") or 0) or 1
            if isinstance(wall, (int, float)) and isinstance(basis.get("preparation_wall_hours"), (int, float)):
                basis["total_wall_hours"] = round(float(wall) * units + float(basis["preparation_wall_hours"]), 4)
            if isinstance(basis.get("caller_peak_mem_gb"), (int, float)) and isinstance(basis.get("preparation_peak_mem_gb"), (int, float)):
                basis["total_peak_mem_gb"] = max(float(basis["caller_peak_mem_gb"]), float(basis["preparation_peak_mem_gb"]))
        recommendation["resource_basis"] = basis
        plan["recommendation"] = recommendation
    if preparation:
        if isinstance(estimates, dict):
            preparation["estimated_hours"] = estimates.get("preparation_hours")
        plan["preparation"] = preparation
        if preparation.get("out_name"):
            plan["out_name"] = str(preparation["out_name"])
        if preparation.get("units"):
            plan["units"] = _autopilot_units(plan, preparation)
    matched = _demo_for_plan(
        {
            "assay": normalize_assay(assay),
            "genome": genome,
            "data_source": data_source,
        },
        user_inputs,
    )
    if matched and matched.get("scenario"):
        plan["demo_scenario"] = matched["scenario"]
        plan["demo_packages"] = list(matched.get("packages") or [])
    if demo_view:
        compute = demo_view.get("compute") if isinstance(demo_view.get("compute"), dict) else {}
        if isinstance(compute.get("library_scale"), dict):
            plan["library_scale"] = compute["library_scale"]
        plan["demo"] = _demo_plan_record(demo_view)
        if not plan.get("demo_scenario"):
            plan["demo_scenario"] = demo_view.get("scenario")
    if defaults_applied:
        plan["defaults_applied"] = defaults_applied
    if plan.get("demo_scenario"):
        from .demo_packages import declared_demo_inputs

        plan["parameters"] = declared_demo_inputs({**plan, "user_inputs": user_inputs})
    _attach_direct_inputs(
        plan,
        user_inputs,
        str((demo_view or {}).get("scenario") or plan.get("demo_scenario") or ""),
    )
    if isinstance(plan.get("recommendation"), dict):
        basis = plan["recommendation"].setdefault("resource_basis", {})
        if isinstance(basis, dict):
            basis["inputs_after_preparation"] = _recommendation_inputs(plan)
        plan["recommendation"]["inputs_after_preparation"] = _recommendation_inputs(plan)

    _attach_chromosome_plan(
        plan,
        bam=bam,
        peaks=peaks,
        genome=genome,
        genome_status=genome_status,
        caller=caller,
        chroms=chroms,
    )

    if caller_pending:
        pending: dict[str, Any] = {
            "ok": not confirm,
            "needs_confirmation": True,
            "confirmed": False,
            "plan": plan,
            "user_inputs": user_inputs,
            "next": _DEMO_CALLER_NEXT,
        }
        if confirm:
            pending["error"] = _CALLER_MISSING
            return _front_continuation(pending)
        from .estimate_table import attach_estimate_table

        return _front_continuation(attach_estimate_table(_with_execution_question(pending)))

    if not confirm:
        from .estimate_table import attach_estimate_table

        payload: dict[str, Any] = {
            "ok": True,
            "needs_confirmation": True,
            "confirmed": False,
            "plan": plan,
            "user_inputs": user_inputs,
            "next": (
                (
                    "The method is chosen. Show step_schedule.markdown_table. "
                    "Environment setup and preprocessing are two different major steps, "
                    "then each later major step that will run, each with its estimated time. "
                    "Show step_schedule.detail_markdown_table for the steps under those major steps. "
                    "Do not list a step that is already finished or will be skipped. "
                    "The Overall progress bar uses those same hours as its weights. "
                    "Do not confirm until the user has seen that table. "
                )
                if plan.get("caller")
                else
                "Show the user the planned path, setup_steps, estimate_table.markdown_table (the sign-off total), "
                "and the numbers in step_estimates. "
            ) + (
                "The genome must already be confirmed by the user. Do not run setup_steps before they agree. "
                "If the genome or data source was not given, ask first. Do not write hg38 or benchmark_template."
            ),
        }
        if defaults_applied:
            payload["defaults_applied"] = defaults_applied
        from .context_manager import bound_resolution
        from .task_plan import stage_request_plan

        if str((bound_resolution() or {}).get("context_handle") or "").strip():
            staged = stage_request_plan(plan, confirm=False)
            payload["task_plan"] = staged
            payload["executes"] = False
            if staged.get("ok"):
                payload["task_id"] = staged.get("task_id")
                payload["plan_revision"] = staged.get("plan_revision")
                plan["plan_revision"] = staged.get("plan_revision")
                plan["task_id"] = staged.get("task_id")
        return _front_continuation(attach_estimate_table(_with_execution_question(payload)))
    if genome_status != "confirmed":
        return {
            "ok": False,
            "needs_confirmation": True,
            "confirmed": False,
            "plan": plan,
            "genome": genome,
            "genome_status": genome_status,
            "error": "genome must be confirmed by the user before confirm=True",
            "next": "Put the inferred candidates in the question table. After the user confirms, pass that genome to plan_request(confirm=True).",
        }
    plan = {**plan, "confirmed": True}
    from .task_plan import stage_request_plan

    staged = stage_request_plan(plan, confirm=True)
    if not staged.get("ok"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "confirmed": False,
            "stored": False,
            "error": staged.get("error"),
            "detail": staged.get("detail"),
            "context_handle": staged.get("context_handle"),
            "task_id": staged.get("task_id"),
            "plan": plan,
            "task_plan": staged,
            "executes": False,
            "next": "Open a context, create or resume a task, then confirm the plan again. Execution has not started.",
        }
    plan = {
        **plan,
        "task_id": staged.get("task_id"),
        "plan_revision": staged.get("frozen_plan_revision"),
        "frozen_plan_revision": staged.get("frozen_plan_revision"),
    }
    from .estimate_table import attach_estimate_table

    out: dict[str, Any] = {
        "ok": True,
        "needs_confirmation": False,
        "confirmed": True,
        "stored": False,
        "saved_on_context": _remember_confirmed(plan),
        "plan": plan,
        "plan_order": _confirmed_plan_order(plan),
        "next": _confirmed_run_next(plan),
    }
    if defaults_applied:
        out["defaults_applied"] = defaults_applied
    return _front_continuation(attach_estimate_table(_with_execution_question(out)))


def _confirmed_plan_order(plan: dict[str, Any]) -> str:
    from .workflow_progress import confirmed_plan_order

    return confirmed_plan_order(plan)


def _confirmed_run_next(plan: dict[str, Any]) -> str:
    order = _confirmed_plan_order(plan)
    tools = [str(name) for name in (plan.get("setup_tools") or [])]
    first = tools[0] if tools else ""
    scenario = str(plan.get("demo_scenario") or "")
    if first == "prepare_demo" and scenario:
        return (
            f"The plan is confirmed. Preparation has not started. "
            f"Caller execution has not started. A report has not been published. "
            f"Call prepare_demo with scenario {scenario} and the same context_handle. "
            f"The confirmed plan is saved for that context, so request_plan does not need to be repeated. "
            f"Do not call list_demo_packages or recommend_caller again. "
            f"A missing work directory blocks submit_job later. It does not block prepare_demo. "
            f"After preparation, the order is: {order}."
        )
    return (
        f"The confirmed plan runs in this order: {order}. "
        "Pass this plan as request_plan on later tool calls when no context_handle saved it. "
        "Environment setup and preprocessing are two different segments, and both come before calling. "
        "Once it starts, later phases continue in that order until the run errors or the report is written. "
        "Do not tell the user the run stops when installation finishes."
    )


_RUN_CARD_STAGES = (
    ("caller", "footprint calling"),
    ("motif", "motif annotation"),
    ("motif_import", "motif annotation"),
    ("evaluate", "footprint evaluation"),
    ("mpbs_peak", "peak MPBS"),
    ("finemapping", "fine-mapping"),
    ("ldsc", "LDSC"),
    ("gchromvar", "g-chromVAR"),
)
_LEFT_OUT = (
    ("motif", "motif annotation"),
    ("evaluate", "footprint evaluation"),
    ("ldsc", "LDSC"),
    ("gchromvar", "g-chromVAR"),
)
_RANK_GOALS = {
    "balanced", "accuracy", "robustness", "speed", "memory",
    "accuracy_only", "robustness_only", "speed_only", "memory_only",
}


def _english_list(items: list[str]) -> str:
    if not items:
        return "none"
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + ", and " + items[-1]


def _comma_int(value: Any) -> str:
    return f"{int(value):,}"


def _plan_maps(plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    params = plan.get("parameters") if isinstance(plan.get("parameters"), dict) else {}
    paths = inputs.get("paths") if isinstance(inputs.get("paths"), dict) else {}
    return inputs, params, paths


def _first_text(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _caller_phrase(plan: dict[str, Any]) -> str:
    caller = _first_text(plan.get("caller")) or "not chosen"
    rec = plan.get("recommendation") if isinstance(plan.get("recommendation"), dict) else {}
    strategy = _first_text(rec.get("strategy"))
    if not strategy and caller != "not chosen":
        try:
            from .config import load_config
            from .registry import get_caller
            from .user_methods import load_effective_registry

            info = get_caller(load_effective_registry(load_config()), caller)
            strategy = _first_text(info.get("strategy"))
        except Exception:
            strategy = ""
    shown = caller
    if caller != "not chosen":
        from .method_identity import display_name as method_display_name

        shown = method_display_name(caller)
    rank = _first_text(rec.get("goal"), rec.get("objective")).lower()
    bits = [part for part in (strategy, f"{rank} ranking" if rank in _RANK_GOALS else "") if part]
    if caller != "not chosen" and bits:
        return f"{shown} ({', '.join(bits)})"
    return shown


def _genome_phrase(plan: dict[str, Any]) -> str:
    genome = _first_text(plan.get("genome"))
    status = _first_text(plan.get("genome_status"))
    if plan.get("demo_scenario") and genome:
        return f"{genome}, fixed by this demo"
    if genome and status == "confirmed":
        return genome
    if genome:
        return f"{genome}, not confirmed"
    return "not set"


def _library_phrase(plan: dict[str, Any], inputs: dict[str, Any], params: dict[str, Any]) -> str:
    scale = plan.get("library_scale") if isinstance(plan.get("library_scale"), dict) else {}
    assay = _first_text(plan.get("assay"))
    cell = _first_text(inputs.get("cell_line"), params.get("cell_line"))
    parts: list[str] = []
    counts = (
        ("n_reads", "reads", "reads"),
        ("n_fragments", "fragments", "fragments"),
        ("n_barcodes", "barcodes", "cells"),
    )
    for key, label, scale_unit in counts:
        raw = inputs.get(key)
        if raw in (None, ""):
            raw = params.get(key)
        if raw in (None, "") and key == "n_reads":
            raw = scale.get("n_reads")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or float(raw) <= 0:
            continue
        text = f"{_comma_int(raw)} {label}"
        try:
            from .resource_engine.scale_reference import full_library_scale

            ref = full_library_scale(assay, cell or None)
        except Exception:
            ref = None
        if isinstance(ref, dict) and str(ref.get("unit") or "") == scale_unit and float(ref.get("n") or 0) > 0:
            pct = 100.0 * float(raw) / float(ref["n"])
            whose = f" {cell}" if cell else ""
            if pct >= 1:
                share = f"about {pct:.0f}%"
            elif pct >= 0.1:
                share = f"about {pct:.1f}%"
            else:
                share = "under 0.1%"
            text += f", {share} of the published full{whose} library"
        parts.append(text)
    return "; ".join(parts) if parts else "not counted"


def _shift_phrase(assay: str, pre: str) -> str:
    from .registry import normalize_assay

    token = pre.strip()
    tn5 = normalize_assay(assay) in {"ATAC-seq", "scATAC", "deaminase"}
    if token in {"0", "raw"}:
        if tn5:
            return "raw BAM (pre_shifted 0), so +4/−5 is applied once"
        return "pre_shifted 0"
    if token == "4/-5":
        return "already shifted +4/−5 (pre_shifted 4/-5), so it is not shifted again"
    if token == "4/-4":
        return "pre_shifted 4/-4"
    if not token:
        return "not set"
    return f"pre_shifted {token}"


def _peaks_phrase(inputs: dict[str, Any], params: dict[str, Any], paths: dict[str, Any]) -> str:
    source = _first_text(inputs.get("peaks_source"), params.get("peaks_source")).lower()
    peaks = _first_text(paths.get("peaks"), params.get("peaks"))
    if source == "macs2":
        return "MACS2 on the alignment, not a supplied peak file"
    if source == "internal":
        return "called inside the caller, not supplied"
    if source == "supply" or peaks:
        return "supplied narrowPeak, not called in this plan"
    return "not set"


def _motif_phrase(plan: dict[str, Any], inputs: dict[str, Any], params: dict[str, Any], stages: set[str]) -> str:
    if not stages & {"motif", "motif_import"}:
        return "not in this plan"
    names = params.get("tfs") if isinstance(params.get("tfs"), list) else None
    if not names and plan.get("demo_scenario"):
        from .demo_packages import DEMO_TF_NAMES

        names = list(DEMO_TF_NAMES)
    if names:
        return ", ".join(str(name) for name in names if str(name).strip())
    count = inputs.get("n_tfs")
    if count in (None, ""):
        count = params.get("n_tfs", params.get("max_motifs"))
    if isinstance(count, (int, float)) and not isinstance(count, bool) and count > 0:
        return f"{int(count)} motifs"
    return "motif annotation, names not set"


def _stage_phrase(plan: dict[str, Any], stages: list[str]) -> str:
    seen: list[str] = []
    labels = dict(_RUN_CARD_STAGES)
    for stage in stages:
        label = labels.get(str(stage))
        if label and label not in seen:
            seen.append(label)
    preparation = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    if preparation.get("steps") and "preparation" not in seen:
        seen.insert(0, "preparation")
    if not seen:
        return "not set"
    if len(seen) == 1:
        return seen[0]
    return ", then ".join(seen)


def _left_out_phrase(plan: dict[str, Any], stages: set[str]) -> str:
    missing = [label for key, label in _LEFT_OUT if key not in stages and label not in stages]
    # motif_import satisfies motif annotation
    if "motif_import" in stages:
        missing = [label for label in missing if label != "motif annotation"]
    if str(plan.get("goal") or "") != "gwas_full":
        missing.append("full GWAS")
    # keep order and drop duplicates
    ordered: list[str] = []
    for label in missing:
        if label not in ordered:
            ordered.append(label)
    return _english_list(ordered)


def build_what_this_run_is(plan: dict[str, Any]) -> dict[str, Any]:
    """The run card shown before confirmation. Demo and other plans use the same rows."""
    inputs, params, paths = _plan_maps(plan)
    stages = [str(item) for item in (plan.get("stages") or [])]
    stage_set = set(stages)
    assay = _first_text(plan.get("assay")) or "not set"
    cell = _first_text(inputs.get("cell_line"), params.get("cell_line")) or "not set"
    region = _first_text(inputs.get("region"), params.get("region"), inputs.get("chroms"), params.get("chroms")) or "not set"
    pre = _first_text(inputs.get("pre_shifted"), params.get("pre_shifted"))
    rows = [
        ("Caller", _caller_phrase(plan)),
        ("Assay", assay),
        ("Genome", _genome_phrase(plan)),
        ("Cell line", cell),
        ("Region", region),
        ("Library", _library_phrase(plan, inputs, params)),
        ("Shift", _shift_phrase(assay, pre)),
        ("Peaks", _peaks_phrase(inputs, params, paths)),
        ("Motifs", _motif_phrase(plan, inputs, params, stage_set)),
        ("Stages", _stage_phrase(plan, stages)),
        ("Left out", _left_out_phrase(plan, stage_set)),
    ]
    lines = ["| Item | Value |", "| --- | --- |"]
    lines.extend(f"| {label} | {value} |" for label, value in rows)
    return {
        "title": "What this run is",
        "rows": [{"item": label, "value": value} for label, value in rows],
        "markdown_table": "\n".join(lines),
    }


def _front_continuation(payload: dict[str, Any]) -> dict[str, Any]:
    """Put one short next-step record before the large plan body."""
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    tools = [str(name) for name in (plan.get("setup_tools") or [])]
    first = tools[0] if tools else ""
    scenario = str(plan.get("demo_scenario") or "")
    confirmed = bool(payload.get("confirmed") and plan.get("confirmed"))
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    scale = plan.get("library_scale") if isinstance(plan.get("library_scale"), dict) else {}
    continuation = {
        "plan_confirmed": confirmed,
        "preparation": "not_started",
        "execution": "not_started",
        "report": "not_started",
        "next_tool": (
            "prepare_demo" if confirmed and first == "prepare_demo"
            else ("recommend_caller" if scenario and not confirmed else first or None)
        ),
        "scenario": scenario or None,
        "caller": plan.get("caller"),
        "assay": plan.get("assay"),
        "genome": plan.get("genome"),
        "n_reads": inputs.get("n_reads"),
        "scale_unit": scale.get("unit"),
        "blocks_next_tool": False if first == "prepare_demo" else bool(payload.get("needs_input")),
    }
    rest = {key: value for key, value in payload.items() if key != "continuation"}
    out = {"continuation": continuation, **rest}
    if plan:
        from .confirmation_policy import input_download_pending, user_confirmation_steps

        pending = [] if confirmed else input_download_pending(plan)
        early = [row for row in pending if str(row.get("kind") or "") == "demo"]
        presented = user_confirmation_steps(
            download_pending=bool(early),
            confirmed=confirmed,
        )
        presented["download_pending"] = early
        if early and not confirmed:
            continuation["next_tool"] = "prepare_demo" if scenario else "install_demo_package"
            continuation["blocks_next_tool"] = True
            continuation["download_pending"] = early
        out["user_confirmations"] = presented
        card = build_what_this_run_is(plan)
        out["what_this_run_is"] = card
        from .question_ledger import question_table_markdown, tables_from_plan

        table_a, table_b = tables_from_plan(plan)
        out["table_a"] = table_a
        out["table_b"] = table_b
        out["table_a_markdown"] = question_table_markdown(table_a)
        out["table_b_markdown"] = question_table_markdown(table_b, extra=True)
        if not confirmed:
            rule = str(presented.get("rule") or "")
            previous = str(out.get("next") or "")
            if rule and rule not in previous:
                previous = f"{previous} {rule}".strip()
            show = (
                "Show what_this_run_is.markdown_table every time, before the user decides. "
                "The title is What this run is. Keep every row. "
                "Rewrite the row labels in the user's language. "
                "Then show downloads_and_prep.markdown_table. "
                "Environment setup and preprocessing are two different major steps. "
                "setup_steps, downloads_and_prep, and the step schedule list only steps that will run. "
                "A step that is already finished or will be skipped is not listed. "
                "The plan is complete only when that same turn also shows the Q question table "
                "(Table A, every Q1–Q21 row) and the E question table (Table B, every E row or an empty table), "
                "demo or not. Then stop. The user decides whether to confirm execution or to change the plan."
            )
            if show not in previous:
                previous = f"{previous} {show}".strip()
            out["next"] = previous
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    prep = estimates.get("downloads_and_prep") if isinstance(estimates.get("downloads_and_prep"), dict) else None
    if prep:
        out["downloads_and_prep"] = prep
    return out


def _attach_chromosome_plan(
    plan: dict[str, Any],
    *,
    bam: str | None,
    peaks: str | None,
    genome: str | None,
    genome_status: str,
    caller: str | None,
    chroms: str | None,
) -> None:
    """Attach a local chromosome report. Does not change confirmation."""
    from .chromosome_gate import check_local_inputs

    confirmation = "confirmed" if genome_status == "confirmed" else (
        "inferred" if genome_status == "inferred" else "missing"
    )
    report = check_local_inputs(
        genome=genome,
        genome_confirmation=confirmation,
        bam=bam,
        peaks=peaks,
        caller=caller,
        requested_chromosomes=chroms,
        require_reference=True,
    )
    if report:
        plan["chromosome_compatibility"] = report
        aliases = report.get("chromosome_aliases_resolved") or []
        renames = [
            row for row in aliases
            if isinstance(row, dict) and row.get("original_name") != row.get("canonical_name")
        ]
        if renames:
            plan["chromosome_format_plan"] = {
                "action": "convert",
                "target": "reference",
                "renames": renames,
            }


def _remember_confirmed(plan: dict[str, Any]) -> bool:
    from .context_manager import bound_resolution, save_confirmed_plan

    found = bound_resolution() or {}
    handle = str(found.get("context_handle") or "").strip()
    if not handle:
        return False
    return save_confirmed_plan(handle, plan)


def _with_execution_question(payload: dict[str, Any]) -> dict[str, Any]:
    """Tell the caller to ask when submission and workdir are still the local default."""
    try:
        from .config import load_config
        from .execution_session import open_execution_question

        pending = open_execution_question(load_config())
    except Exception:
        return payload
    if not pending:
        return payload
    out = dict(payload)
    out["execution_choice"] = pending
    out["missing"] = list(pending["missing"])
    previous = str(out.get("next") or "")
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    first = ""
    tools = plan.get("setup_tools")
    if isinstance(tools, list) and tools:
        first = str(tools[0])
    if first == "prepare_demo":
        out["needs_input"] = False
        out["preparation_blocked"] = False
        out["next"] = (
            f"{previous} The work directory question is for submit_job later. "
            "It does not block prepare_demo."
        )
        return out
    out["needs_input"] = True
    out["next"] = pending["question"] if not previous else f"{pending['question']}{previous}"
    return out


_PULL_IMAGE_TOOL_ALIASES = frozenset({
    "pull_images_for_caller",
    "pull_container_image_keys",
})


def demo_switch_block(
    *,
    scenario: str | None = None,
    package: str | None = None,
    plan: dict[str, Any] | None = None,
    confirm_download: bool = False,
) -> dict[str, Any] | None:
    """Refuse a demo install until this call names that scenario.

    ``plan_request(scenario=...)`` records the workload and lists
    ``prepare_demo`` in ``setup_steps``. A full run waits for
    ``confirm=True``. ``confirm_download=True`` installs only the missing
    demo inputs before that sign-off, so later judgment and estimates can
    use the files. After the plan is confirmed, only that scenario's
    packages may be installed. ``plan`` is this call's plan; nothing is
    read from an earlier call.
    """
    active = _visible_plan(plan)
    if confirm_download and (active is None or not active.get("confirmed")):
        from .demo_packages import PACKAGE_NAMES, SCENARIO_NAMES

        if scenario and str(scenario) not in SCENARIO_NAMES:
            return {
                "ok": False,
                "error": f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIO_NAMES)}",
            }
        if package and str(package) not in PACKAGE_NAMES:
            return {
                "ok": False,
                "error": f"unknown package {package!r}; choose from {', '.join(PACKAGE_NAMES)}",
            }
        if not scenario and not package:
            return {
                "ok": False,
                "error": "name the demo scenario or package to download",
            }
        return None
    if active is None or not active.get("confirmed"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": (
                "the user's requirements are not confirmed, so the demo package cannot be installed"
            ),
            "blocked_tool": "prepare_demo" if scenario else "install_demo_package",
            "next": (
                "If demo packages are not on disk, ask permission to download "
                "them, then call prepare_demo or install_demo_package with "
                "confirm_download=True. That download does not confirm the plan. "
                "After those files are on disk, rank callers and show the complete "
                "plan. A full install without confirm_download waits for "
                "plan_request(confirm=True)."
            ),
        }
    chosen = str(active.get("demo_scenario") or "")
    packages = list(active.get("demo_packages") or [])
    if not chosen:
        return {
            "ok": False,
            "error": "the confirmed plan is not a demo scenario, so it cannot be switched to installing demo packages.",
            "next": (
                "Fill what setup_steps still needs. If setup has stopped, report stopped_at, "
                "then continue not_run in the original order."
            ),
        }
    if scenario and scenario != chosen:
        return {
            "ok": False,
            "error": f"the confirmed demo is {chosen} and cannot be changed to {scenario}",
            "demo_scenario": chosen,
            "demo_packages": packages,
            "next": f"continue the {chosen} packages: {', '.join(packages)}. Do not change the scenario.",
        }
    if package and package not in packages:
        return {
            "ok": False,
            "error": f"{package} is not in the confirmed demo {chosen}",
            "demo_scenario": chosen,
            "demo_packages": packages,
            "next": f"install only the {chosen} packages: {', '.join(packages)}.",
        }
    return None


def setup_gate(
    tool: str,
    *,
    stage: str | None = None,
    caller: str | None = None,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Block setup, download, prepare, and downstream until this call's plan allows them."""
    from .confirmation_policy import asks

    if not asks("request_plan"):
        return None
    if tool in _PULL_IMAGE_TOOL_ALIASES:
        tool = "pull_container_images"
    active = _visible_plan(plan)
    if active is None:
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "the user's requirements are not confirmed, so the environment cannot be configured and data cannot be downloaded",
            "blocked_tool": tool,
            "next": (
                "Confirm input_mode, data source, assay, genome, goal, and caller first. "
                "plan_request returns the plan. Pass that plan as request_plan on the tool call. "
                "The server does not keep it."
            ),
        }
    if active.get("open"):
        return None
    allowed = set(active.get("setup_tools") or [])
    if tool == "prepare_run":
        if tool not in allowed:
            return _off_path(tool, active)
        planned = active.get("caller")
        if caller and planned and caller != planned:
            return {
                "ok": False,
                "error": f"the confirmed method is {planned}; do not prepare {caller} directly",
                "plan": {k: active.get(k) for k in ("input_mode", "caller", "goal", "assay")},
            }
        return None
    if tool == "run_downstream":
        if tool not in allowed:
            return _off_path(tool, active)
        group = _STAGE_GROUP.get(stage or "", stage or "")
        stages = set(active.get("stages") or [])
        if group and group not in stages and (stage or "") not in stages:
            return {
                "ok": False,
                "error": f"the confirmed path does not include {stage}",
                "stages": list(active.get("stages") or []),
            }
        return None
    if tool == "submit_job":
        return None
    if tool not in allowed:
        return _off_path(tool, active)
    return None


def _off_path(tool: str, plan: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "ok": False,
        "error": f"{tool} is not on the confirmed plan path",
        "setup_steps": (plan or {}).get("setup_steps") or [],
        "next": "Configure and download only what this path needs.",
    }
