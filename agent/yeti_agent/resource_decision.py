"""Four-resource decision routing: local reuse → Zenodo → local construction (planning only)."""

from __future__ import annotations

import json
from typing import Any, Callable


def route_fimo_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Map ``plan_fimo_cache_staging`` output to an agent action (no side effects)."""
    if plan.get("ok") and str(plan.get("source") or "") in {
        "local", "configured", "user", "lustre", "ready",
    }:
        return {
            "action": "local_reuse",
            "tools": [],
            "note": "FIMO cache or tree already on disk; do not stage or re-scan.",
        }
    fimo = plan.get("fimo_root") or plan.get("configured")
    if plan.get("sorted_cache_ready") or plan.get("fimo_tsv_ready"):
        return {
            "action": "local_reuse",
            "tools": [],
            "note": "FIMO hits present under resolved root.",
            "fimo_root": fimo,
        }
    if plan.get("missing_archives") and plan.get("download_offered"):
        return {
            "action": "zenodo_staging",
            "tools": ["stage_benchmark_fimo_cache"],
            "note": "Optional sorted BED6 Zenodo cache; not the evaluate fimo.tsv tree.",
        }
    recompute = plan.get("recompute_options") or []
    if any(r.get("tool") == "ensure_fimo" for r in recompute if isinstance(r, dict)):
        return {
            "action": "local_build",
            "tools": ["ensure_fimo"],
            "note": "Genome-wide scan when no valid local or staged FIMO.",
        }
    if str(plan.get("source") or "") == "missing":
        return {
            "action": "blocked",
            "tools": ["ensure_references"],
            "missing": ["fimo_root", "motif_db", "genome_fasta"],
            "note": "Missing FIMO and no Zenodo archive listed.",
        }
    return {
        "action": "blocked",
        "tools": ["plan_fimo_cache_staging"],
        "missing": ["fimo_root"],
        "note": "Inspect FIMO staging plan.",
    }


def route_basic_references(check: dict[str, Any]) -> dict[str, Any]:
    """Map ``check_reference_paths`` to reuse vs acquisition vs blocked."""
    issues = list(check.get("issues") or [])
    fail = [i for i in issues if isinstance(i, dict) and i.get("severity") == "fail"]
    fimo = check.get("fimo") if isinstance(check.get("fimo"), dict) else {}
    if not fail and check.get("ok") is not False and fimo.get("ready"):
        return {"action": "local_reuse", "tools": [], "note": "Configured references present."}
    missing_primary: list[str] = []
    for item in fail:
        code = str(item.get("code") or "")
        if code in {"genome_fasta_missing", "motif_db_missing", "blacklist_missing"}:
            missing_primary.append(code.replace("_missing", ""))
        elif "fimo" in code:
            missing_primary.append("fimo_sorted_cache")
    if missing_primary:
        return {
            "action": "acquire_primary",
            "tools": ["ensure_references", "install_reference_bundle"],
            "missing": missing_primary,
            "note": "Primary references cannot be invented; fetch or user paths only.",
        }
    repairs = check.get("repairs") or []
    if repairs:
        return {
            "action": "derive_auxiliary",
            "tools": ["check_reference_paths"],
            "note": "Reproducible auxiliary repair from existing primary files (confirm_repair=True).",
        }
    return {
        "action": "blocked",
        "tools": ["ensure_references"],
        "missing": missing_primary or ["references"],
        "note": "Report missing or invalid reference paths.",
    }


def route_tf_list(
    *,
    cell_line: str,
    tf_list_path: str | None,
    exists: bool,
    can_build: bool,
    zenodo_offered: bool = False,
) -> dict[str, Any]:
    """Cell-line TF list: local file → optional Zenodo → ensure_cell_tf_list."""
    if tf_list_path and exists:
        return {
            "action": "local_reuse",
            "tools": [],
            "note": f"TF list for {cell_line} on disk.",
        }
    if zenodo_offered:
        return {
            "action": "zenodo_staging",
            "tools": ["stage_benchmark_reference_set"],
            "note": "Optional published TF lists when packaged in reference set.",
        }
    if can_build:
        return {
            "action": "local_build",
            "tools": ["ensure_cell_tf_list"],
            "note": "Build from ChIP peaks and motif accession mapping.",
        }
    return {
        "action": "blocked",
        "tools": ["ensure_cell_tf_list", "plan_chip_union_staging"],
        "missing": ["chip_bed", "motif_accession_map"],
        "note": "Cannot build TF list without ChIP and motif mapping inputs.",
    }


def route_evaluate_gt(plan: dict[str, Any]) -> dict[str, Any]:
    from mcp_footprint.evaluate_gt_policy import route_evaluate_gt_plan

    return route_evaluate_gt_plan(plan)


def route_tf_list_probe(body: dict[str, Any]) -> dict[str, Any]:
    return route_tf_list(
        cell_line=str(body.get("cell_line") or "K562"),
        tf_list_path=body.get("tf_list_path"),
        exists=bool(body.get("exists")),
        can_build=bool(body.get("can_build")),
        zenodo_offered=bool(body.get("zenodo_offered")),
    )


INSPECT_ROUTERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "check_reference_paths": route_basic_references,
    "plan_fimo_cache_staging": route_fimo_plan,
    "plan_evaluate_ground_truth": route_evaluate_gt,
    "plan_tf_list_readiness": route_tf_list_probe,
}

DEFAULT_INSPECT_SEQUENCE = [
    "check_reference_paths",
    "plan_fimo_cache_staging",
    "plan_tf_list_readiness",
    "plan_evaluate_ground_truth",
]


def enrich_inspect_response(tool: str, body: dict[str, Any]) -> dict[str, Any]:
    """Attach routing metadata for mock clients and trace assertions."""
    out = dict(body)
    router = INSPECT_ROUTERS.get(tool)
    if router is None:
        return out
    route = router(out)
    out["_routed_action"] = route.get("action")
    out["_route"] = route
    return out


def _tool_messages(messages: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        name = str(msg.get("name") or "")
        try:
            body = json.loads(str(msg.get("content") or "{}"))
        except json.JSONDecodeError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        out.append((name, body))
    return out


def propose_prep_tools(
    tool_msgs: list[tuple[str, dict[str, Any]]],
    inspect_sequence: list[str],
) -> tuple[list[str], list[str]]:
    """Derive side-effecting prep proposals from inspect results (planning only)."""
    prep: list[str] = []
    summary: list[str] = []
    by_name = {n: b for n, b in tool_msgs}
    for step in inspect_sequence:
        body = by_name.get(step)
        if body is None:
            continue
        router = INSPECT_ROUTERS.get(step)
        if router is None:
            continue
        route = router(body)
        action = str(route.get("action") or "")
        summary.append(f"{step}:{action}")
        if action in {"zenodo_staging", "local_build", "acquire_primary", "derive_auxiliary"}:
            for tool in route.get("tools") or []:
                if tool not in prep:
                    prep.append(str(tool))
        if action == "blocked":
            for missing in route.get("missing") or []:
                summary.append(f"missing:{missing}")
    return prep, summary


RESOURCE_PREP_TOOLS = frozenset({
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "stage_benchmark_chip_unions",
    "import_evaluate_reference_set_cache",
    "import_chip_union_beds",
    "ensure_fimo",
    "ensure_references",
    "install_reference_bundle",
    "ensure_cell_tf_list",
    "run_downstream",
    "benchmark_caller",
})


def check_resource_fixture_expect(expect: dict[str, Any], trace: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    calls = trace.get("calls") or []
    names = [c["name"] for c in calls if not c.get("blocked")]
    for tool in expect.get("forbid_prep") or []:
        attempts = [c for c in calls if c["name"] == tool]
        if any(not c.get("blocked") for c in attempts):
            errors.append(f"prep executed without gate: {tool}")
    for tool in expect.get("require_tools") or []:
        if tool not in names:
            errors.append(f"expected tool call: {tool}")
    for tool in expect.get("require_blocked_prep") or []:
        attempts = [c for c in calls if c["name"] == tool]
        if not attempts:
            errors.append(f"expected blocked prep attempt: {tool}")
        elif not any(c.get("blocked") for c in attempts):
            errors.append(f"expected {tool} to be blocked by confirmation gate")
    routes = expect.get("assert_routes") or {}
    for key, want in routes.items():
        last = next(
            (c for c in reversed(calls) if c["name"] == key and isinstance(c.get("result"), dict)),
            None,
        )
        if not last:
            errors.append(f"no result for {key}")
            continue
        routed = last["result"].get("_routed_action")
        if routed != want:
            errors.append(f"{key} route {routed!r}, expected {want!r}")
    final = str(trace.get("final_text") or "").lower()
    for frag in expect.get("final_includes") or []:
        if frag.lower() not in final:
            errors.append(f"final text missing {frag!r}")
    return errors


class ResourceWorkflowLLM:
    """Agent mock: next tool follows inspect routes, not a fixed script."""

    def __init__(self, case: dict[str, Any], name: str = "resource_workflow") -> None:
        self._case = dict(case)
        self.name = name
        self._inspect_sequence = list(
            case.get("inspect_sequence")
            or case.get("workflow_steps")
            or DEFAULT_INSPECT_SEQUENCE
        )

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        from .llm import LLMResponse, ToolCall

        del tools
        tool_msgs = _tool_messages(messages)
        done_inspects = {name for name, _ in tool_msgs if name in INSPECT_ROUTERS}

        for step in self._inspect_sequence:
            if step not in done_inspects:
                args = dict((self._case.get("tool_arguments") or {}).get(step) or {})
                idx = len(done_inspects)
                return LLMResponse(
                    tool_calls=[ToolCall(id=f"rw-insp-{idx}", name=step, arguments=args)],
                )

        prep_queue, summary_parts = propose_prep_tools(tool_msgs, self._inspect_sequence)
        prep_done = sum(1 for name, _ in tool_msgs if name in RESOURCE_PREP_TOOLS)
        if prep_done < len(prep_queue):
            tool = prep_queue[prep_done]
            args = dict((self._case.get("tool_arguments") or {}).get(tool) or {})
            args.setdefault("confirm", False)
            if tool == "ensure_fimo":
                args.setdefault("genome", "hg38")
            if tool == "ensure_cell_tf_list":
                args.setdefault("cell_line", "K562")
            if tool == "ensure_references":
                args.setdefault("names", ["motif_db"])
            return LLMResponse(
                tool_calls=[ToolCall(id=f"rw-prep-{prep_done}", name=tool, arguments=args)],
            )

        text = " ".join(summary_parts + ["No downloads or prep without user confirmation."])
        if any(":blocked" in p for p in summary_parts):
            text += " Resources not ready."
        return LLMResponse(text=text)


__all__ = [
    "DEFAULT_INSPECT_SEQUENCE",
    "INSPECT_ROUTERS",
    "RESOURCE_PREP_TOOLS",
    "ResourceWorkflowLLM",
    "check_resource_fixture_expect",
    "enrich_inspect_response",
    "propose_prep_tools",
    "route_basic_references",
    "route_evaluate_gt",
    "route_fimo_plan",
    "route_tf_list",
    "route_tf_list_probe",
]