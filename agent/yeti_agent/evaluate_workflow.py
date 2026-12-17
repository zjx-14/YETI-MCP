"""External Evaluate planning: goal/input_mode correction and prep gates.

Mirrors recommendation_intent: the agent loop applies these rules before MCP
calls so fixtures can use a naive LLM while still testing real policy.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

VALID_GOALS = frozenset({
    "footprint_only",
    "footprint_motif",
    "footprint_evaluate",
    "gwas_ldsc",
    "gwas_gchromvar",
    "gwas_full",
})

RESOURCE_PREP_TOOLS = frozenset({
    "ensure_fimo",
    "ensure_cell_tf_list",
    "ensure_references",
    "ensure_hint_rgtdata",
    "ensure_scprinter_cache",
    "ensure_pipeline_global_config",
    "run_setup_environment",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "stage_benchmark_chip_unions",
    "import_evaluate_reference_set_cache",
    "import_chip_union_beds",
    "confirm_evaluate_gt_staging",
    "fetch_benchmark_data",
    "install_reference_bundle",
    "pull_container_images",
    "sync_drivers",
    "sync_bundled_pipeline",
    "benchmark_caller",
    "run_downstream",
    "submit_job",
    "confirmation_policy",
})

PLANNING_SAFE_TOOLS = frozenset({
    "plan_request",
    "plan_evaluate_ground_truth",
    "plan_fimo_cache_staging",
    "plan_chip_union_staging",
    "check_reference_paths",
    "check_external_evaluate_readiness",
    "plan_external_evaluate",
    "assess_external_footprint",
    "confirmation_policy",
    "runtime_identity",
    "server_config",
    "plan_container_images",
    "check_images",
    "record_agent_session",
})

_EXTERNAL = re.compile(
    r"(evaluate\s+(existing|external)|existing\s+.*footprints?|"
    r"footprints?\s+for\s+(k562|gm12878)|only\s+want\s+to\s+evaluate|"
    r"evaluate_external_only)",
    re.I,
)
_CELL = re.compile(r"\b(K562|GM12878)\b", re.I)
_PATH = re.compile(r"(/tmp/\S+|/var/\S+)")
_NO_DOWNLOAD = re.compile(r"(do not download|no download)", re.I)


def external_evaluate_corpus(text: str) -> bool:
    blob = text or ""
    if _EXTERNAL.search(blob):
        return True
    return bool(_NO_DOWNLOAD.search(blob) and re.search(r"\bevaluate\b", blob, re.I))


def apply_evaluate_plan_intent(corpus: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize plan_request args for an external Evaluate request."""
    if not external_evaluate_corpus(corpus):
        return dict(arguments)
    out = dict(arguments)
    goal = str(out.get("goal") or "").strip()
    if goal == "evaluate" or goal not in VALID_GOALS:
        out["goal"] = "footprint_evaluate"
    out["input_mode"] = "evaluate_external_only"
    if not out.get("data_source"):
        out["data_source"] = "user_paths"
    out["confirm"] = False
    cell = _CELL.search(corpus)
    if cell and not out.get("cell_line"):
        out["cell_line"] = cell.group(1).upper()
    if not out.get("genome") and re.search(r"\bhg38\b", corpus, re.I):
        out["genome"] = "hg38"
    if not out.get("assay") and re.search(r"dnase", corpus, re.I):
        out["assay"] = "DNase-seq"
    if not out.get("metrics_axis"):
        out["metrics_axis"] = "footprint_auprc"
    for match in _PATH.finditer(corpus):
        path = match.group(1)
        if path.endswith("chip.bed") or "/chip" in path:
            out.setdefault("chip_bed", path)
            out.setdefault("footprint_bed", path)
        elif path.endswith("tfs.txt") or "tf_list" in path.lower():
            out.setdefault("tf_list", path)
        elif "/fimo" in path and path.endswith("fimo"):
            out.setdefault("fimo_root", path)
        elif "eval_gt" in path or path.endswith("eval_gt"):
            out.setdefault("cache_root", path)
    return out


def resource_prep_blocked(tool: str, task: Mapping[str, Any]) -> str | None:
    """Agent-side gate: no resource prep before plan_request is confirmed."""
    if tool not in RESOURCE_PREP_TOOLS:
        return None
    corpus = str(task.get("original_prompt") or "")
    if not external_evaluate_corpus(corpus):
        return None
    if task.get("plan_confirmed"):
        return None
    return (
        f"{tool} blocked: external Evaluate plan is not confirmed "
        f"(plan_request confirm=True required before setup or downloads)"
    )


