"""Checkpoint + progress file for catalog dataset preprocess (benchmark_auto_prep)."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .benchmark_auto_prep import (
    PLAN_FILENAME,
    STATE_FILENAME,
    execution_summary,
    load_plan_via_executor,
    load_state_via_executor,
    merge_plan_with_state,
    next_auto_step,
    plan_document,
    sync_step_statuses_from_disk,
    state_document_from_plan,
)
from .config import Config
from .executor import Executor
from .job_health import _bar_line, render_bar

PROGRESS_FILENAME = "preprocess_progress.json"
CHECKPOINTS_SUBDIR = "checkpoints"


def preprocess_progress_path(prep_run_dir: str) -> str:
    base = str(prep_run_dir or "").rstrip("/")
    return f"{base}/{PROGRESS_FILENAME}" if base else ""


def preprocess_checkpoint_path(prep_run_dir: str, step_id: int, stage: str, label: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", stage)[:60]
    base = str(prep_run_dir or "").rstrip("/")
    return f"{base}/{CHECKPOINTS_SUBDIR}/step_{int(step_id):02d}_{safe}_{label}.json"


def _now() -> float:
    return time.time()


def progress_doc_from_plan(plan: dict[str, Any], *, prep_run_dir: str) -> dict[str, Any]:
    ex = execution_summary(plan, prep_run_dir=prep_run_dir)
    steps_out: list[dict[str, Any]] = []
    for s in plan.get("steps") or []:
        steps_out.append({
            "step_id": s.get("step_id"),
            "stage": s.get("stage"),
            "status": s.get("status"),
            "auto_run": s.get("auto_run", True),
            "job_id": s.get("job_id"),
        })
    done = sum(1 for s in steps_out if s.get("status") == "done")
    auto = [s for s in steps_out if s.get("auto_run")]
    total_auto = len(auto)
    pct = (100.0 * done / total_auto) if total_auto else 0.0
    nxt = ex.get("next_step")
    return {
        "kind": "benchmark_preprocess",
        "dataset": plan.get("dataset"),
        "prep_run_dir": prep_run_dir,
        "plan_path": f"{prep_run_dir}/{PLAN_FILENAME}",
        "state_path": f"{prep_run_dir}/{STATE_FILENAME}",
        "started_at": _now(),
        "updated_at": _now(),
        "prep_complete": ex.get("prep_complete"),
        "overall_pct": round(pct, 2),
        "steps_done": done,
        "steps_total": len(steps_out),
        "steps_auto": total_auto,
        "next_step": nxt,
        "steps": steps_out,
        "roadmap": ex.get("roadmap"),
    }


def write_preprocess_checkpoint(
    ex: Executor,
    prep_run_dir: str,
    *,
    step_id: int,
    stage: str,
    event: str,
    status: str,
    job_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """Write one JSON checkpoint under ``{prep_run_dir}/checkpoints/``."""
    path = preprocess_checkpoint_path(prep_run_dir, step_id, stage, event)
    parent = path.rsplit("/", 1)[0]
    ex.mkdirs(parent)
    body = {
        "step_id": step_id,
        "stage": stage,
        "event": event,
        "status": status,
        "job_id": job_id,
        "updated_at": _now(),
    }
    if extra:
        body.update(extra)
    ex.write_file(path, json.dumps(body, indent=2) + "\n")
    return path


def persist_preprocess_artifacts(
    ex: Executor,
    prep_run_dir: str,
    plan: dict[str, Any],
    *,
    checkpoint_event: str | None = None,
    checkpoint_step: dict[str, Any] | None = None,
    checkpoint_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save plan, state, progress, and optional step checkpoint on exec host."""
    made = ex.mkdirs(prep_run_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed"}
    ckpt_dir = f"{prep_run_dir}/{CHECKPOINTS_SUBDIR}"
    ex.mkdirs(ckpt_dir)

    plan_path = f"{prep_run_dir}/{PLAN_FILENAME}"
    state_path = f"{prep_run_dir}/{STATE_FILENAME}"
    progress_path = preprocess_progress_path(prep_run_dir)

    w1 = ex.write_file(plan_path, plan_document(plan))
    if not w1.ok:
        return {"ok": False, "error": w1.stderr or w1.stdout or "write plan failed"}
    state_body = state_document_from_plan(plan)
    w2 = ex.write_file(state_path, json.dumps(state_body, indent=2) + "\n")
    if not w2.ok:
        return {"ok": False, "error": w2.stderr or w2.stdout or "write state failed"}

    prog = progress_doc_from_plan(plan, prep_run_dir=prep_run_dir)
    if checkpoint_event and checkpoint_step:
        prog["last_event"] = {
            "event": checkpoint_event,
            "step_id": checkpoint_step.get("step_id"),
            "stage": checkpoint_step.get("stage"),
        }
    w3 = ex.write_file(progress_path, json.dumps(prog, indent=2) + "\n")
    if not w3.ok:
        return {"ok": False, "error": w3.stderr or w3.stdout or "write progress failed"}

    ckpt_path = ""
    if checkpoint_event == "planned":
        ckpt_path = write_preprocess_checkpoint(
            ex,
            prep_run_dir,
            step_id=0,
            stage="roadmap",
            event="planned",
            status="done",
            extra={"steps_total": prog.get("steps_total"), "dataset": plan.get("dataset")},
        )
    elif checkpoint_event and checkpoint_step:
        ckpt_path = write_preprocess_checkpoint(
            ex,
            prep_run_dir,
            step_id=int(checkpoint_step["step_id"]),
            stage=str(checkpoint_step.get("stage") or ""),
            event=checkpoint_event,
            status=str(checkpoint_step.get("status") or ""),
            job_id=checkpoint_step.get("job_id"),
            extra=checkpoint_extra,
        )

    ex.chmod_group(prep_run_dir)
    return {
        "ok": True,
        "plan_path": plan_path,
        "state_path": state_path,
        "progress_path": progress_path,
        "checkpoint_path": ckpt_path or None,
    }


def read_preprocess_progress(ex: Executor, prep_run_dir: str) -> dict[str, Any]:
    path = preprocess_progress_path(prep_run_dir)
    if not ex.path_exists(path):
        return {}
    res = ex.read_file(path, max_bytes=None)
    if not res.ok or not res.stdout.strip():
        return {}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}


