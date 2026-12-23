"""Environment setup progress — checkpoint file and text progress bars."""

from __future__ import annotations

import json
import re
import shlex
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from .config import Config
from .executor import Executor
from .job_health import _bar_line, render_bar, _clamp_pct

SETUP_REL_PATH = "_setup/setup_progress.json"
SETUP_SUMMARY_REL = "_setup/setup_summary.json"

# Tools the orchestrator runs (order matters). Names are formal MCP tools
# (Agent-facing). Manual / job-submit steps are excluded.
ORCHESTRATED_TOOLS: tuple[str, ...] = (
    "plan_setup_environment",
    "install_remote_apptainer",
    "prepare_demo",
    "sync_drivers",
    "fetch_benchmark_data",
    "pull_container_images",
    "check_run_readiness",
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
)

MANUAL_SETUP_TOOLS: frozenset[str] = frozenset({
    "plan_workdir",
    "plan_setup_environment",
    "run_setup_environment",
    "search_then_download",
    "prepare_run",
    "submit_job",
    "run_downstream",
})


def _keep_shared_fields(doc: dict[str, Any], latest: dict[str, Any]) -> None:
    """Keep confirmations and the Slurm driver when another writer saved them."""
    disk_conf = latest.get("confirmations") if isinstance(latest.get("confirmations"), dict) else {}
    conf = dict(disk_conf)
    if isinstance(doc.get("confirmations"), dict):
        conf.update(doc["confirmations"])
    if conf:
        doc["confirmations"] = conf
    disk_driver = latest.get("driver") if isinstance(latest.get("driver"), dict) else None
    mem_driver = doc.get("driver") if isinstance(doc.get("driver"), dict) else None
    if disk_driver and (
        mem_driver is None
        or float(disk_driver.get("updated_at") or 0) >= float(mem_driver.get("updated_at") or 0)
    ):
        doc["driver"] = disk_driver


def setup_has_started(doc: dict[str, Any] | None) -> bool:
    """A confirmation-only file has not started environment setup."""
    if not isinstance(doc, dict) or not doc:
        return False
    if doc.get("started_at"):
        return True
    if str(doc.get("status") or "") in {"in_progress", "done", "failed"}:
        return True
    return any(
        isinstance(row, dict) and str(row.get("status") or "pending") not in {"", "pending"}
        for row in (doc.get("steps") or [])
    )


def record_setup_confirmation(
    cfg: Config,
    ex: Executor | None = None,
    *,
    workdir: bool = False,
    workspace_create: bool = False,
) -> dict[str, Any]:
    """Record workdir approval in the same file as setup and the Slurm driver."""
    writer = SetupProgressWriter(cfg, ex)
    if not writer.path:
        return {}
    doc = writer.load()
    if not doc:
        doc = {
            "version": 1,
            "status": "pending",
            "steps": [],
            "orchestrated": [],
        }
    conf = dict(doc.get("confirmations") or {})
    if workdir:
        conf["workdir"] = True
    if workspace_create:
        conf["workspace_create"] = True
    doc["confirmations"] = conf
    writer.save(doc)
    return conf


def setup_progress_rel(task_id: str | None = None) -> str:
    """Progress path relative to the work directory.

    Only a known task id has a file. The historical ``_setup/setup_progress.json``
    is not read or written by this path.
    """
    from .task_continuation import bound_task_id

    chosen = task_id if task_id is not None else bound_task_id()
    if not chosen:
        return ""
    from .context_manager import require_task_id

    return f"_setup/tasks/{require_task_id(chosen)}/setup_progress.json"


def setup_progress_path(cfg: Config, task_id: str | None = None) -> str:
    root = str(cfg.runs_root or "").strip().rstrip("/")
    rel = setup_progress_rel(task_id)
    if not root or not rel:
        return ""
    return f"{root}/{rel}"


def setup_summary_path(cfg: Config) -> str:
    root = str(cfg.runs_root or "").strip().rstrip("/")
    return f"{root}/{SETUP_SUMMARY_REL}" if root else ""


def _now() -> float:
    return time.time()


def _hours_since(started: Any) -> float | None:
    """Hours since a step's ``started_at`` epoch. A missing stamp is unknown."""
    try:
        start = float(started)
    except (TypeError, ValueError):
        return None
    if start <= 0:
        return None
    return max(0.0, (_now() - start) / 3600.0)