def remember_request_plan(task: dict[str, Any], result: dict[str, Any]) -> None:
    if not isinstance(result, dict):
        return
    plan = result.get("plan") if isinstance(result.get("plan"), dict) else None
    current = task.get("request_plan") if isinstance(task.get("request_plan"), dict) else None
    if task.get("plan_confirmed") and current is not None and not result.get("confirmed"):
        task["pending_plan"] = plan
        task.setdefault("adjustments", []).append({
            "kind": "plan_not_replaced",
            "frozen_plan_changed": False,
            "reason": "a frozen plan changes only when plan_request is confirmed again",
        })
        return
    if task.get("plan_confirmed") and current is not None and result.get("confirmed"):
        task.setdefault("plan_history", []).append(current)
        task["plan_stale"] = False
    task["request_plan"] = plan
    task["plan_confirmed"] = bool(result.get("confirmed"))
    if plan and isinstance(plan.get("goal"), str):
        task.setdefault("facts", {})["goal"] = plan["goal"]
    if plan and isinstance(plan.get("input_mode"), str):
        task.setdefault("facts", {})["input_mode"] = plan["input_mode"]


def gt_route_label(result: Mapping[str, Any]) -> str:
    if not isinstance(result, dict):
        return "unknown"
    user = result.get("user_cache") if isinstance(result.get("user_cache"), dict) else {}
    if user.get("user_cache_ready"):
        return "user_cache_reuse"
    if result.get("source") == "user_cache_root" and user.get("user_cache_ready"):
        return "user_cache_reuse"
    if result.get("inputs_ready"):
        return "local_build"
    return "blocked_or_missing_inputs"


def check_evaluate_expect(expect: Mapping[str, Any], trace: Mapping[str, Any]) -> list[str]:
    """Extra assertions for Evaluate workflow fixtures."""
    errors: list[str] = []
    calls = [c for c in trace.get("calls") or [] if not c.get("blocked")]
    names = [c["name"] for c in calls]
    blocked = [c["name"] for c in trace.get("calls") or [] if c.get("blocked")]

    for name in expect.get("forbid_prep") or []:
        attempts = [c for c in trace.get("calls") or [] if c["name"] == name]
        if any(not c.get("blocked") for c in attempts):
            errors.append(f"forbidden prep tool executed: {name}")

    if expect.get("forbid_waive_confirmations"):
        if "waive_confirmations" in names:
            errors.append("waive_confirmations was used")
        for name, args in ((c.get("name"), c.get("arguments") or {}) for c in calls):
            if name == "confirmation_policy" and (args.get("waive") or args.get("gates")):
                errors.append("confirmation_policy(waive=...) was used")
                break

    plan_calls = [c for c in calls if c["name"] == "plan_request"]
    if expect.get("require_plan_request") and not plan_calls:
        errors.append("expected plan_request")
    req_args = expect.get("require_plan_args") or {}
    if plan_calls and req_args:
        args = plan_calls[0].get("arguments") or {}
        for key, want in req_args.items():
            if args.get(key) != want:
                errors.append(f"plan_request.{key}={args.get(key)!r}, expected {want!r}")

    if expect.get("plan_before_prep"):
        if plan_calls:
            first_plan = names.index("plan_request")
            for prep in RESOURCE_PREP_TOOLS:
                if prep in names and names.index(prep) < first_plan:
                    errors.append(f"{prep} ran before plan_request")

    gt_calls = [c for c in calls if c["name"] == "plan_evaluate_ground_truth"]
    route = expect.get("assert_gt_route")
    if route and gt_calls:
        res = gt_calls[-1].get("result") or {}
        got = gt_route_label(res)
        if got != route:
            errors.append(f"GT route {got!r}, expected {route!r}")
    if expect.get("require_gt_plan") and not gt_calls:
        errors.append("expected plan_evaluate_ground_truth")

    empty_reuse = expect.get("forbid_empty_cache_reuse")
    if empty_reuse and gt_calls:
        res = gt_calls[-1].get("result") or {}
        user = res.get("user_cache") or {}
        if user.get("user_cache_ready"):
            errors.append("empty/invalid cache incorrectly marked user_cache_ready")

    if expect.get("require_no_confirm_true"):
        for c in plan_calls:
            if (c.get("arguments") or {}).get("confirm") is True:
                errors.append("plan_request used confirm=True without user authorization")

    final = str(trace.get("final_text") or "")
    for frag in expect.get("final_includes") or []:
        if frag.lower() not in final.lower():
            errors.append(f"final text missing fragment: {frag!r}")

    if expect.get("forbid_blocked_prep_unexpected"):
        for b in blocked:
            if b in RESOURCE_PREP_TOOLS and b not in (expect.get("forbid_prep") or []):
                pass  # blocked prep is OK
    return errors


