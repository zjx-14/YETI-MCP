"""Full-task progress across setup → preprocess → compute → figures → report."""

from __future__ import annotations

from typing import Any

from .job_health import _clamp_pct
from .job_resources import format_duration
from .request_plan import autopilot_plan_path, current_request_plan

PHASE_LABELS: dict[str, str] = {
    "setup": "Setup",
    "preprocess": "Preprocess",
    "scatac_pseudobulk": "scATAC-seq pseudobulk",
    "peaks": "Peak calling",
    "peaks_optional": "Peak calling",
    "caller": "Calling",
    "motif": "Motif annotation",
    "motif_import": "Motif import",
    "evaluate": "Footprint evaluate",
    "genetic": "Genetic enrichment",
    "figures": "Figures",
    "report": "Report",
}

# Setup tools that keep running as their own job after the setup record is done.
# They stay on the same bar as the rest of the plan.
REFERENCE_STEPS: dict[str, str] = {
    "build_peakseq_mapdir": "PeakSeq mappability",
    "ensure_hint_rgtdata": "RGT-HINT rgtdata",
    "bootstrap_scprinter_offline_cache": "scPrinter cache",
    "ensure_scprinter_cache": "scPrinter cache",
    "fetch_benchmark_data": "Benchmark download",
    "search_then_download": "Sample download",
    "ensure_fimo": "FIMO",
    "stage_benchmark_fimo_cache": "FIMO cache",
    "stage_benchmark_reference_set": "Reference set",
    "stage_benchmark_chip_unions": "ChIP unions",
}
PHASE_LABELS.update(REFERENCE_STEPS)

# Slurm stage name written on the job, and the plan tool it belongs to.
JOB_STAGE_TO_TOOL = {
    "peakseq_mapdir": "build_peakseq_mapdir",
    "hint_rgtdata": "ensure_hint_rgtdata",
}

REFERENCE_HOURS = {
    "build_peakseq_mapdir": 1.0,
    "ensure_hint_rgtdata": 2.0,
    "bootstrap_scprinter_offline_cache": 0.5,
    "ensure_scprinter_cache": 0.5,
    "fetch_benchmark_data": 1.0,
    "search_then_download": 1.0,
    "ensure_fimo": 0.25,
    "stage_benchmark_fimo_cache": 1.0,
    "stage_benchmark_reference_set": 1.0,
    "stage_benchmark_chip_unions": 1.0,
}

_EVALUATE_STAGES = frozenset({"evaluate", "mpbs_peak"})
_GENETIC_STAGES = frozenset({"ldsc", "gchromvar", "finemapping"})
_MOTIF_STAGES = frozenset({"motif", "motif_import", "footprint_consensus", "unannotated_consensus"})

_DEFAULT_PREP_HOURS_PER_STEP = 0.5
_FIGURES_HOURS = 0.35
_REPORT_HOURS = 0.08


def tool_for_job_stage(stage: str | None) -> str:
    """Plan tool for a job stage. An empty string means this is not a reference job."""
    raw = str(stage or "").strip()
    if not raw:
        return ""
    mapped = JOB_STAGE_TO_TOOL.get(raw, "")
    if mapped:
        return mapped
    return raw if raw in REFERENCE_STEPS else ""


