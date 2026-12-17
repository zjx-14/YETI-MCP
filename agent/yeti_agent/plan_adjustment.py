"""Record one user change against the current task.

A stated value replaces only that field. A confirmed plan is left in place
until ``plan_request`` is confirmed again. Completed executions stay on the task.
"""

from __future__ import annotations

import re
from typing import Any

from .clarification import extract_facts, remember_fact

_STEP_EFFECT = {
    "caller": {"rerun": ("caller", "motif", "evaluate"), "reuse": ("setup",), "confirm": ("caller",)},
    "genome": {"rerun": ("caller", "motif", "genetic"), "reuse": (), "confirm": ("genome",)},
    "assay": {"rerun": ("caller",), "reuse": (), "confirm": ("assay", "caller")},
    "bam": {"rerun": ("caller",), "reuse": ("genetic",), "confirm": ("bam",)},
    "peaks": {"rerun": ("caller", "motif"), "reuse": (), "confirm": ("peaks",)},
    "fragments": {"rerun": ("caller",), "reuse": (), "confirm": ("fragments",)},
    "execution": {"rerun": ("setup",), "reuse": (), "confirm": ("execution",)},
}


def _execution_choice(text: str) -> str | None:
    if re.search(r"\b(local|this machine)\b", text or "", flags=re.I):
        return "local"
    if re.search(r"\b(hpc|slurm|cluster)\b", text or "", flags=re.I):
        return "hpc"
    return None


def apply_user_adjustment(task: dict[str, Any], text: str) -> dict[str, Any]:
    """Apply facts the user just stated. Other confirmed facts stay."""
    incoming = extract_facts(text or "")
    execution = _execution_choice(text or "")
    if execution:
        incoming["execution"] = execution
    facts = task.setdefault("facts", {})
    changes: list[dict[str, Any]] = []
    for key, value in incoming.items():
        previous = facts.get(key)
        if previous == value:
            continue
        remember_fact(task, key, value, "user")
        changes.append({"parameter": key, "previous": previous, "value": value})
    plan = task.get("request_plan") if isinstance(task.get("request_plan"), dict) else None
    frozen = bool(task.get("plan_confirmed") and plan is not None)
    rerun: set[str] = set()
    reuse: set[str] = set()
    confirm: set[str] = set()
    for change in changes:
        effect = _STEP_EFFECT.get(str(change["parameter"]), {"rerun": (), "reuse": (), "confirm": (change["parameter"],)})
        rerun.update(effect["rerun"])
        reuse.update(effect["reuse"])
        confirm.update(effect["confirm"])
    reuse -= rerun
    done = [
        str(item.get("tool"))
        for item in (task.get("executions") or [])
        if isinstance(item, dict) and item.get("tool")
    ]
    record = {
        "text": text,
        "changes": changes,
        "unchanged": sorted(key for key in facts if key not in incoming),
        "frozen_plan_changed": False,
        "needs_reconfirm": bool(frozen and changes),
        "reuse": sorted(reuse),
        "rerun": sorted(rerun),
        "confirm": sorted(confirm),
        "blocked": [],
        "completed_kept": done,
    }
    if frozen and changes:
        task["plan_stale"] = True
        proposed = dict(plan)
        for change in changes:
            proposed[str(change["parameter"])] = change["value"]
        task["pending_plan"] = proposed
        record["pending_plan"] = True
        record["prior_caller"] = plan.get("caller")
        record["prior_genome"] = plan.get("genome")
    if changes:
        task.setdefault("adjustments", []).append(record)
    return record