class SetupProgressWriter:
    """Read/write setup_progress.json on the execution host."""

    def __init__(self, cfg: Config, ex: Executor | None = None):
        self.cfg = cfg
        self.ex = ex or Executor(cfg.execution)
        self.path = setup_progress_path(cfg)

    def load(self) -> dict[str, Any]:
        if not self.path:
            return {}
        res = self.ex.read_file(self.path, max_bytes=None)
        if not res.ok or not res.stdout.strip():
            return {}
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            return {}

    def save(self, doc: dict[str, Any]) -> None:
        if not self.path:
            return
        latest = self.load()
        _keep_shared_fields(doc, latest)
        doc["updated_at"] = _now()
        parent = self.path.rsplit("/", 1)[0]
        self.ex.mkdirs(parent)
        payload = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        self.ex.write_file(self.path, payload)

    def init_from_plan(
        self,
        *,
        setup_steps: list[dict[str, str]],
        plan: dict[str, Any],
        inventory: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        from .request_plan import reconcile_step_estimates

        plan = reconcile_step_estimates(plan)
        previous = self.load()
        old_steps = [
            row for row in (previous.get("steps") or [])
            if isinstance(row, dict)
        ]
        kept = {
            str(row.get("tool") or ""): row
            for row in old_steps
            if row.get("tool")
        }
        steps_out: list[dict[str, Any]] = []
        for row in setup_steps:
            tool = str(row.get("tool") or "")
            old = kept.get(tool) if isinstance(kept.get(tool), dict) else {}
            status = str(old.get("status") or "pending")
            if status not in {"pending", "in_progress", "done", "skipped", "failed"}:
                status = "pending"
            steps_out.append({
                "tool": tool,
                "reason": row.get("reason", "") or str(old.get("reason") or ""),
                "status": status,
                "pct": old.get("pct"),
                "message": str(old.get("message") or ""),
                "detail": old.get("detail") if isinstance(old.get("detail"), dict) else {},
            })
        statuses = [str(step.get("status") or "pending") for step in steps_out]
        first_open = next(
            (step for step in steps_out if step.get("status") not in {"done", "skipped"}),
            None,
        )
        if not kept:
            overall = "pending"
        elif all(status in {"done", "skipped"} for status in statuses):
            overall = "done"
        elif first_open and first_open.get("status") == "failed":
            overall = "failed"
        elif any(status == "in_progress" for status in statuses) or previous.get("started_at"):
            overall = "in_progress"
        else:
            overall = "pending"
        doc = {
            "version": 1,
            "status": overall,
            "finished_at": previous.get("finished_at") if overall in {"done", "failed"} else None,
            "plan": {
                k: plan.get(k)
                for k in (
                    "input_mode", "caller", "goal", "assay", "genome", "stages",
                    "demo_scenario", "demo_packages",
                )
            },
            "steps": steps_out,
            "orchestrated": [
                {
                    "tool": step["tool"],
                    "status": step["status"],
                    "pct": step["pct"],
                    "message": step["message"],
                }
                for step in steps_out
            ],
            "inventory": inventory or previous.get("inventory") or [],
            "configured": list(previous.get("configured") or []) if kept else [],
            "started_at": previous.get("started_at") if kept else None,
        }
        stored = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
        locked = stored.get("locked_steps") if isinstance(stored, dict) else None
        if isinstance(locked, list):
            doc["locked_steps"] = [
                row for row in locked
                if isinstance(row, dict) and row.get("kind") == "setup"
            ]
        if isinstance(previous.get("confirmations"), dict):
            doc["confirmations"] = dict(previous["confirmations"])
        if isinstance(previous.get("driver"), dict):
            doc["driver"] = dict(previous["driver"])
        self.save(doc)
        return doc

    def touch_step(
        self,
        tool: str,
        *,
        status: str,
        pct: float | None = None,
        message: str = "",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        doc = self.load()
        if not doc:
            doc = {"version": 1, "steps": [], "orchestrated": [], "configured": []}
        if doc.get("status") == "pending" and status == "in_progress":
            doc["status"] = "in_progress"
            doc.setdefault("started_at", _now())
        for row in doc.get("steps") or []:
            if row.get("tool") == tool:
                row["status"] = status
                if pct is not None:
                    row["pct"] = _clamp_pct(float(pct))
                if message:
                    row["message"] = message
                if status == "in_progress" and not row.get("started_at"):
                    row["started_at"] = _now()
                if detail:
                    row["detail"] = {**(row.get("detail") or {}), **detail}
                break
        orch = doc.setdefault("orchestrated", [])
        hit = next((r for r in orch if r.get("tool") == tool), None)
        if not hit:
            hit = {"tool": tool, "status": status, "pct": pct, "message": message}
            orch.append(hit)
        else:
            hit["status"] = status
            if pct is not None:
                hit["pct"] = _clamp_pct(float(pct))
            if message:
                hit["message"] = message
            if status == "in_progress" and not hit.get("started_at"):
                hit["started_at"] = _now()
        if status == "done" and tool not in doc.get("configured", []):
            doc.setdefault("configured", []).append(tool)
        if status == "failed":
            doc["status"] = "failed"
        self.save(doc)
        return doc

    def record_stop(self, *, stopped_at: str, not_run: list[str], error: str) -> dict[str, Any]:
        """Keep the failed step and the tools that did not start."""
        doc = self.load()
        doc["stopped_at"] = stopped_at
        doc["not_run"] = list(not_run)
        doc["stopped_error"] = error
        self.save(doc)
        return doc

    def finish(self, *, ok: bool) -> dict[str, Any]:
        doc = self.load()
        doc["status"] = "done" if ok else "failed"
        doc["finished_at"] = _now()
        self.save(doc)
        return doc


def planned_setup_doc(orchestrated_tools: list[str]) -> dict[str, Any]:
    """Skeleton progress doc before ``run_setup_environment`` writes checkpoints."""
    tools = [str(t) for t in orchestrated_tools if t]
    steps = [
        {"tool": tool, "status": "pending", "pct": None, "message": "", "reason": "planned"}
        for tool in tools
    ]
    return {
        "version": 1,
        "status": "planned",
        "steps": steps,
        "orchestrated": [],
        "configured": [],
    }


def _load_setup_summary(cfg: Config, ex: Executor) -> dict[str, Any]:
    path = setup_summary_path(cfg)
    if not path:
        return {}
    res = ex.read_file(path, max_bytes=None)
    if not res.ok or not res.stdout.strip():
        return {}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}


def _parse_pull_progress_message(message: str) -> tuple[int, int] | None:
    match = re.search(r"\((\d+)\s*/\s*(\d+)\)", str(message or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _read_pull_checkpoints(cfg: Config, ex: Executor) -> list[dict[str, Any]]:
    root = str(cfg.runs_root or "").strip().rstrip("/")
    if not root:
        return []
    ckpt_dir = f"{root}/_setup/checkpoints"
    listed = ex.list_dir(ckpt_dir)
    if not listed.ok:
        return []
    names: list[str] = []
    for line in listed.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        name = parts[-1]
        if name.startswith("pull_") and name.endswith(".json"):
            names.append(name)
    rows: list[dict[str, Any]] = []
    for name in sorted(names):
        got = ex.read_file(f"{ckpt_dir}/{name}", max_bytes=None)
        if not got.ok or not got.stdout.strip():
            continue
        try:
            body = json.loads(got.stdout)
        except json.JSONDecodeError:
            continue
        if isinstance(body, dict):
            body = dict(body)
            body["_file"] = name
            rows.append(body)
    return rows


def enrich_setup_doc_from_pull_checkpoints(
    cfg: Config,
    ex: Executor,
    doc: dict[str, Any],
) -> dict[str, Any]:
    """Merge live docker/apptainer pull JSON into the orchestrated pull step."""
    if not doc:
        return doc
    pull_rows = _read_pull_checkpoints(cfg, ex)
    if not pull_rows:
        return doc
    active = [
        row for row in pull_rows
        if str(row.get("status") or "").lower() in {"in_progress", "running"}
    ]
    if not active:
        active = pull_rows
    best = max(active, key=lambda row: float(row.get("updated_at") or 0.0))
    ckpt_pct = best.get("pct")
    try:
        ckpt_pct_f = float(ckpt_pct) if ckpt_pct is not None else None
    except (TypeError, ValueError):
        ckpt_pct_f = None

    doc = deepcopy(doc)
    orch = doc.setdefault("orchestrated", [])
    pull_step = next((r for r in orch if r.get("tool") == "pull_container_images"), None)
    if pull_step is None:
        for row in doc.get("steps") or []:
            if row.get("tool") == "pull_container_images":
                pull_step = row
                break
    if pull_step is None:
        return doc
    if str(pull_step.get("status") or "") not in {"in_progress", "pending"}:
        return doc

    combined = ckpt_pct_f
    msg = str(best.get("message") or best.get("pull_ref") or best.get("image") or "").strip()
    parsed = _parse_pull_progress_message(str(pull_step.get("message") or ""))
    if parsed and ckpt_pct_f is not None:
        index, total = parsed
        combined = _clamp_pct(100.0 * ((index - 1) + ckpt_pct_f / 100.0) / max(total, 1))
    elif ckpt_pct_f is not None:
        combined = _clamp_pct(ckpt_pct_f)

    if combined is not None:
        pull_step["pct"] = combined
    if msg and str(pull_step.get("status") or "") == "in_progress":
        pull_step["message"] = msg
    if str(pull_step.get("status") or "") == "pending" and combined is not None:
        pull_step["status"] = "in_progress"
        if doc.get("status") == "planned":
            doc["status"] = "in_progress"
    return doc


def eta_from_locked_steps(
    locked: list[Any],
    orchestrated: list[Any],
) -> dict[str, Any]:
    """Progress text for the signed step list. Uncounted steps stay uncounted."""
    from .job_resources import format_duration
    from .step_eta import _hours_label

    status_by_tool = {
        str(row.get("tool") or ""): str(row.get("status") or "pending")
        for row in orchestrated
        if isinstance(row, dict)
    }
    pct_by_tool = {
        str(row.get("tool") or ""): row.get("pct")
        for row in orchestrated
        if isinstance(row, dict)
    }
    started_by_tool = {
        str(row.get("tool") or ""): row.get("started_at")
        for row in orchestrated
        if isinstance(row, dict)
    }
    rows: list[dict[str, Any]] = []
    bits: list[str] = []
    for row in locked:
        if not isinstance(row, dict) or row.get("kind") not in {None, "setup"}:
            continue
        name = str(row.get("name") or row.get("id") or "")
        if not name:
            continue
        tool = str(row.get("id") or name).split(":", 1)[0]
        status = status_by_tool.get(tool) or status_by_tool.get(name) or "pending"
        counted = bool(row.get("counted"))
        hours = row.get("hours")
        done = status in {"done", "skipped"}
        measured_pct = row.get("measured_pct")
        raw_pct = measured_pct if counted and measured_pct is not None else pct_by_tool.get(tool)
        try:
            pct = None if raw_pct is None else max(0.0, min(100.0, float(raw_pct)))
        except (TypeError, ValueError):
            pct = None
        elapsed_hours = None
        if not counted:
            state = "not counted"
            remaining = 0.0
            pct = None
        elif done:
            state = "done"
            remaining = 0.0
        elif status == "failed":
            state = "failed"
            remaining = float(hours) if isinstance(hours, (int, float)) else None
        elif status == "in_progress" and isinstance(hours, (int, float)):
            state = "running"
            elapsed_hours = _hours_since(started_by_tool.get(tool) or started_by_tool.get(name))
            if (pct is None or pct <= 0.0) and elapsed_hours and float(hours) > 0:
                pct = min(95.0, 100.0 * elapsed_hours / float(hours))
            else:
                elapsed_hours = None
            remaining = float(hours) * (1.0 - (0.0 if pct is None else pct) / 100.0)
        else:
            state = "pending"
            remaining = float(hours) if isinstance(hours, (int, float)) else None
        note = str(row.get("note") or "")
        if not counted:
            label = "not counted" if not note else f"not counted ({note})"
        elif done:
            label = "done"
        else:
            label = _hours_label(float(hours)) if isinstance(hours, (int, float)) else "none"
        progress = f"{pct:.0f}% · " if isinstance(pct, (int, float)) else ""
        left = ""
        if isinstance(remaining, (int, float)) and float(remaining) > 0 and counted and not done:
            left = f" · about {format_duration(float(remaining))} left"
        bits.append(f"{name} {progress}{label}{left}")
        rows.append({
            "id": row.get("id") or name,
            "name": name,
            "hours": hours,
            "remaining_hours": remaining,
            "counted": counted,
            "state": state,
            "pct": pct,
            "elapsed_hours": elapsed_hours if status == "in_progress" else None,
            "note": note,
        })
    counted_left = [
        float(row["remaining_hours"]) for row in rows
        if row["counted"] and isinstance(row.get("remaining_hours"), (int, float))
    ]
    left = round(sum(counted_left), 4) if counted_left else 0.0
    planned_parts = [
        float(row["hours"]) for row in rows
        if row["counted"] and isinstance(row.get("hours"), (int, float)) and float(row["hours"]) > 0
    ]
    planned = round(sum(planned_parts), 4) if planned_parts else 0.0
    progress = ["Setup and downloads"]
    if bits:
        progress.append("Steps: " + "; ".join(bits))
    progress.append("about " + format_duration(left) + " left")
    return {
        "steps": rows,
        "total_hours": planned,
        "planned_hours": planned,
        "remaining_hours": left,
        "text": "\n".join(progress),
        "progress_text": "\n".join(progress),
        "reused_plan": True,
    }


def _within_step_fraction(row: dict[str, Any]) -> float:
    """Fill an unfinished step by size or compute when known, otherwise by time.

    The fraction stays under 1 until the step is actually finished.
    """
    done_amount = row.get("completed_amount")
    total_amount = row.get("total_amount")
    if (
        isinstance(done_amount, (int, float))
        and isinstance(total_amount, (int, float))
        and float(total_amount) > 0
    ):
        return min(0.95, max(0.0, float(done_amount) / float(total_amount)))
    elapsed = row.get("elapsed_hours")
    hours = row.get("hours")
    if (
        isinstance(elapsed, (int, float))
        and isinstance(hours, (int, float))
        and float(hours) > 0
    ):
        return min(0.95, max(0.0, float(elapsed) / float(hours)))
    pct = row.get("pct")
    if isinstance(pct, (int, float)):
        fraction = max(0.0, min(1.0, float(pct) / 100.0))
        if fraction >= 1.0:
            return 0.95
        return fraction
    return 0.0


def _bar_from_completed_actual(rows: list[Any]) -> dict[str, Any]:
    """Fill the bar by the plan-stage hours. Remaining time is the unfinished share.

    Each counted step keeps the hours recorded at planning. A finished step
    fills that whole weight. An open download fills the share of bytes already
    written, or elapsed time over those same hours when size is unknown.
    Remaining time is the unfilled part of the plan hours. Measured elapsed
    time does not change the weight.
    """
    filled = 0.0
    remain = 0.0
    planned = 0.0
    for row in rows:
        if not isinstance(row, dict) or row.get("counted") is False:
            continue
        hours = row.get("hours")
        estimate = float(hours) if isinstance(hours, (int, float)) and float(hours) > 0 else 0.0
        if estimate <= 0:
            continue
        planned += estimate
        state = str(row.get("state") or "")
        if state == "done":
            filled += estimate
            continue
        if state in {"running", "stalled"}:
            fraction = _within_step_fraction(row)
            filled += fraction * estimate
            remain += (1.0 - fraction) * estimate
            continue
        remain += estimate
    pct = 0.0 if planned <= 0 else 100.0 * filled / planned
    return {
        "pct": _clamp_pct(pct),
        "actual_hours": round(filled, 4),
        "planned_hours": round(planned, 4),
        "remaining_estimate_hours": round(remain, 4),
        "known": planned > 0,
    }


def _current_from_plan(
    current: dict[str, Any] | None,
    step_pct: float,
    step_detail: str,
    setup_eta: dict[str, Any],
) -> tuple[dict[str, Any] | None, float, str]:
    """Keep the current step on work the plan counted.

    A step marked do not download stays out of the running sequence. The
    current step is then the next counted plan step.
    """
    rows = []
    for row in setup_eta.get("steps") or []:
        if not isinstance(row, dict) or row.get("counted") is False:
            continue
        hours = row.get("hours")
        if isinstance(hours, (int, float)) and float(hours) > 0:
            rows.append(row)
    if not rows or not current:
        return current, step_pct, step_detail
    tool = str(current.get("tool") or "")
    owned = [
        row for row in rows
        if str(row.get("id") or row.get("name") or "").split(":", 1)[0] == tool
    ]
    if owned:
        running = next(
            (
                row for row in owned
                if row.get("state") in {"running", "stalled"} and row.get("pct") is not None
            ),
            None,
        )
        if running is not None and float(step_pct or 0) == 0.0:
            step_pct = _clamp_pct(float(running.get("pct") or 0))
            step_detail = f"{running.get('name')}: {step_pct:.0f}%"
        return current, step_pct, step_detail
    nxt = next((row for row in rows if row.get("state") in {"running", "stalled"}), None)
    if nxt is None:
        nxt = next((row for row in rows if row.get("state") == "pending"), None)
    if nxt is None:
        return current, step_pct, step_detail
    raw = nxt.get("pct")
    step_pct = 0.0 if raw is None else _clamp_pct(float(raw))
    name = str(nxt.get("name") or nxt.get("id") or "")
    return {"tool": str(nxt.get("id") or name).split(":", 1)[0]}, step_pct, f"{name}: {step_pct:.0f}%"


def build_setup_bars(doc: dict[str, Any] | None) -> dict[str, Any]:
    """Two-bar summary for the environment-setup segment only (not full task).

    Use ``workflow_health()`` for one Overall progress bar across setup + compute.
    """
    doc = doc or {}
    steps = doc.get("orchestrated") or []
    if not steps:
        steps = [
            {k: row.get(k) for k in ("tool", "status", "pct", "message")}
            for row in (doc.get("steps") or [])
            if row.get("tool") in ORCHESTRATED_TOOLS
        ]
    total = len(steps)
    done = sum(1 for s in steps if s.get("status") == "done")
    skipped = sum(1 for s in steps if s.get("status") == "skipped")
    failed = sum(1 for s in steps if s.get("status") == "failed")
    fraction = float(done + skipped)
    active = next((s for s in steps if s.get("status") == "in_progress"), None)
    if active is not None and active.get("pct") is not None:
        try:
            fraction += max(0.0, min(1.0, float(active.get("pct")) / 100.0))
        except (TypeError, ValueError):
            pass
    overall_pct = _clamp_pct(100.0 * fraction / total) if total else 0.0

    current = next(
        (s for s in steps if s.get("status") in ("in_progress", "failed")),
        None,
    )
    if current is None:
        current = next((s for s in steps if s.get("status") == "pending"), None)

    status = str(doc.get("status") or "pending")
    if status == "planned":
        step_pct = 0.0
        first = steps[0].get("tool") if steps else "setup"
        step_detail = f"not started (next {first}) · run_setup_environment(confirm_setup=True)"
        current = None
    elif doc.get("status") == "done":
        step_pct: float | None = 100.0
        step_detail = "environment ready for prepare_run / submit_job"
    elif current and current.get("status") == "failed":
        raw = current.get("pct")
        step_pct = _clamp_pct(float(raw)) if raw is not None else 0.0
        step_detail = f"{current.get('tool')}: {current.get('message') or 'failed'}"
    elif current:
        raw = current.get("pct")
        step_pct = _clamp_pct(float(raw)) if raw is not None else 0.0
        step_detail = f"{current.get('tool')}: {current.get('message') or current.get('status')}"
    elif failed:
        step_pct = 0.0
        step_detail = f"{failed} steps failed; see setup_progress.json"
    else:
        step_pct = 0.0
        step_detail = "waiting for run_setup_environment, or no orchestrated steps yet"

    if not total:
        overall_detail = "setup · 0 steps recorded · plan_setup_environment / run_setup_environment"
    elif status == "planned":
        overall_detail = f"setup · {total} steps planned · waiting for run_setup_environment"
    else:
        overall_detail = f"setup · {done + skipped}/{total} steps"
        if status in {"pending", "in_progress"}:
            overall_detail = f"{overall_detail} [{status}]"

    locked = doc.get("locked_steps")
    if not isinstance(locked, list) or not locked:
        from .request_plan import current_request_plan

        current = current_request_plan() or {}
        estimates = current.get("step_estimates") if isinstance(current.get("step_estimates"), dict) else {}
        stored_locked = estimates.get("locked_steps") if isinstance(estimates, dict) else None
        if isinstance(stored_locked, list):
            locked = [
                row for row in stored_locked
                if isinstance(row, dict) and row.get("kind") == "setup"
            ]
    pull = next((row for row in steps if row.get("tool") == "pull_container_images"), None)
    pull_detail = pull.get("detail") if isinstance(pull, dict) and isinstance(pull.get("detail"), dict) else {}
    image_rows = pull_detail.get("images") if isinstance(pull_detail.get("images"), list) else []
    if isinstance(locked, list) and locked:
        setup_eta = eta_from_locked_steps(locked, steps)
    else:
        from .step_eta import planned_setup_estimate

        recorded = planned_setup_estimate()
        if isinstance(recorded, dict) and recorded.get("steps"):
            setup_eta = recorded
        else:
            from .step_eta import estimate_setup_steps

            plan = doc.get("plan") if isinstance(doc.get("plan"), dict) else {}
            keys = [str(row.get("key")) for row in image_rows if row.get("key")]
            setup_eta = estimate_setup_steps(
                steps,
                assay=plan.get("assay") if isinstance(plan, dict) else None,
                probe=False,
                image_keys=keys or None,
            )
    clock = _align_eta_with_pull(setup_eta, pull if isinstance(pull, dict) else None)
    stalled = bool(clock and clock.get("stopped"))
    if clock is not None and current and current.get("tool") == "pull_container_images":
        step_pct = clock["pct"]
        if stalled:
            step_detail = f"stopped · {step_detail}"
    current, step_pct, step_detail = _current_from_plan(
        current, step_pct, step_detail, setup_eta,
    )
    measured = _bar_from_completed_actual(setup_eta.get("steps") or [])
    if measured["known"]:
        overall_pct = measured["pct"]
        marker = "stopped" if stalled else status
        remain = measured.get("remaining_estimate_hours")
        left = ""
        if isinstance(remain, (int, float)) and float(remain) > 0:
            from .job_resources import format_duration

            left = f" · about {format_duration(float(remain))} left"
        overall_detail = f"setup · share of the plan estimate{left} [{marker}]"
        active_row = next(
            (
                row for row in (setup_eta.get("steps") or [])
                if isinstance(row, dict) and row.get("state") in {"running", "stalled"}
            ),
            None,
        )
        step_left = active_row.get("remaining_hours") if isinstance(active_row, dict) else None
        if isinstance(step_left, (int, float)) and float(step_left) > 0:
            from .job_resources import format_duration

            step_detail = f"{step_detail} · about {format_duration(float(step_left))} left"
    overall_bar = render_bar(overall_pct)
    step_bar = render_bar(step_pct)
    text = "\n".join([
        _bar_line("Overall progress", overall_bar, overall_pct, overall_detail),
        _bar_line("Current step", step_bar, step_pct, step_detail),
    ])
    if setup_eta.get("steps"):
        text = text + "\n" + str(setup_eta.get("progress_text") or "")

    return {
        "overall_pct": overall_pct,
        "actual_hours": measured["actual_hours"],
        "remaining_estimate_hours": measured["remaining_estimate_hours"],
        "setup_eta": setup_eta,
        "step_pct": step_pct,
        "stalled": stalled,
        "current_tool": current.get("tool") if current else None,
        "text": text,
        "done_steps": done,
        "total_steps": total,
        "configured": list(doc.get("configured") or []),
    }


def _image_lock_bytes(key: str) -> int | None:
    path = Path(__file__).resolve().parent.parent / "registry" / "image-lock.yaml"
    try:
        lock = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError:
        return None
    images = lock.get("images") if isinstance(lock, dict) else None
    row = images.get(key) if isinstance(images, dict) else None
    if not isinstance(row, dict):
        return None
    try:
        size = int(row.get("bytes") or 0)
    except (TypeError, ValueError):
        return None
    return size or None


def _byte_label(size: int) -> str:
    if size >= 1 << 30:
        return f"{size / (1 << 30):.1f} GiB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.0f} MiB"
    return f"{size} B"


def installing_image_bytes(
    *,
    sif_bytes: int,
    pull_bytes: int,
    cache_bytes: int,
    baseline: int | None,
) -> int:
    """Bytes written by the pull that is running now.

    The destination ``.sif`` stays empty until conversion finishes, so a live
    pull is measured from this pull's own cache writes. The shared cache also
    holds earlier images, and that whole directory is not this image.
    """
    if int(sif_bytes or 0) > 0:
        return int(sif_bytes)
    added = 0
    if isinstance(baseline, int) and int(cache_bytes or 0) >= baseline:
        added = int(cache_bytes) - baseline
    return max(0, int(pull_bytes or 0), added)


def live_pull_probe_command(containers: str, cache: str) -> str:
    """Shell that reports each image pull and the bytes that pull has written."""
    return (
        f"base={shlex.quote(containers)}; cache={shlex.quote(cache)}; "
        "cache_now=0; "
        "if [ -d \"$cache\" ]; then cache_now=$(du -sb \"$cache\" 2>/dev/null | awk 'NR==1{print $1}'); fi; "
        "for pidf in \"$base\"/*.sif.pull.pid; do "
        "[ -e \"$pidf\" ] || continue; "
        "key=$(basename \"$pidf\" .sif.pull.pid); "
        "pid=$(cat \"$pidf\" 2>/dev/null || true); "
        "state=idle; "
        "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then state=installing; fi; "
        "sif=0; logb=0; rc=; "
        "if [ -f \"$base/$key.sif\" ]; then sif=$(stat -c %s \"$base/$key.sif\" 2>/dev/null || echo 0); fi; "
        "if [ -f \"$base/$key.sif.pull.log\" ]; then logb=$(stat -c %s \"$base/$key.sif.pull.log\" 2>/dev/null || echo 0); fi; "
        "if [ -f \"$base/$key.sif.pull.exit\" ]; then rc=$(cat \"$base/$key.sif.pull.exit\" 2>/dev/null || true); fi; "
        "pid_m=0; log_m=0; sif_m=0; pullb=0; base0=; "
        "if [ -f \"$pidf\" ]; then pid_m=$(stat -c %Y \"$pidf\" 2>/dev/null || echo 0); fi; "
        "if [ -f \"$base/$key.sif.pull.log\" ]; then log_m=$(stat -c %Y \"$base/$key.sif.pull.log\" 2>/dev/null || echo 0); fi; "
        "if [ -f \"$base/$key.sif\" ]; then sif_m=$(stat -c %Y \"$base/$key.sif\" 2>/dev/null || echo 0); fi; "
        "if [ -f \"$base/$key.sif.pull.cache0\" ]; then base0=$(cat \"$base/$key.sif.pull.cache0\" 2>/dev/null || true); fi; "
        "if [ -d \"$cache\" ] && [ \"${pid_m:-0}\" -gt 0 ]; then "
        "pullb=$(find \"$cache\" -type f -printf '%T@ %s\\n' 2>/dev/null | "
        "awk -v start=\"$pid_m\" '($1+0) >= start {s+=$2} END{print s+0}'); "
        "fi; "
        "echo PULL \"$key\" \"$state\" \"${sif:-0}\" \"${logb:-0}\" \"${rc:-none}\" "
        "\"${pid_m:-0}\" \"${log_m:-0}\" \"${sif_m:-0}\" \"${pullb:-0}\" \"${cache_now:-0}\" \"${base0:-none}\"; "
        "done; "
        "for sif in \"$base\"/*.sif; do "
        "[ -e \"$sif\" ] || continue; "
        "key=$(basename \"$sif\" .sif); "
        "size=$(stat -c %s \"$sif\" 2>/dev/null || echo 0); "
        "echo SIF \"$key\" \"${size:-0}\"; "
        "done"
    )


def _field_int(parts: list[str], index: int) -> int:
    if len(parts) <= index:
        return 0
    try:
        return int(parts[index])
    except ValueError:
        return 0


def _elapsed_hours(start: float, end: float) -> float | None:
    if start <= 0 or end <= start:
        return None
    return (end - start) / 3600.0


def _image_estimate_hours(keys: list[str]) -> dict[str, float]:
    from .step_eta import estimate_setup_steps, planned_setup_estimate

    hours: dict[str, float] = {}
    recorded = planned_setup_estimate()
    if isinstance(recorded, dict):
        for row in recorded.get("steps") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "")
            value = row.get("hours")
            if name in keys and isinstance(value, (int, float)):
                hours[name] = float(value)
    missing = [key for key in keys if key not in hours]
    if not missing:
        return hours
    priced = estimate_setup_steps(
        [{"tool": "pull_container_images"}],
        image_keys=missing,
        probe=False,
    )
    for row in priced.get("steps") or []:
        if not isinstance(row, dict) or row.get("counted") is False:
            continue
        value = row.get("hours")
        if isinstance(value, (int, float)) and float(value) > 0:
            hours[str(row.get("name") or "")] = float(value)
    return hours


def _pull_clock_message(key: str, state_label: str, image: dict[str, Any]) -> str:
    from .job_resources import format_duration

    elapsed = image.get("elapsed_hours")
    estimated = image.get("estimated_hours")
    done_amount = image.get("bytes")
    total_amount = image.get("expected")
    amount = ""
    if (
        isinstance(done_amount, (int, float))
        and isinstance(total_amount, (int, float))
        and float(total_amount) > 0
    ):
        amount = f"{_byte_label(int(done_amount))} / {_byte_label(int(total_amount))}"
    if isinstance(elapsed, (int, float)) and isinstance(estimated, (int, float)) and estimated > 0:
        clock = f"{format_duration(float(elapsed))} elapsed / {format_duration(float(estimated))} estimated"
        return f"{key} {state_label}, {amount}, {clock}" if amount else f"{key} {state_label}, {clock}"
    if amount:
        return f"{key} {state_label}, {amount}"
    if isinstance(estimated, (int, float)) and estimated > 0:
        return f"{key} {state_label}, about {format_duration(float(estimated))}, no clock started"
    return f"{key} {state_label}"


def _align_eta_with_pull(setup_eta: dict[str, Any], pull: dict[str, Any] | None) -> dict[str, Any] | None:
    """Fill each priced row from elapsed time over its estimate."""
    if not isinstance(pull, dict):
        return None
    detail = pull.get("detail") if isinstance(pull.get("detail"), dict) else {}
    images = detail.get("images") if isinstance(detail.get("images"), list) else []
    if not images:
        return None
    by_key = {str(image.get("key")): image for image in images if isinstance(image, dict)}
    matched = False
    for row in setup_eta.get("steps") or []:
        if not isinstance(row, dict):
            continue
        image = by_key.get(str(row.get("name") or "")) or by_key.get(str(row.get("id") or ""))
        if image is None:
            continue
        matched = True
        _apply_image_clock(row, image)
    if not matched:
        for row in setup_eta.get("steps") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or row.get("id") or "")
            if name.split(":", 1)[0] != "pull_container_images":
                continue
            hours = row.get("hours")
            if not isinstance(hours, (int, float)) or float(hours) <= 0 or row.get("counted") is False:
                continue
            try:
                pct = max(0.0, min(100.0, float(pull.get("pct") or 0)))
            except (TypeError, ValueError):
                pct = 0.0
            row["pct"] = pct
            row["state"] = "stalled" if detail.get("stopped") else "running"
            row["remaining_hours"] = float(hours) * (1.0 - pct / 100.0)
            matched = True
    if not matched:
        return None
    image_rows = [
        row for row in (setup_eta.get("steps") or [])
        if isinstance(row, dict) and (
            str(row.get("name") or "") in by_key or str(row.get("id") or "") in by_key
        )
    ]
    measured = _bar_from_completed_actual(image_rows or (setup_eta.get("steps") or []))
    _refresh_eta_text(setup_eta)
    return {
        "pct": measured["pct"],
        "stopped": bool(detail.get("stopped")),
    }


def _apply_image_clock(row: dict[str, Any], image: dict[str, Any]) -> None:
    hours = row.get("hours")
    state = str(image.get("state") or "")
    if not isinstance(hours, (int, float)) or float(hours) <= 0 or row.get("counted") is False:
        if state == "installed":
            row["state"] = "done"
            row["pct"] = 100.0
            row["remaining_hours"] = 0.0
        return
    estimate = float(hours)
    if state == "installed":
        elapsed = image.get("elapsed_hours")
        row["state"] = "done"
        row["pct"] = 100.0
        row["remaining_hours"] = 0.0
        if isinstance(elapsed, (int, float)):
            row["actual_hours"] = float(elapsed)
        return
    elapsed = image.get("elapsed_hours")
    done_amount = image.get("bytes")
    total_amount = image.get("expected")
    if (
        isinstance(done_amount, (int, float))
        and float(done_amount) > 0
        and isinstance(total_amount, (int, float))
        and float(total_amount) > 0
    ):
        row["completed_amount"] = float(done_amount)
        row["total_amount"] = float(total_amount)
    fraction = _within_step_fraction({
        **row,
        "elapsed_hours": elapsed,
        "hours": estimate,
    })
    if state == "failed":
        row["state"] = "failed"
    elif state == "stalled":
        row["state"] = "stalled"
    elif state == "installing":
        row["state"] = "running"
    else:
        row["state"] = "pending"
    row["pct"] = round(100.0 * fraction, 2)
    row["remaining_hours"] = estimate * (1.0 - fraction)
    row["elapsed_hours"] = elapsed


def _refresh_eta_text(setup_eta: dict[str, Any]) -> None:
    from .job_resources import format_duration

    bits: list[str] = []
    left = 0.0
    for row in setup_eta.get("steps") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("id") or "")
        if row.get("counted") is False:
            bits.append(f"{name} not counted")
            continue
        hours = row.get("hours")
        state = str(row.get("state") or "pending")
        remaining = row.get("remaining_hours")
        if state == "done":
            actual = row.get("actual_hours")
            if isinstance(actual, (int, float)):
                bits.append(f"{name} actual {format_duration(float(actual))}")
            else:
                bits.append(f"{name} done")
        elif state == "failed":
            remain_bit = (
                f" · about {format_duration(float(remaining))} left"
                if isinstance(remaining, (int, float)) and float(remaining) > 0
                else ""
            )
            bits.append(f"{name} failed{remain_bit}")
            if isinstance(remaining, (int, float)):
                left += float(remaining)
        elif state == "stalled":
            pct = row.get("pct")
            progress = f"{float(pct):.0f}% · " if isinstance(pct, (int, float)) else ""
            remain_bit = (
                f" · about {format_duration(float(remaining))} left"
                if isinstance(remaining, (int, float)) and float(remaining) > 0
                else ""
            )
            bits.append(f"{name} {progress}stopped{remain_bit}")
            if isinstance(remaining, (int, float)):
                left += float(remaining)
        elif state == "running" and isinstance(hours, (int, float)):
            elapsed = row.get("elapsed_hours")
            pct = row.get("pct")
            progress = f"{float(pct):.0f}% · " if isinstance(pct, (int, float)) else ""
            clock = ""
            if isinstance(elapsed, (int, float)):
                clock = (
                    f"{format_duration(float(elapsed))} elapsed"
                    f" / {format_duration(float(hours))} estimated"
                )
            remain_bit = (
                f"about {format_duration(float(remaining))} left"
                if isinstance(remaining, (int, float)) and float(remaining) > 0
                else ""
            )
            bits.append(" · ".join(part for part in (f"{name} {progress}{clock}".strip(), remain_bit) if part))
            if isinstance(remaining, (int, float)):
                left += float(remaining)
        elif isinstance(hours, (int, float)):
            pct = row.get("pct")
            progress = f"{float(pct):.0f}% · " if isinstance(pct, (int, float)) else ""
            bits.append(f"{name} {progress}about {format_duration(float(hours))} left")
            left += float(hours)
    planned_parts = [
        float(row["hours"]) for row in (setup_eta.get("steps") or [])
        if isinstance(row, dict)
        and row.get("counted") is not False
        and isinstance(row.get("hours"), (int, float))
        and float(row["hours"]) > 0
    ]
    planned = round(sum(planned_parts), 4) if planned_parts else 0.0
    setup_eta["planned_hours"] = planned
    setup_eta["total_hours"] = planned
    setup_eta["remaining_hours"] = round(left, 4)
    progress = ["Setup and downloads"]
    if bits:
        progress.append("Steps: " + "; ".join(bits))
    progress.append("about " + format_duration(left) + " left")
    setup_eta["text"] = "\n".join(progress)
    setup_eta["progress_text"] = "\n".join(progress)