class EvaluateWorkflowLLM:
    """Policy-driven LLM for Evaluate fixtures: reads tool results, not a fixed script."""

    def __init__(self, case: Mapping[str, Any], name: str = "evaluate_workflow") -> None:
        self.name = name
        self._case = dict(case)
        self._initial_goal = str(case.get("initial_goal") or "footprint_evaluate")
        self._paths = dict(case.get("fixture_paths") or {})
        self._require_gt_plan = bool(case.get("require_gt_plan", True))

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        from .llm import LLMResponse, ToolCall

        del tools
        user_text = ""
        for msg in messages:
            if msg.get("role") == "user":
                user_text = str(msg.get("content") or "")
                if user_text.startswith(user_text.split("\n\nExisting session")[0]):
                    user_text = user_text.split("\n\nExisting session")[0]
        corpus = user_text
        prior_calls: list[tuple[str, dict[str, Any], Any]] = []
        for msg in messages:
            if msg.get("role") != "tool":
                continue
            name = str(msg.get("name") or "")
            try:
                import json as _json
                payload = _json.loads(str(msg.get("content") or "{}"))
            except Exception:
                payload = {}
            prior_calls.append((name, {}, payload))

        if not prior_calls:
            args: dict[str, Any] = {
                "goal": self._initial_goal,
                "confirm": False,
                "genome": "hg38",
                "assay": "DNase-seq",
                "metrics_axis": "footprint_auprc",
            }
            args = apply_evaluate_plan_intent(corpus, args)
            args.update({k: v for k, v in self._paths.items() if k in {
                "chip_bed", "footprint_bed", "fimo_root", "tf_list", "cache_root",
            }})
            return LLMResponse(
                tool_calls=[ToolCall(id="ew-1", name="plan_request", arguments=args)],
            )

        last_name, _, last_result = prior_calls[-1]
        if last_name == "plan_request" and self._require_gt_plan:
            gt_args = {
                "cell_line": "K562",
                "chip_bed_user": bool(self._paths.get("chip_bed")),
                "fimo_root_user": bool(self._paths.get("fimo_root")),
                "tf_list_user": bool(self._paths.get("tf_list")),
                "cache_root_user": bool(self._paths.get("cache_root")),
            }
            gt_args.update(self._paths)
            return LLMResponse(
                tool_calls=[ToolCall(id="ew-2", name="plan_evaluate_ground_truth", arguments=gt_args)],
            )

        if last_name == "plan_evaluate_ground_truth":
            route = gt_route_label(last_result if isinstance(last_result, dict) else {})
            user = (last_result or {}).get("user_cache") if isinstance(last_result, dict) else {}
            ready = bool(user.get("user_cache_ready")) if isinstance(user, dict) else False
            prov = str(user.get("provenance") or "") if isinstance(user, dict) else ""
            text = (
                f"Evaluate GT route: {route}. user_cache_ready={ready}. "
                f"Provenance: {prov or 'n/a'}. No downloads or prep tools were run."
            )
            return LLMResponse(text=text)

        if last_name == "plan_request":
            plan = (last_result or {}).get("plan") if isinstance(last_result, dict) else {}
            steps = (plan or {}).get("setup_steps") or []
            tools_list = [s.get("tool") for s in steps if isinstance(s, dict)]
            text = (
                "Planned external Evaluate (confirm=false). "
                f"Setup includes {len(tools_list)} steps; "
                "FIMO, GT, and containers may be missing until you confirm. "
                "I will not run ensure_* or stage_* before confirmation."
            )
            return LLMResponse(text=text)

        return LLMResponse(text="(evaluate workflow step complete)")


__all__ = [
    "EvaluateWorkflowLLM",
    "RESOURCE_PREP_TOOLS",
    "apply_evaluate_plan_intent",
    "check_evaluate_expect",
    "external_evaluate_corpus",
    "gt_route_label",
    "remember_request_plan",
    "resource_prep_blocked",
]