def build_preprocess_bars(doc: dict[str, Any]) -> dict[str, Any]:
    pct = float(doc.get("overall_pct") or 0.0)
    done = int(doc.get("steps_done") or 0)
    total = int(doc.get("steps_auto") or doc.get("steps_total") or 0)
    nxt = doc.get("next_step") or {}
    detail = (
        f"next: step {nxt.get('step_id')} {nxt.get('stage')}"
        if nxt else ("prep complete" if doc.get("prep_complete") else "idle")
    )
    bar = render_bar(pct)
    line = _bar_line("preprocess", bar, pct, f"{done}/{total} auto steps · {detail}")
    return {"text": line, "overall_pct": pct, "detail": detail}


def assess_preprocess_health(
    cfg: Config,
    ex: Executor,
    prep_run_dir: str,
    *,
    exists_map: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Load saved plan, sync step done flags, refresh progress + bars."""
    plan_path = f"{prep_run_dir}/{PLAN_FILENAME}"
    saved = load_plan_via_executor(ex, plan_path)
    if not saved:
        return {
            "ok": False,
            "error": "no benchmark_preprocess_plan.json — call plan_benchmark_preprocess(save_plan=True)",
            "prep_run_dir": prep_run_dir,
        }
    state = load_state_via_executor(ex, f"{prep_run_dir}/{STATE_FILENAME}")
    plan = merge_plan_with_state(saved, state)
    if exists_map is not None:
        sync_step_statuses_from_disk(plan, exists_map)
    plan["execution"] = execution_summary(plan, prep_run_dir=prep_run_dir)
    prog = read_preprocess_progress(ex, prep_run_dir)
    if not prog:
        prog = progress_doc_from_plan(plan, prep_run_dir=prep_run_dir)
    else:
        prog["prep_complete"] = plan["execution"].get("prep_complete")
        prog["next_step"] = plan["execution"].get("next_step")
        prog["overall_pct"] = round(
            100.0 * sum(1 for s in plan.get("steps") or [] if s.get("status") == "done")
            / max(1, sum(1 for s in plan.get("steps") or [] if s.get("auto_run"))),
            2,
        )
    bars = build_preprocess_bars(prog)
    return {
        "ok": True,
        "prep_run_dir": prep_run_dir,
        "dataset": plan.get("dataset"),
        "execution": plan["execution"],
        "progress": prog,
        "bars": bars,
        "checkpoints_dir": f"{prep_run_dir}/{CHECKPOINTS_SUBDIR}",
        "next": (
            "run_benchmark_preprocess(submit=True) for the next step, or wait for "
            "submitted Slurm jobs then poll preprocess_health again."
        ),
    }