def _failed_pull_message(images: list[dict[str, Any]]) -> str:
    """Name each failed image with the exit code and the log that holds the error."""
    parts: list[str] = []
    for image in images:
        if image.get("state") != "failed":
            continue
        key = str(image.get("key") or "image")
        rc = image.get("rc") or "unknown"
        path = str(image.get("log_path") or "the pull log")
        line = f"{key} exit {rc}, log {path}"
        tail = str(image.get("log_tail") or "").strip().splitlines()
        if tail:
            line += f": {tail[-1]}"
        parts.append(line)
    if not parts:
        return "Stopped. An image failed to install."
    return "Stopped. " + "; ".join(parts) + "."


def _attach_pull_logs(ex: Executor, containers: str, images: list[dict[str, Any]]) -> None:
    """Read each failed pull log in full. The probe only records its size."""
    failed = [image for image in images if image.get("state") == "failed" and image.get("log_path")]
    if not failed or not containers:
        return
    parts: list[str] = []
    for image in failed:
        key = str(image.get("key") or "")
        path = str(image.get("log_path") or "")
        parts.append(
            f"printf 'LOG %s\\n' {shlex.quote(key)}; "
            f"cat {shlex.quote(path)} 2>/dev/null; "
            "printf '\\nLOGEND\\n'"
        )
    try:
        result = ex.run("; ".join(parts), timeout=30, effect=False)
    except Exception:
        return
    current = ""
    chunks: dict[str, list[str]] = {}
    for line in (result.stdout or "").splitlines():
        if line.startswith("LOG ") and line != "LOGEND":
            current = line[4:].strip()
            chunks[current] = []
            continue
        if line == "LOGEND":
            current = ""
            continue
        if current:
            chunks.setdefault(current, []).append(line)
    for image in failed:
        tail = "\n".join(chunks.get(str(image.get("key") or ""), [])).strip()
        if tail:
            image["log_tail"] = tail