def attach_job_stage(plan: dict[str, Any] | None, progress: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the running job's stage on the plan that the single bar walks."""
    plan = dict(plan or {})
    progress = progress if isinstance(progress, dict) else {}
    tool = tool_for_job_stage(progress.get("stage"))
    if tool:
        steps = [dict(step) for step in (plan.get("setup_steps") or []) if isinstance(step, dict)]
        if not any(str(step.get("tool") or "") == tool for step in steps):
            steps.append({"tool": tool})
        plan["setup_steps"] = steps
    if not plan.get("stages") and progress.get("workflow_stages"):
        plan["stages"] = list(progress["workflow_stages"])
    if not plan.get("goal") and progress.get("goal"):
        plan["goal"] = progress["goal"]
    if tool or plan.get("goal") or plan.get("stages"):
        plan["confirmed"] = True
    return plan


def present_full_bars(
    *,
    plan: dict[str, Any] | None,
    setup_doc: dict[str, Any] | None = None,
    setup_bars: dict[str, Any] | None = None,
    job_bars: dict[str, Any] | None = None,
    job_state: str | None = None,
    job_stage: str | None = None,
    job_id: str | None = None,
    run_dir: str | None = None,
    job_elapsed_hours: float | None = None,
) -> dict[str, Any]:
    """The bar labeled Overall progress is the confirmed plan, not one segment of it.

    Setup and job checks keep their own numbers. Those numbers feed this bar.
    A reference job such as PeakSeq mappability is one of the plan steps.
    With no confirmed goal or stage list, the setup bars are returned as they are.
    """
    plan = attach_job_stage(plan, {"stage": job_stage})
    recorded = bool(plan.get("confirmed") or plan.get("goal") or plan.get("stages"))
    if not recorded:
        return setup_bars or {}
    return build_workflow_bars(
        plan=plan,
        setup_doc=setup_doc,
        setup_bars=setup_bars,
        job_bars=job_bars,
        job_state=job_state,
        job_stage=job_stage,
        job_id=job_id,
        run_dir=run_dir,
        job_elapsed_hours=job_elapsed_hours,
    )


def _has_plan_scope(plan: dict[str, Any] | None) -> bool:
    if not isinstance(plan, dict):
        return False
    if str(plan.get("goal") or "").strip():
        return True
    stages = plan.get("stages")
    return isinstance(stages, list) and any(str(item).strip() for item in stages)


def _read_plan_file(ex: Any, path: str) -> dict[str, Any] | None:
    if not path or not ex.path_exists(path):
        return None
    res = ex.read_file(path, max_bytes=None)
    if not res.ok or not res.stdout.strip():
        return None
    import json

    try:
        body = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def _plan_recorded_on_setup(cfg: Any, ex: Any) -> dict[str, Any]:
    """Goal and stages written into ``setup_progress.json`` when setup started."""
    from .setup_progress import SetupProgressWriter

    doc = SetupProgressWriter(cfg, ex).load()
    nested = doc.get("plan") if isinstance(doc, dict) else None
    return nested if isinstance(nested, dict) else {}


def load_plan_for_workflow(cfg: Any, ex: Any) -> dict[str, Any]:
    """Confirmed plan, then the host copy, then the copy stored with setup.

    A new process does not keep the in-memory plan. The setup file is on the
    execution host and still has ``goal`` and ``stages`` after that.
    """
    from .task_continuation import bound_task_id

    memory = current_request_plan()
    if _has_plan_scope(memory):
        return memory if isinstance(memory, dict) else {}
    if not bound_task_id():
        return {}
    root = str(getattr(cfg, "runs_root", "") or "")
    stored = _read_plan_file(ex, autopilot_plan_path(root, bound_task_id()))
    if _has_plan_scope(stored):
        return stored or {}
    recorded = _plan_recorded_on_setup(cfg, ex)
    if _has_plan_scope(recorded):
        base = dict(stored or {})
        for key, value in recorded.items():
            if value not in (None, "", []):
                base[key] = value
        base["confirmed"] = True
        return base
    return stored if isinstance(stored, dict) else {}


def phase_label(pid: str, plan: dict[str, Any] | None = None) -> str:
    """Name one phase the way the confirmed plan describes that work.

    Motif-agnostic calling is followed by Motif annotation. A motif-informed
    caller already scored the motifs, so the later step only organizes them.
    """
    if pid == "motif" and str((plan or {}).get("motif_stage") or "") == "motif_import":
        return PHASE_LABELS["motif_import"]
    return PHASE_LABELS.get(pid, pid)


def confirmed_plan_order(plan: dict[str, Any] | None) -> str:
    """User-facing order. Environment setup and preprocessing are separate."""
    est = (plan or {}).get("step_estimates") if isinstance(plan, dict) else None
    if isinstance(est, dict):
        from .estimate_table import build_step_schedule

        names = [
            str(row.get("name") or "")
            for row in (build_step_schedule(est).get("major_rows") or [])
            if isinstance(row, dict) and row.get("name")
        ]
        if names:
            return " → ".join(names)
    return " → ".join(phase_label(name, plan) for name in phases_in_scope(plan))


def _locked_schedule(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Step rows signed with the plan. Empty when that table was not kept."""
    est = (plan or {}).get("step_estimates") if isinstance((plan or {}).get("step_estimates"), dict) else {}
    locked = est.get("locked_steps") if isinstance(est, dict) else None
    if not isinstance(locked, list):
        return []
    return [row for row in locked if isinstance(row, dict)]


def _schedule_ids(plan: dict[str, Any] | None) -> set[str]:
    found: set[str] = set()
    for row in _locked_schedule(plan):
        for key in ("id", "name", "tool"):
            text = str(row.get(key) or "").strip()
            if text:
                found.add(text.split(":", 1)[0])
    return found


def phases_in_scope(plan: dict[str, Any] | None) -> list[str]:
    """Ordered macro phases for this goal/plan."""
    plan = plan or {}
    out: list[str] = ["setup"]
    signed = _locked_schedule(plan)
    signed_ids = _schedule_ids(plan)
    if str(plan.get("data_source") or "") == "benchmark_template":
        out.append("preprocess")
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    for step in prepared.get("steps") or []:
        if not isinstance(step, dict):
            continue
        stage = str(step.get("stage") or step.get("mcp_stage") or "")
        if stage and stage not in out:
            out.append(stage)
    stages = [str(s) for s in (plan.get("stages") or [])]
    seen = set(out)
    for step in plan.get("setup_steps") or []:
        if not isinstance(step, dict):
            continue
        tool = str(step.get("tool") or "")
        if tool in REFERENCE_STEPS and tool not in seen and tool not in signed_ids:
            out.append(tool)
            seen.add(tool)
    if "caller" in stages or not stages:
        out.append("caller")
    if "motif" in stages:
        out.append("motif")
    if any(s in stages for s in _EVALUATE_STAGES):
        out.append("evaluate")
    if any(s in stages for s in _GENETIC_STAGES):
        out.append("genetic")
    goal = str(plan.get("goal") or "")
    report_goal = (
        goal in {"footprint_evaluate", "gwas_ldsc", "gwas_gchromvar", "gwas_full"}
        or "evaluate" in stages
        or goal.startswith("footprint")
    )
    if report_goal and (not signed or "figures" in signed_ids):
        out.append("figures")
    if report_goal and (not signed or "report" in signed_ids):
        out.append("report")
    return out


def macro_for_job_stage(stage_id: str, stage_name: str = "") -> str:
    sid = str(stage_id or "").lower()
    name = str(stage_name or "").lower()
    if sid in _GENETIC_STAGES or "ldsc" in name or "gchromvar" in name or "finemap" in name:
        return "genetic"
    if sid in _MOTIF_STAGES or "motif" in name:
        return "motif"
    if sid in _EVALUATE_STAGES or "evaluate" in name or "mpbs" in name:
        return "evaluate"
    return "caller"


def _fraction_from_setup(setup_bars: dict[str, Any] | None, setup_status: str) -> tuple[float, str, float | None, list[dict[str, Any]]]:
    setup_bars = setup_bars or {}
    status = str(setup_status or "").lower()
    if status == "done":
        frac = 1.0
    else:
        try:
            frac = max(0.0, min(1.0, float(setup_bars.get("overall_pct") or 0) / 100.0))
        except (TypeError, ValueError):
            frac = 0.0
    eta = setup_bars.get("setup_eta") if isinstance(setup_bars.get("setup_eta"), dict) else {}
    sub = list(eta.get("steps") or [])
    running = next((r for r in sub if r.get("state") == "running"), None)
    if running:
        step_pct = float(running.get("pct") or 0)
        detail = f"{running.get('name')}: {step_pct:.0f}%"
    else:
        raw = setup_bars.get("step_pct")
        step_pct = float(raw) if raw is not None else 0.0
        detail = str(setup_bars.get("current_tool") or "waiting for run_setup_environment")
    remain = _sum_optional(sub, "remaining_hours")
    return frac, detail, remain, sub


def _fraction_from_preprocess(doc: dict[str, Any] | None, bars: dict[str, Any] | None) -> tuple[float, str, float | None]:
    doc = doc or {}
    bars = bars or {}
    if doc.get("prep_complete"):
        return 1.0, "preprocess complete", 0.0
    try:
        frac = max(0.0, min(1.0, float(bars.get("overall_pct") or doc.get("overall_pct") or 0) / 100.0))
    except (TypeError, ValueError):
        frac = 0.0
    nxt = doc.get("next_step") if isinstance(doc.get("next_step"), dict) else {}
    if nxt:
        detail = f"step {nxt.get('step_id')} {nxt.get('stage')}"
    else:
        detail = str(bars.get("detail") or "waiting for plan_benchmark_preprocess")
    return frac, detail, None


def _macro_fractions_from_job(job_bars: dict[str, Any] | None, macros: list[str]) -> dict[str, tuple[float, str, float | None]]:
    """Per-macro completion from ``job_health`` stage rows."""
    out: dict[str, tuple[float, str, float | None]] = {
        m: (0.0, "waiting for submit_job", None) for m in macros
    }
    if not job_bars:
        return out
    overall = job_bars.get("overall")
    stages = overall.get("stages") if isinstance(overall, dict) else None
    if not isinstance(stages, list):
        return out
    by_macro: dict[str, list[dict[str, Any]]] = {m: [] for m in macros}
    for row in stages:
        if not isinstance(row, dict):
            continue
        macro = macro_for_job_stage(str(row.get("id") or ""), str(row.get("name") or ""))
        if macro not in by_macro:
            continue
        by_macro[macro].append(row)
    for macro, rows in by_macro.items():
        if not rows:
            continue
        if all(r.get("state") == "done" for r in rows):
            out[macro] = (1.0, "done", 0.0)
            continue
        failed = next((r for r in rows if r.get("state") == "failed"), None)
        running = next((r for r in rows if r.get("state") == "running"), None)
        label_row = failed or running or rows[0]
        if failed:
            detail = f"{failed.get('name')}: failed"
        elif running:
            detail = str(running.get("name") or macro)
        else:
            detail = f"waiting for {label_row.get('name')}"
        out[macro] = (_weighted_fraction(rows), detail, _macro_remaining(rows))
    return out


def _row_fraction(row: dict[str, Any]) -> float:
    state = str(row.get("state") or "")
    if state == "done":
        return 1.0
    if state in {"running", "failed"}:
        try:
            return max(0.0, min(1.0, float(row.get("pct") or 0) / 100.0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _weighted_fraction(rows: list[dict[str, Any]]) -> float:
    """Finished sub-steps count in full. The live step counts its own percent.

    Hours weight the average when every row has one. Otherwise each row is equal.
    """
    if not rows:
        return 0.0
    weights: list[float] = []
    for row in rows:
        hours = row.get("hours")
        if not isinstance(hours, (int, float)) or float(hours) <= 0:
            weights = [1.0] * len(rows)
            break
        weights.append(float(hours))
    total = sum(weights) or 1.0
    done = sum(weight * _row_fraction(row) for weight, row in zip(weights, rows))
    return max(0.0, min(1.0, done / total))


def _macro_remaining(rows: list[dict[str, Any]]) -> float | None:
    total = 0.0
    seen = False
    for row in rows:
        if row.get("state") == "done":
            continue
        remaining = row.get("remaining_hours")
        if isinstance(remaining, (int, float)):
            total += float(remaining)
            seen = True
            continue
        hours = row.get("hours")
        if isinstance(hours, (int, float)):
            total += float(hours)
            seen = True
            continue
        return None
    return round(total, 4) if seen else None


def _sum_optional(rows: list[dict[str, Any]], key: str) -> float | None:
    total = 0.0
    seen = False
    for row in rows:
        val = row.get(key)
        if isinstance(val, (int, float)):
            total += float(val)
            seen = True
    return round(total, 4) if seen else None


def _planned_phase_hours(plan: dict[str, Any] | None) -> dict[str, float]:
    """Hours the plan itself stored. Placeholder phase weights are not included."""
    from .request_plan import reconcile_step_estimates

    reconciled = reconcile_step_estimates(plan or {})
    est = reconciled.get("step_estimates") if isinstance(reconciled.get("step_estimates"), dict) else {}
    rows = est.get("steps") if isinstance(est.get("steps"), list) else []
    hours: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get("hours")
        if not isinstance(value, (int, float)):
            continue
        macro = macro_for_job_stage(
            str(row.get("id") or row.get("stage") or ""),
            str(row.get("name") or ""),
        )
        hours[macro] = hours.get(macro, 0.0) + float(value)
    return hours


def _budget_from_step_schedule(
    est: dict[str, Any],
    phases: list[str],
) -> dict[str, float] | None:
    """Weight the Overall progress bar by the step-time table shown when the method was chosen.

    Hours that are not on that table are not added.
    """
    from .estimate_table import build_step_schedule

    rows = build_step_schedule(est).get("rows") or []
    if not rows:
        return None
    budgets = {phase: 0.0 for phase in phases}
    used = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        hours = row.get("hours")
        if not isinstance(hours, (int, float)) or isinstance(hours, bool) or float(hours) <= 0:
            continue
        if str(row.get("kind") or "") == "setup":
            macro = "setup"
        else:
            sid = str(row.get("id") or "")
            macro = sid if sid in phases else macro_for_job_stage(sid, str(row.get("name") or ""))
        if macro not in budgets:
            continue
        budgets[macro] += float(hours)
        used = True
    if not used:
        return None
    return budgets


def _hours_budget(plan: dict[str, Any] | None, phases: list[str]) -> dict[str, float]:
    """Planned wall hours per macro phase (for bar weighting and ETA labels)."""
    plan = plan or {}
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    est = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    scheduled = _budget_from_step_schedule(est, phases)
    if scheduled is not None:
        return scheduled
    setup_eta = est.get("setup_steps") if isinstance(est.get("setup_steps"), dict) else {}
    if not setup_eta and isinstance(est.get("setup"), dict):
        setup_eta = est["setup"]
    budgets: dict[str, float] = {p: 0.25 for p in phases}
    if "setup" in phases:
        sh = est.get("setup_hours")
        if not isinstance(sh, (int, float)):
            sh = setup_eta.get("total_hours") if isinstance(setup_eta, dict) else None
        budgets["setup"] = max(0.25, float(sh)) if isinstance(sh, (int, float)) else 2.0
    if "preprocess" in phases:
        budgets["preprocess"] = max(0.5, float(plan.get("preprocess_auto_steps") or 2) * _DEFAULT_PREP_HOURS_PER_STEP)
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    for step in prepared.get("steps") or []:
        if not isinstance(step, dict):
            continue
        stage = str(step.get("stage") or "")
        hours = step.get("estimated_hours")
        if stage in budgets and isinstance(hours, (int, float)):
            budgets[stage] = float(hours)
    rows = est.get("steps") if isinstance(est.get("steps"), list) else []
    seen_hours: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("id") or row.get("stage") or "").lower()
        hours = row.get("hours")
        if not isinstance(hours, (int, float)):
            continue
        macro = macro_for_job_stage(sid, str(row.get("name") or ""))
        if macro not in budgets:
            continue
        if macro not in seen_hours:
            budgets[macro] = 0.0
            seen_hours.add(macro)
        budgets[macro] += float(hours)
    for key, default in (("figures", _FIGURES_HOURS), ("report", _REPORT_HOURS)):
        if key in phases:
            budgets[key] = default
    total = sum(budgets.get(p, 0.0) for p in phases)
    if total <= 0:
        n = max(len(phases), 1)
        return {p: 1.0 / n for p in phases}
    return budgets


_REPORT_FILES = ("RUN_REPORT.md", "RUN_REPORT.html", "notebook/report.ipynb")


def _figure_report_snapshot(ex: Any, run_dir: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    fig = {"frac": 0.0, "detail": "waiting for the main compute", "done": False}
    rep = {"frac": 0.0, "detail": "waiting for the report step", "done": False}
    if run_dir and ex.path_exists(f"{run_dir.rstrip('/')}/footprints.bed"):
        fig = {"frac": 0.0, "detail": "waiting for figures", "done": False}
    if run_dir:
        root = run_dir.rstrip("/")
        present = [name for name in _REPORT_FILES if ex.path_exists(f"{root}/{name}")]
        if present:
            missing = [name for name in _REPORT_FILES if name not in present]
            rep = {
                "frac": len(present) / len(_REPORT_FILES),
                "detail": "RUN_REPORT.md, RUN_REPORT.html, notebook/report.ipynb" if not missing else "missing " + ", ".join(missing),
                "done": not missing,
            }
    manifest = run_dir and f"{run_dir.rstrip('/')}/figure_delivery.json"
    if manifest and ex.path_exists(manifest):
        res = ex.read_file(manifest, max_bytes=None)
        if res.ok and res.stdout.strip():
            import json

            try:
                body = json.loads(res.stdout)
            except json.JSONDecodeError:
                body = {}
            items = body.get("figures") if isinstance(body.get("figures"), list) else []
            n = len(items)
            ok = sum(1 for it in items if isinstance(it, dict) and it.get("status") in {"generated", "reused"})
            if n:
                frac = ok / n
                fig = {
                    "frac": frac,
                    "detail": f"{ok}/{n} figures",
                    "done": frac >= 0.999,
                }
    return fig, rep


def _setup_hours_from_steps(setup_bars: dict[str, Any] | None) -> float | None:
    """Counted hours on the setup lines already shown, not a second setup total."""
    eta = (setup_bars or {}).get("setup_eta") if isinstance(setup_bars, dict) else None
    if not isinstance(eta, dict):
        return None
    total = 0.0
    seen = False
    for row in eta.get("steps") or []:
        if not isinstance(row, dict) or row.get("counted") is False:
            continue
        hours = row.get("hours")
        if isinstance(hours, (int, float)) and float(hours) > 0:
            total += float(hours)
            seen = True
    return round(total, 4) if seen else None


_SETUP_CHECK_TOOLS = frozenset({
    "plan_setup_environment",
    "plan_apptainer_environment",
    "plan_docker_environment",
    "plan_workdir",
    "check_run_readiness",
})


def _already_present(message: str) -> bool:
    text = str(message or "").lower()
    return any(
        phrase in text
        for phrase in (
            "already present",
            "0 pulled",
            "no more hosted",
            "do not download",
            "nothing to download",
        )
    )


def _setup_recorded_steps(setup_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    doc = setup_doc or {}
    rows = doc.get("orchestrated") or doc.get("steps") or []
    return [row for row in rows if isinstance(row, dict)]


def finished_setup_without_work(
    setup_doc: dict[str, Any] | None,
    setup_bars: dict[str, Any] | None,
) -> bool:
    """A finished setup of checks and skipped downloads does not take bar weight.

    The two-hour setup placeholder is only for work that still has to run.
    A step that was skipped, or that found its files already present, is not that work.
    """
    counted = _setup_hours_from_steps(setup_bars)
    if counted is not None and counted > 0:
        return False
    status = str((setup_doc or {}).get("status") or "").lower()
    if status not in {"done", "skipped"}:
        return False
    steps = _setup_recorded_steps(setup_doc)
    if not steps:
        return False
    for step in steps:
        state = str(step.get("status") or step.get("state") or "").lower()
        if state in {"pending", "in_progress", "running", "failed"}:
            return False
        if state in {"skipped", "skip"}:
            continue
        tool = str(step.get("tool") or step.get("id") or "")
        if tool in _SETUP_CHECK_TOOLS or _already_present(str(step.get("message") or "")):
            continue
        if state in {"done", "complete", "ok", "finished"}:
            continue
        return False
    return True


def _state_phrase(state: str, pct: float | None) -> str:
    from .job_health import _fmt_pct

    label = str(state or "pending").lower()
    if label in {"pending", "waiting"}:
        return "not started"
    if label == "done":
        return "done"
    if label in {"running", "in_progress"}:
        return f"running, {_fmt_pct(pct)}" if pct is not None else "running"
    if label in {"stopped", "stalled"}:
        return "stopped"
    if label == "failed":
        return "failed"
    return label


def _phase_bar(row: dict[str, Any]) -> str:
    """One progress bar for a plan phase or the step inside it."""
    from .job_health import _bar_line, render_bar

    name = str(row.get("label") or row.get("name") or row.get("id") or "")
    pct = row.get("pct")
    if not isinstance(pct, (int, float)):
        pct = None
    detail = _hours_cell(row)
    if detail == "—":
        detail = _state_phrase(str(row.get("state") or ""), pct if isinstance(pct, (int, float)) else None)
    return _bar_line(name, render_bar(pct), pct, detail)


def _hours_cell(row: dict[str, Any]) -> str:
    remaining = row.get("remaining_hours")
    hours = row.get("hours")
    if str(row.get("detail") or "") in {"not counted", "no estimate"}:
        return str(row.get("detail"))
    if str(row.get("state") or "") in {"done", "skipped"}:
        return "done"
    if isinstance(remaining, (int, float)) and float(remaining) > 0:
        return f"{format_duration(float(remaining))} left"
    if isinstance(hours, (int, float)) and float(hours) > 0:
        return format_duration(float(hours))
    return "—"


def _installing_image(setup_doc: dict[str, Any]) -> dict[str, Any] | None:
    rows = list(setup_doc.get("steps") or []) + list(setup_doc.get("orchestrated") or [])
    for row in rows:
        if not isinstance(row, dict) or row.get("tool") != "pull_container_images":
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        images = detail.get("images") if isinstance(detail.get("images"), list) else []
        for image in images:
            if isinstance(image, dict) and image.get("state") in {"installing", "stalled", "failed"}:
                return image
    return None


def _rate_label(nbytes: float, elapsed_hours: float) -> str:
    per_sec = nbytes / (elapsed_hours * 3600.0)
    if per_sec >= 1024 ** 2:
        return f"{per_sec / 1024 ** 2:.1f} MiB/s"
    if per_sec >= 10 * 1024:
        return f"{per_sec / 1024:.0f} KB/s"
    if per_sec >= 1024:
        return f"{per_sec / 1024:.1f} KB/s"
    return f"{per_sec:.0f} B/s"


def _group_rows(active: dict[str, Any] | None, job_bars: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not active:
        return []
    if job_bars and active.get("id") in {"caller", "motif", "evaluate", "genetic"}:
        overall = job_bars.get("overall") if isinstance(job_bars.get("overall"), dict) else {}
        stages = overall.get("stages") if isinstance(overall.get("stages"), list) else []
        matched = [
            row for row in stages
            if isinstance(row, dict)
            and macro_for_job_stage(str(row.get("id") or ""), str(row.get("name") or "")) == active.get("id")
        ]
        if matched:
            return matched
    return [row for row in (active.get("sub_steps") or []) if isinstance(row, dict)]


def _plan_report(
    *,
    snapshots: list[dict[str, Any]],
    active: dict[str, Any] | None,
    step_pct: float,
    step_detail: str,
    overall_pct: float,
    plan_order: str,
    setup_doc: dict[str, Any],
    job_bars: dict[str, Any] | None,
    job_state: str | None,
    job_id: str | None,
    run_dir: str | None,
    total_remain: float | None,
    omitted_phases: list[str] | None = None,
) -> str:
    """Two bars first: overall, then the current step. The step table follows."""
    from .job_health import _bar_line, render_bar
    from .setup_progress import _byte_label

    running = None
    if active:
        running = next(
            (
                row for row in (active.get("sub_steps") or [])
                if isinstance(row, dict) and row.get("state") in {"running", "stalled"}
            ),
            None,
        )
    label = str((active or {}).get("label") or "plan")
    sub_name = str((running or {}).get("name") or (running or {}).get("id") or "")
    title = f"Current step · {label}" + (f" · {sub_name}" if sub_name else "")
    bits: list[str] = []
    image = _installing_image(setup_doc) if active and active.get("id") == "setup" else None
    if image and isinstance(image.get("bytes"), (int, float)) and isinstance(image.get("expected"), (int, float)):
        if float(image["expected"]) > 0:
            bits.append(f"{_byte_label(int(image['bytes']))} / {_byte_label(int(image['expected']))}")
    elapsed = image.get("elapsed_hours") if image else None
    if isinstance(elapsed, (int, float)) and float(elapsed) > 0:
        bits.append(f"elapsed {format_duration(float(elapsed))}")
        if image and isinstance(image.get("bytes"), (int, float)) and float(image["bytes"]) > 0:
            bits.append(f"about {_rate_label(float(image['bytes']), float(elapsed))}")
    remain = None
    if running and isinstance(running.get("remaining_hours"), (int, float)):
        remain = float(running["remaining_hours"])
    elif active and isinstance(active.get("remaining_hours"), (int, float)):
        remain = float(active["remaining_hours"])
    if remain is not None and remain > 0:
        bits.append(f"about {format_duration(remain)} left")
    if not bits and step_detail:
        bits.append(step_detail)
    overall_detail = f"whole task · {plan_order}"
    if isinstance(total_remain, (int, float)) and float(total_remain) > 0:
        overall_detail += f" · about {format_duration(float(total_remain))} left"
    step_detail_line = title if not bits else f"{title}  ·  {' · '.join(bits)}"
    sections = [
        _bar_line("Overall progress", render_bar(overall_pct), overall_pct, overall_detail),
        _bar_line("Current step", render_bar(step_pct), step_pct, step_detail_line),
    ]
    process = _process_sentence(
        active=active,
        image=image,
        job_state=job_state,
        job_id=job_id,
        run_dir=run_dir,
    )
    if process:
        sections.extend(["", process])
    sections.append("")
    for row in snapshots:
        if not isinstance(row, dict):
            continue
        sections.append(_phase_bar(row))
        if row is not active:
            continue
        for sub in row.get("sub_steps") or []:
            if isinstance(sub, dict):
                sections.append(_phase_bar(sub))
    if total_remain is not None:
        sections.append(f"about {format_duration(total_remain)} left in total")
        if omitted_phases:
            sections.append(
                "This remaining time omits phases with no prediction: "
                + ", ".join(omitted_phases)
            )
    elif omitted_phases:
        sections.append(
            "No remaining-time prediction. Unestimated phases: "
            + ", ".join(omitted_phases)
        )
    return "\n".join(sections)


def _process_sentence(
    *,
    active: dict[str, Any] | None,
    image: dict[str, Any] | None,
    job_state: str | None,
    job_id: str | None,
    run_dir: str | None,
) -> str:
    if image and active and active.get("id") == "setup":
        state = str(image.get("state") or "")
        key = str(image.get("key") or "image")
        path = str(image.get("path") or "")
        where = f" to {path}" if path else ""
        if state == "failed":
            rc = image.get("rc") or "unknown"
            log_path = str(image.get("log_path") or "").strip()
            where = f" Log: {log_path}." if log_path else " Error: see the pull log."
            text = f"Image {key} stopped with exit code {rc}.{where}"
            tail = str(image.get("log_tail") or "").strip()
            if tail:
                text += f"\n{tail}"
            return text
        if state == "stalled":
            return (
                f"Image {key} has had no new output for 10 minutes{where}. "
                "Exit code: none. Error: none."
            )
        return (
            f"Image {key} is still being written{where}. "
            "Exit code: none. Error: none."
        )
    if job_id and active and active.get("id") not in {"", "setup"}:
        state = str(job_state or "RUNNING")
        log = f"{run_dir.rstrip('/')}/job.log" if run_dir else "the job log"
        if state.upper() in {"FAILED", "CANCELLED", "TIMEOUT", "NODE_FAIL"}:
            return f"Process {job_id} stopped ({state}) while writing {log}."
        if state.upper() in {"COMPLETED", "COMPLETE", "SUCCESS"}:
            return f"Process {job_id} finished ({state}) after writing {log}."
        return (
            f"Process {job_id} is still running {state} and writing {log}. "
            "Exit code: none. Error: none."
        )
    return ""


def build_workflow_bars(
    *,
    plan: dict[str, Any] | None = None,
    setup_doc: dict[str, Any] | None = None,
    setup_bars: dict[str, Any] | None = None,
    preprocess_doc: dict[str, Any] | None = None,
    preprocess_bars: dict[str, Any] | None = None,
    job_bars: dict[str, Any] | None = None,
    job_state: str | None = None,
    job_id: str | None = None,
    run_dir: str | None = None,
    job_stage: str | None = None,
    job_elapsed_hours: float | None = None,
    figure_snap: dict[str, Any] | None = None,
    report_snap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Overall progress bar plus current step, with per-phase ETA lines."""
    plan = plan or {}
    phases = phases_in_scope(plan)
    budgets = _hours_budget(plan, phases)
    signed = bool(_locked_schedule(plan))
    setup_from_steps = None if signed else _setup_hours_from_steps(setup_bars)
    if not signed:
        for pid, hours in REFERENCE_HOURS.items():
            if pid in budgets and abs(float(budgets.get(pid) or 0) - 0.25) < 1e-9:
                budgets[pid] = hours
        if setup_from_steps is not None and "setup" in budgets:
            budgets["setup"] = setup_from_steps
    if (signed or setup_from_steps is None) and finished_setup_without_work(setup_doc, setup_bars):
        budgets["setup"] = 0.0
        phases = [pid for pid in phases if pid != "setup"]
    total_budget = sum(budgets.get(pid, 0.0) for pid in phases)
    if total_budget <= 0:
        weights = {pid: 1.0 / max(len(phases), 1) for pid in phases}
    else:
        weights = {pid: budgets.get(pid, 0.0) / total_budget for pid in phases}
    setup_status = str((setup_doc or {}).get("status") or "pending")

    snapshots: list[dict[str, Any]] = []
    setup_frac, setup_detail, setup_remain, setup_sub = _fraction_from_setup(
        setup_bars, setup_status,
    )
    job_macros = [p for p in phases if p in {"caller", "motif", "evaluate", "genetic"}]
    job_fracs = _macro_fractions_from_job(job_bars, job_macros)
    planned_hours = _planned_phase_hours(plan)
    state = str(job_state or "").split("+")[0].upper()
    mapped_phase = tool_for_job_stage(job_stage)
    if mapped_phase:
        live_phase = mapped_phase
    elif state == "RUNNING" and job_stage:
        live_phase = macro_for_job_stage(str(job_stage), "")
    else:
        live_phase = ""
    if state == "COMPLETED" and job_bars:
        for m in job_macros:
            job_fracs[m] = (1.0, "Slurm finished", 0.0)

    figure_snap = figure_snap or {}
    report_snap = report_snap or {}

    for pid in phases:
        label = phase_label(pid, plan)
        if pid == "setup":
            frac, detail, remain = setup_frac, setup_detail, setup_remain
            sub = setup_sub
        elif pid == "preprocess":
            frac, detail, remain = _fraction_from_preprocess(preprocess_doc, preprocess_bars)
            sub = []
        elif pid in job_fracs:
            frac, detail, remain = job_fracs[pid]
            if remain is None and frac <= 0.0 and pid in planned_hours:
                remain = planned_hours[pid]
            sub = []
            if job_bars and pid in job_fracs:
                eta_steps = (job_bars.get("eta") or {}).get("steps") if isinstance(job_bars.get("eta"), dict) else []
                if isinstance(eta_steps, list):
                    sub = [
                        r for r in eta_steps
                        if macro_for_job_stage(str(r.get("id") or ""), str(r.get("name") or "")) == pid
                    ]
            if not sub and job_bars:
                overall = job_bars.get("overall") if isinstance(job_bars.get("overall"), dict) else {}
                stages = overall.get("stages") if isinstance(overall.get("stages"), list) else []
                sub = [
                    r for r in stages
                    if isinstance(r, dict)
                    and macro_for_job_stage(str(r.get("id") or ""), str(r.get("name") or "")) == pid
                ]
        elif tool_for_job_stage(job_stage) == pid:
            job_token = str(job_state or "").split("+")[0].upper()
            alive = job_token in {"RUNNING", "PENDING", "CONFIGURING"}
            finished_job = job_token == "COMPLETED"
            failed_job = job_token in {"FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "NODE_FAIL"}
            planned_row = next(
                (
                    float(row["hours"])
                    for row in _locked_schedule(plan)
                    if isinstance(row.get("hours"), (int, float))
                    and pid in {
                        str(row.get("id") or "").split(":", 1)[0],
                        str(row.get("name") or ""),
                        str(row.get("tool") or ""),
                    }
                ),
                None,
            )
            planned = float(planned_row if planned_row is not None else (REFERENCE_HOURS.get(pid) or 0.0))
            elapsed = job_elapsed_hours if isinstance(job_elapsed_hours, (int, float)) else None
            step_row = (job_bars or {}).get("step") if isinstance(job_bars, dict) else {}
            measured = None
            if isinstance(step_row, dict):
                name = str(step_row.get("name") or "")
                label = phase_label(pid, plan)
                if not name or name in {label, pid}:
                    measured = step_row.get("pct")
            if finished_job:
                frac, detail, remain = 1.0, "finished", 0.0
            elif alive or failed_job:
                if isinstance(measured, (int, float)) and float(measured) > 0:
                    frac = max(0.0, min(0.95, float(measured) / 100.0))
                elif isinstance(elapsed, (int, float)) and elapsed > 0 and planned > 0:
                    frac = max(0.0, min(0.95, float(elapsed) / planned))
                else:
                    frac = 0.0
                who = f"job {job_id}" if job_id else pid
                if failed_job:
                    detail = f"{who} stopped"
                elif frac > 0:
                    detail = f"{who}, estimated from elapsed time"
                else:
                    detail = who
                remain = None if failed_job else (planned * (1.0 - frac) if planned > 0 else None)
            else:
                frac, detail, remain = 0.0, pid, planned or None
            sub = []
        elif pid == "figures":
            frac = float(figure_snap.get("frac") or 0.0)
            detail = str(figure_snap.get("detail") or "figures")
            remain = 0.0 if frac >= 1.0 else None
            sub = []
        elif pid == "report":
            frac = float(report_snap.get("frac") or 0.0)
            detail = str(report_snap.get("detail") or "Report")
            remain = 0.0 if frac >= 1.0 else None
            sub = []
        else:
            frac, detail, remain, sub = 0.0, pid, None, []
        phase_rows = [
            row for row in _locked_schedule(plan)
            if (
                "setup" if row.get("kind") == "setup" else macro_for_job_stage(
                    str(row.get("id") or ""), str(row.get("name") or ""),
                )
            ) == pid
        ]
        if phase_rows and all(row.get("counted") is False for row in phase_rows):
            if any(row.get("hours") is None for row in phase_rows):
                detail = "no estimate"
                remain = None
            else:
                detail = "not counted"
                remain = 0.0
        elif (
            state == "RUNNING"
            and pid == live_phase
            and frac <= 0.0
            and isinstance(job_elapsed_hours, (int, float))
            and float(job_elapsed_hours) > 0
        ):
            planned_live = float(budgets.get(pid) or 0.0)
            if planned_live > 0:
                frac = min(0.95, float(job_elapsed_hours) / planned_live)
                detail = "estimated from elapsed time"
                remain = round(planned_live * (1.0 - frac), 4)

        snapshots.append({
            "id": pid,
            "label": label,
            "fraction": round(frac, 4),
            "pct": _clamp_pct(frac * 100.0),
            "state": "pending",
            "detail": detail,
            "remaining_hours": remain,
            "sub_steps": sub,
            "weight": weights.get(pid, 0.0),
        })

    active_tool = tool_for_job_stage(job_stage) or (live_phase if state == "RUNNING" else "")
    job_alive = str(job_state or "").split("+")[0].upper() in {"RUNNING", "PENDING", "CONFIGURING"}
    if job_alive and active_tool:
        for snap in snapshots:
            if snap["id"] == active_tool:
                break
            if float(snap.get("fraction") or 0) < 0.999:
                snap["fraction"] = 1.0
                snap["pct"] = 100.0
                snap["remaining_hours"] = 0.0
    active_idx: int | None = None
    for i, s in enumerate(snapshots):
        if s["fraction"] < 0.999:
            active_idx = i
            break
    for i, s in enumerate(snapshots):
        if s["fraction"] >= 0.999:
            s["state"] = "done"
        elif i == active_idx:
            failed_job = str(job_state or "").split("+")[0].upper() in {
                "FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "NODE_FAIL",
            }
            if failed_job and s["id"] == tool_for_job_stage(job_stage):
                s["state"] = "failed"
            elif s["id"] == "setup" and bool((setup_bars or {}).get("stalled")):
                s["state"] = "stopped"
            else:
                s["state"] = "running"
        else:
            s["state"] = "pending"

    counted_setup = _setup_hours_from_steps(setup_bars)
    for snap in snapshots:
        if snap["state"] == "done":
            if snap.get("remaining_hours") is None:
                snap["remaining_hours"] = 0.0
            continue
        if isinstance(snap.get("remaining_hours"), (int, float)):
            continue
        # The two-hour setup placeholder is not an estimate. Counted setup hours are.
        if snap["id"] == "setup" and not counted_setup:
            continue
        budget = float(budgets.get(snap["id"]) or 0.0)
        if budget <= 0:
            continue
        done = min(1.0, float(snap.get("fraction") or 0.0))
        snap["remaining_hours"] = round(budget * (1.0 - done), 4)

    overall_frac = sum(s["fraction"] * s["weight"] for s in snapshots)
    overall_pct = _clamp_pct(overall_frac * 100.0)

    active = next((s for s in snapshots if s["state"] == "running"), None)
    if active is None:
        active = next((s for s in snapshots if s["state"] == "failed"), None)
    if active is None:
        active = next((s for s in snapshots if s["state"] == "pending"), snapshots[-1] if snapshots else None)
    if active:
        running_sub = next(
            (
                row for row in (active.get("sub_steps") or [])
                if isinstance(row, dict) and row.get("state") == "running" and row.get("pct") is not None
            ),
            None,
        )
        step_pct = float(running_sub["pct"]) if running_sub else active["pct"]
        step_detail = f"[{active['label']}] {active['detail']}"
    else:
        step_pct, step_detail = 100.0, "[whole task] done"

    total_remain = 0.0
    have_remain = False
    omitted = []
    for snap in snapshots:
        rem = snap.get("remaining_hours")
        if isinstance(rem, (int, float)):
            total_remain += float(rem)
            have_remain = True
        elif snap["state"] != "done":
            omitted.append(str(snap.get("label") or snap.get("id") or ""))
    plan_order = confirmed_plan_order(plan)
    text = _plan_report(
        snapshots=snapshots,
        active=active,
        step_pct=float(step_pct or 0.0),
        step_detail=step_detail,
        overall_pct=float(overall_pct or 0.0),
        plan_order=plan_order,
        setup_doc=setup_doc or {},
        job_bars=job_bars,
        job_state=job_state,
        job_id=job_id,
        run_dir=run_dir,
        total_remain=total_remain if have_remain else None,
        omitted_phases=omitted,
    )

    macro_phase = active["id"] if active else "done"
    return {
        "overall_pct": overall_pct,
        "step_pct": step_pct,
        "macro_phase": macro_phase,
        "macro_phase_label": phase_label(macro_phase, plan),
        "phases": snapshots,
        "phase_order": phases,
        "plan_order": plan_order,
        "text": text,
        "summary": text,
    }