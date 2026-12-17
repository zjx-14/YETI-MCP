"""Persist and load job workflow scope for progress bars and monitoring.

``job_scope.json`` is written beside every run and is the preferred scope.
Progress artifacts, including ``spec.json``, are read in full.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .request_plan import _GOAL_STAGES, _stages

JOB_SCOPE_FILENAME = "job_scope.json"

_SCOPE_SOURCE_KEYS = (
    JOB_SCOPE_FILENAME,
    "spec.json",
    "caller.spec.json",
    "pipeline_job.json",
)


def normalize_scope_stage(stage: str) -> str:
    raw = str(stage or "").strip()
    if not raw:
        return raw
    if raw in {"motif_import", "footprint_consensus", "unannotated_consensus"}:
        return "motif"
    if raw in {"finemap", "finemap_rss"}:
        return "finemapping"
    return raw


def resolve_scope_for_run(
    *,
    request_plan: dict[str, Any] | None = None,
    job_stage: str | None = None,
    workflow_stage_labels: list[str] | None = None,
) -> tuple[str | None, list[str]]:
    """Derive persisted scope from the confirmed request plan or the job being prepared."""
    plan = request_plan or {}
    goal = str(plan.get("goal") or "").strip() or None
    if workflow_stage_labels:
        stages = [normalize_scope_stage(str(s)) for s in workflow_stage_labels if str(s).strip()]
        return goal, stages or ["caller"]
    raw_stages = plan.get("stages")
    if isinstance(raw_stages, list) and raw_stages:
        stages = [normalize_scope_stage(str(s)) for s in raw_stages if str(s).strip()]
        return goal, stages
    if goal:
        input_mode = str(plan.get("input_mode") or "call_with_registry")
        metrics_axis = plan.get("metrics_axis")
        return goal, [normalize_scope_stage(s) for s in _stages(goal, input_mode, metrics_axis)]
    js = str(job_stage or "").strip()
    if js == "caller":
        return None, ["caller"]
    if js == "benchmark":
        return None, ["caller", "motif", "evaluate"]
    if js:
        return None, [normalize_scope_stage(js)]
    return None, ["caller"]


def build_job_scope_record(
    *,
    goal: str | None,
    workflow_stages: list[str],
    caller: str | None = None,
    stage: str | None = None,
    source: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "workflow_stages": list(workflow_stages),
        "source": source,
    }
    if goal:
        record["goal"] = goal
    if caller:
        record["caller"] = caller
    if stage:
        record["stage"] = stage
    return record


def merge_scope_into_spec(
    payload: dict[str, Any],
    *,
    goal: str | None,
    workflow_stages: list[str],
) -> dict[str, Any]:
    """Put scope keys first so partial reads still see them if scope file is missing."""
    rest = dict(payload)
    for key in ("goal", "workflow_stages"):
        rest.pop(key, None)
    head: dict[str, Any] = {}
    if goal:
        head["goal"] = goal
    if workflow_stages:
        head["workflow_stages"] = list(workflow_stages)
    for key in ("stage", "caller", "job_name"):
        if key in rest:
            head[key] = rest.pop(key)
    return {**head, **rest}


def finalize_spec_payload(
    payload: dict[str, Any],
    *,
    source: str,
    request_plan: dict[str, Any] | None = None,
    job_stage: str | None = None,
    workflow_stage_labels: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    goal, stages = resolve_scope_for_run(
        request_plan=request_plan,
        job_stage=job_stage or str(payload.get("stage") or ""),
        workflow_stage_labels=workflow_stage_labels,
    )
    caller = payload.get("caller")
    record = build_job_scope_record(
        goal=goal,
        workflow_stages=stages,
        caller=str(caller) if caller else None,
        stage=str(payload.get("stage") or job_stage or "") or None,
        source=source,
    )
    merged = merge_scope_into_spec(payload, goal=goal, workflow_stages=stages)
    return merged, record


def workflow_stages_from_spec_text(text: str) -> tuple[list[str] | None, str | None]:
    """Read scope from spec or pipeline JSON; regex fallbacks when JSON is truncated."""
    if not text.strip():
        return None, None
    body: dict[str, Any] | None = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            body = parsed
    except json.JSONDecodeError:
        body = None
    if body is not None:
        return _scope_from_dict(body)
    return _scope_from_regex(text)


def _scope_from_dict(body: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    goal = str(body.get("goal") or "").strip() or None
    raw = body.get("workflow_stages")
    stages: list[str] | None = None
    if isinstance(raw, list) and raw:
        stages = [normalize_scope_stage(str(s)) for s in raw if str(s).strip()]
    elif goal and goal in _GOAL_STAGES:
        stages = [normalize_scope_stage(s) for s in _GOAL_STAGES[goal]]
    elif str(body.get("stage") or "") == "caller":
        stages = ["caller"]
    elif str(body.get("stage") or "") == "benchmark":
        inner = str(body.get("inner_cmd") or "")
        found = re.findall(r"\[benchmark\] stage=(\S+)", inner)
        if found:
            stages = [normalize_scope_stage(s) for s in found]
    return stages, goal


def _scope_from_regex(text: str) -> tuple[list[str] | None, str | None]:
    goal_m = re.search(r'"goal"\s*:\s*"([^"]+)"', text)
    goal = goal_m.group(1).strip() if goal_m else None
    stages: list[str] | None = None
    wf_m = re.search(r'"workflow_stages"\s*:\s*\[(.*?)\]', text, re.DOTALL)
    if wf_m:
        inner = wf_m.group(1)
        quoted = re.findall(r'"([^"]+)"', inner)
        if quoted:
            stages = [normalize_scope_stage(s) for s in quoted]
    if stages is None and goal and goal in _GOAL_STAGES:
        stages = [normalize_scope_stage(s) for s in _GOAL_STAGES[goal]]
    if stages is None and re.search(r'"stage"\s*:\s*"caller"', text):
        stages = ["caller"]
    if stages is None:
        found = re.findall(r"\[benchmark\] stage=(\S+)", text)
        if found:
            stages = [normalize_scope_stage(s) for s in found]
    return stages, goal


def scope_fields_from_present(present: dict[str, str]) -> dict[str, Any]:
    for key in _SCOPE_SOURCE_KEYS:
        text = present.get(key, "")
        if not text.strip():
            continue
        if key == JOB_SCOPE_FILENAME:
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(body, dict) and body.get("workflow_stages"):
                stages = [
                    normalize_scope_stage(str(s))
                    for s in body["workflow_stages"]
                    if str(s).strip()
                ]
                if stages:
                    out: dict[str, Any] = {"workflow_stages": stages}
                    goal = str(body.get("goal") or "").strip()
                    if goal:
                        out["goal"] = goal
                    stage = str(body.get("stage") or "").strip()
                    if stage:
                        out["stage"] = stage
                    caller = str(body.get("caller") or "").strip()
                    if caller:
                        out["caller"] = caller
                    return out
            continue
        stages, goal = workflow_stages_from_spec_text(text)
        if stages:
            out = {"workflow_stages": stages}
            if goal:
                out["goal"] = goal
            return out
    return {}


def collect_progress_files(ex: Any, root: str, rel_paths: tuple[str, ...]) -> dict[str, str]:
    """Read each named progress artifact in full."""
    files: dict[str, str] = {}
    base = root.rstrip("/")
    for rel in rel_paths:
        got = ex.read_file(f"{base}/{rel}", max_bytes=None)
        if got.ok and got.stdout.strip():
            files[rel] = got.stdout
    return files


def persist_job_scope(ex: Any, run_dir: str, record: dict[str, Any]) -> Any:
    path = f"{run_dir.rstrip('/')}/{JOB_SCOPE_FILENAME}"
    return ex.write_file(path, json.dumps(record, indent=2) + "\n")