def stopped_setup_note(progress: dict[str, Any]) -> str:
    """Explain a stopped setup without treating every failure as a dead download."""
    stopped = str(progress.get("stopped_at") or "a step")
    error = str(progress.get("stopped_error") or "a step failed")
    if stopped == "pull_container_images":
        follow = (
            "The pull process has exited. "
            "run_setup_environment(confirm_setup=True) retries the failed images "
            "and installs any that have not started."
        )
    else:
        follow = (
            "A download that is still running is not this failure. "
            "Later steps wait until that download finishes and the expected file is on disk."
        )
    return f"Setup stopped at {stopped}: {error}. {follow}"


def apply_live_pull_feedback(cfg: Config, ex: Executor, doc: dict[str, Any]) -> dict[str, Any]:
    """Move the current-step bar from the image install that is running now."""
    if not doc or str(doc.get("status") or "") not in {"in_progress", "failed"}:
        return doc
    from .workspace_layout import workspace_layout_for_cfg

    layout = workspace_layout_for_cfg(cfg)
    containers = str(layout.get("containers") or "")
    cache = str(layout.get("apptainer_cache") or "")
    if not containers:
        return doc
    command = live_pull_probe_command(containers, cache)
    try:
        result = ex.run(command, timeout=60, effect=False)
    except Exception:
        return doc
    if not result.ok:
        return doc
    found: dict[str, dict[str, Any]] = {}
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "SIF":
            key = parts[1]
            try:
                sif_bytes = int(parts[2])
            except ValueError:
                continue
            found.setdefault(key, {"state": "idle", "sif": sif_bytes, "log": 0, "rc": "0"})
            if int(found[key].get("sif") or 0) <= 0:
                found[key]["sif"] = sif_bytes
            continue
        if len(parts) < 5 or parts[0] != "PULL":
            continue
        key = parts[1]
        try:
            sif_bytes = int(parts[3])
            log_bytes = int(parts[4])
        except ValueError:
            continue
        rc = parts[5] if len(parts) > 5 and parts[5] != "none" else ""
        baseline = None
        if len(parts) > 11 and parts[11] not in {"", "none"}:
            try:
                baseline = int(parts[11])
            except ValueError:
                baseline = None
        found[key] = {
            "state": parts[2],
            "sif": sif_bytes,
            "log": log_bytes,
            "rc": rc,
            "pid_mtime": _field_int(parts, 6),
            "log_mtime": _field_int(parts, 7),
            "sif_mtime": _field_int(parts, 8),
            "pull": _field_int(parts, 9),
            "cache_now": _field_int(parts, 10),
            "baseline": baseline,
        }
    if not found:
        return doc
    keys = [str(key) for key in (doc.get("image_keys") or []) if key]
    caller = str((doc.get("plan") or {}).get("caller") or "")
    if not keys and caller:
        from .step_eta import plan_image_keys

        keys = plan_image_keys(caller)
    if not keys:
        keys = list(found)
    images: list[dict[str, Any]] = []
    now = time.time()
    installing = ""
    for key in keys:
        expected = _image_lock_bytes(key) or 0
        row = found.get(key) or found.get(key.lower()) or {}
        state = str(row.get("state") or "missing")
        sif_bytes = int(row.get("sif") or 0)
        rc = str(row.get("rc") or "")
        pid_m = float(row.get("pid_mtime") or 0)
        log_m = float(row.get("log_mtime") or 0)
        sif_m = float(row.get("sif_mtime") or 0)
        installed = state != "installing" and sif_bytes > 0 and rc in {"", "0"}
        if expected <= 0 and sif_bytes > 0:
            expected = sif_bytes
        image = {
            "key": key,
            "bytes": sif_bytes,
            "expected": expected,
            "elapsed_hours": None,
            "log_path": f"{containers.rstrip('/')}/{key}.sif.pull.log",
        }
        if rc:
            image["rc"] = rc
        if installed:
            image["state"] = "installed"
            image["elapsed_hours"] = _elapsed_hours(pid_m, sif_m)
        elif state == "installing":
            # The pull log stays quiet while apptainer writes the live output
            # to a temporary file. A live process is still installing.
            image["state"] = "installing"
            image["bytes"] = installing_image_bytes(
                sif_bytes=sif_bytes,
                pull_bytes=int(row.get("pull") or 0),
                cache_bytes=int(row.get("cache_now") or 0),
                baseline=row.get("baseline") if isinstance(row.get("baseline"), int) else None,
            )
            image["elapsed_hours"] = _elapsed_hours(pid_m, now)
            installing = key
        elif rc and rc != "0":
            image["state"] = "failed"
            image["elapsed_hours"] = _elapsed_hours(pid_m, log_m or now)
        else:
            image["state"] = "missing"
        images.append(image)
    hours_by_key = _image_estimate_hours(keys)
    filled = 0.0
    remain = 0.0
    for image in images:
        hours = float(hours_by_key.get(image["key"]) or 0.0)
        image["estimated_hours"] = hours
        if hours <= 0:
            continue
        if image["state"] == "installed":
            filled += hours
        elif image["state"] in {"installing", "stalled"}:
            done_amount = image.get("bytes")
            fraction = _within_step_fraction({
                "completed_amount": done_amount if isinstance(done_amount, (int, float)) and float(done_amount) > 0 else None,
                "total_amount": image.get("expected"),
                "elapsed_hours": image.get("elapsed_hours"),
                "hours": hours,
            })
            filled += fraction * hours
            remain += (1.0 - fraction) * hours
        else:
            remain += hours
    total_hours = filled + remain
    if total_hours <= 0 and not images:
        return doc
    pct = 0.0 if total_hours <= 0 else 100.0 * filled / total_hours
    incomplete = any(image["state"] != "installed" for image in images)
    stopped = incomplete and not installing
    installed_names = [image["key"] for image in images if image["state"] == "installed"]
    missing_names = [image["key"] for image in images if image["state"] == "missing"]
    failed_names = [image["key"] for image in images if image["state"] == "failed"]
    _attach_pull_logs(ex, containers, images)
    if installing:
        current = next(image for image in images if image["key"] == installing)
        message = _pull_clock_message(installing, "installing", current)
    elif any(image["state"] == "stalled" for image in images):
        current = next(image for image in images if image["state"] == "stalled")
        message = _pull_clock_message(
            str(current["key"]),
            "stalled, no new install output for 10 minutes",
            current,
        )
    elif failed_names:
        message = _failed_pull_message(images)
    elif installed_names and missing_names:
        message = (
            f"Stopped. {', '.join(installed_names)} installed. "
            f"{', '.join(missing_names)} have not started."
        )
    elif installed_names:
        message = f"{', '.join(installed_names)} installed at the target path."
    else:
        message = "Stopped. Images are not installed at the target path"
    doc = deepcopy(doc)
    detail = {
        "measured": True,
        "by": "actual_completed_plus_remaining_estimate",
        "stopped": stopped,
        "images": images,
    }
    for collection in (doc.get("orchestrated") or [], doc.get("steps") or []):
        for row in collection:
            if row.get("tool") == "pull_container_images":
                if failed_names and not installing:
                    row["status"] = "failed"
                elif pct < 100:
                    row["status"] = "in_progress"
                else:
                    row["status"] = row.get("status") or "in_progress"
                row["pct"] = round(pct, 2)
                row["message"] = message
                row["detail"] = detail
    if failed_names and not installing:
        doc["status"] = "failed"
        doc["stopped_at"] = "pull_container_images"
        doc["stopped_error"] = message
    elif installing and str(doc.get("status") or "") == "failed":
        if str(doc.get("stopped_at") or "") != "pull_container_images":
            doc["status"] = "in_progress"
    return doc


def setup_running_note(doc: dict[str, Any]) -> str:
    """Tell a finished image apart from a pull that is still writing."""
    images: list[dict[str, Any]] = []
    for row in list(doc.get("steps") or []) + list(doc.get("orchestrated") or []):
        if row.get("tool") != "pull_container_images":
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        found = detail.get("images")
        if isinstance(found, list) and found:
            images = found
    installed = [str(row.get("key")) for row in images if row.get("state") == "installed"]
    missing = [str(row.get("key")) for row in images if row.get("state") == "missing"]
    installing = [row for row in images if row.get("state") == "installing"]
    stalled = [str(row.get("key")) for row in images if row.get("state") == "stalled"]
    if stalled and not installing:
        return f"Stalled. {', '.join(stalled)} has had no new install output for 10 minutes."
    failed = [row for row in images if row.get("state") == "failed"]
    if failed and not installing:
        waiting = f" {', '.join(missing)} have not started." if missing else ""
        return (
            f"{_failed_pull_message(images)}{waiting} "
            "The pull process has exited. "
            "run_setup_environment(confirm_setup=True) retries the failed images "
            "and installs any that have not started."
        )
    if images and not installing and installed and missing:
        return (
            f"Stopped. {', '.join(installed)} are already in the target directory, with no download running. "
            f"{', '.join(missing)} have not started. "
            "Running setup again installs only the missing images."
        )
    return "Setup is running. The progress bars below are the current state. Do not start another setup."


def _apply_open_demo_pct(doc: dict[str, Any]) -> dict[str, Any]:
    """Fill a planned demo download from bytes already on the host.

    Packages the plan marked do not download stay uncounted. Only a counted
    package receives its own measured percent, and that percent fills the
    hours the plan already assigned.
    """
    counted = []
    for row in doc.get("locked_steps") or []:
        if not isinstance(row, dict) or not row.get("counted"):
            continue
        tool = str(row.get("id") or row.get("name") or "").split(":", 1)[0]
        hours = row.get("hours")
        if tool != "prepare_demo" or not isinstance(hours, (int, float)) or float(hours) <= 0:
            continue
        counted.append(row)
    if not counted:
        return doc
    open_demo = any(
        isinstance(row, dict)
        and row.get("tool") == "prepare_demo"
        and row.get("status") == "in_progress"
        for row in list(doc.get("orchestrated") or []) + list(doc.get("steps") or [])
    )
    if not open_demo:
        return doc
    try:
        from .demo_packages import demo_download_health

        demo = demo_download_health()
    except Exception:
        return doc
    packages = demo.get("packages") if isinstance(demo, dict) else None
    if not demo.get("ok") or not isinstance(packages, list):
        return doc
    by_name = {
        str(row.get("package")): row.get("pct")
        for row in packages
        if isinstance(row, dict)
    }
    for row in counted:
        ident = str(row.get("id") or "")
        name = ident.split(":", 1)[1] if ":" in ident else str(row.get("name") or "")
        measured = by_name.get(name)
        if isinstance(measured, (int, float)):
            row["measured_pct"] = float(measured)
    return doc


_SETUP_FINISHED = frozenset({"done", "skipped"})


def first_unfinished_setup_step(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """The earliest setup step that has not finished, in recorded order."""
    if not isinstance(doc, dict):
        return None
    steps = [
        row for row in (doc.get("steps") or [])
        if isinstance(row, dict) and str(row.get("tool") or "").strip()
    ]
    pending = [
        row for row in steps
        if str(row.get("status") or "pending").lower() not in _SETUP_FINISHED
    ]
    if not pending:
        return None
    current = pending[0]
    tool = str(current.get("tool") or "")
    status = str(current.get("status") or "pending").lower()
    if status == "failed":
        error = f"{tool} failed. Later steps stay unstarted."
    elif status == "in_progress":
        error = f"{tool} is still running. Later steps stay unstarted until it finishes."
    else:
        error = f"{tool} has not finished. Later steps stay unstarted."
    return {
        "tool": tool,
        "status": status,
        "remaining": [str(row.get("tool") or "") for row in pending],
        "error": error,
    }


def bars_for_recorded_setup(
    cfg: Config,
    ex: Executor | None = None,
    doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Overall progress plan bar plus the current step. Setup numbers stay inside that bar."""
    writer = SetupProgressWriter(cfg, ex or Executor(cfg.execution))
    if doc is None:
        doc = writer.load()
    segment = build_setup_bars(doc)
    plan = doc.get("plan") if isinstance(doc.get("plan"), dict) else {}
    from .workflow_progress import present_full_bars

    return present_full_bars(
        plan=plan,
        setup_doc=doc,
        setup_bars=segment,
    ) or segment


def setup_blocks_submit(cfg: Config, ex: Executor | None = None) -> dict[str, Any] | None:
    """Refuse a later job while a recorded setup step is still unfinished."""
    writer = SetupProgressWriter(cfg, ex or Executor(cfg.execution))
    doc = writer.load()
    found = first_unfinished_setup_step(doc)
    if not found:
        return None
    return {
        "ok": False,
        "submitted": False,
        "in_progress": found["status"] == "in_progress",
        "blocked_by": found["tool"],
        "setup_status": found["status"],
        "not_run": found["remaining"],
        "error": found["error"],
        "bars": bars_for_recorded_setup(cfg, ex, doc),
    }


def _mark_confirmed_manual_steps(cfg: Config, doc: dict[str, Any]) -> dict[str, Any]:
    """Show a confirmed work directory as done. The approval lives in this same file."""
    from .workdir import workdir_is_confirmed

    conf = doc.get("confirmations") if isinstance(doc, dict) and isinstance(doc.get("confirmations"), dict) else {}
    confirmed = bool(conf.get("workdir") or conf.get("workspace_create") or workdir_is_confirmed(cfg))
    if not doc or not confirmed:
        return doc
    doc = deepcopy(doc)
    done = {
        "tool": "plan_workdir",
        "status": "done",
        "pct": 100.0,
        "message": "workdir confirmed",
    }
    orch = doc.get("orchestrated")
    if not isinstance(orch, list) or not orch:
        source = doc.get("steps") if isinstance(doc.get("steps"), list) else []
        doc["orchestrated"] = [dict(item) for item in source if isinstance(item, dict)]
    for key in ("orchestrated", "steps"):
        rows = doc.get(key)
        if not isinstance(rows, list):
            continue
        found = False
        for item in rows:
            if isinstance(item, dict) and item.get("tool") == "plan_workdir":
                item["status"] = "done"
                item["pct"] = 100.0
                item["message"] = "workdir confirmed"
                found = True
        if not found:
            rows.append(dict(done))
    return doc


def read_setup_progress(cfg: Config, ex: Executor | None = None) -> dict[str, Any]:
    ex = ex or Executor(cfg.execution)
    writer = SetupProgressWriter(cfg, ex)
    on_disk = writer.load()
    progress_present = setup_has_started(on_disk)
    doc = on_disk
    planned_only = False
    if not doc:
        summary = _load_setup_summary(cfg, ex)
        tools = summary.get("orchestrated_tools") or []
        if tools:
            doc = planned_setup_doc(tools)
            planned_only = True
    if doc:
        before = json.dumps(doc.get("steps") or [], sort_keys=True, ensure_ascii=False)
        doc = enrich_setup_doc_from_pull_checkpoints(cfg, ex, doc)
        doc = apply_live_pull_feedback(cfg, ex, doc)
        after = json.dumps(doc.get("steps") or [], sort_keys=True, ensure_ascii=False)
        if progress_present and after != before:
            writer.save(doc)
        doc = _apply_open_demo_pct(doc)
        doc = _mark_confirmed_manual_steps(cfg, doc)
    bars = build_setup_bars(doc)
    return {
        "ok": True,
        "progress_present": progress_present,
        "planned_only": planned_only,
        "path": writer.path,
        "progress": doc,
        "bars": bars,
    }


def merge_inventory_item(
    inventory: list[dict[str, Any]],
    *,
    category: str,
    name: str,
    status: str,
    detail: dict[str, Any] | None = None,
) -> None:
    inventory.append({
        "category": category,
        "name": name,
        "status": status,
        "detail": detail or {},
    })
