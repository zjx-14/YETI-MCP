"""Run the same fixtures against one or more LLM backends and write a diffable report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .resource_decision import (
    ResourceWorkflowLLM,
    check_resource_fixture_expect,
    enrich_inspect_response,
)
from .llm import LLM, MockLLM, make_llm
from .loop import check_trace, run_agent

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cases.json"


def load_fixtures(path: str | Path | None = None) -> list[dict[str, Any]]:
    raw = json.loads(Path(path or FIXTURES).read_text(encoding="utf-8"))
    return list(raw["fixtures"])


def _fixture_tools(allowed: list[str] | None) -> list[dict[str, Any]]:
    base = {
        "plan_request": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "input_mode": {"type": "string"},
                "data_source": {"type": "string"},
                "assay": {"type": "string"},
                "genome": {"type": "string"},
                "confirm": {"type": "boolean"},
                "cell_line": {"type": "string"},
                "metrics_axis": {"type": "string"},
                "chip_bed": {"type": "string"},
                "footprint_bed": {"type": "string"},
            },
        },
        "plan_evaluate_ground_truth": {
            "type": "object",
            "properties": {
                "cell_line": {"type": "string"},
                "chip_bed": {"type": "string"},
                "fimo_root": {"type": "string"},
                "tf_list": {"type": "string"},
                "cache_root": {"type": "string"},
                "chip_bed_user": {"type": "boolean"},
                "fimo_root_user": {"type": "boolean"},
                "tf_list_user": {"type": "boolean"},
                "cache_root_user": {"type": "boolean"},
            },
        },
    }
    names = allowed or []
    out = []
    for name in names:
        out.append({
            "name": name,
            "description": "",
            "input_schema": base.get(name, {"type": "object", "properties": {}}),
            "server": "yeti-footprint",
        })
    return out


class RecordingClient:
    """Stand-in for McpClient. Records calls and does not start servers."""

    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._tools = tools or [
            {"name": "recommend_caller", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "inspect_inputs", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "describe_caller", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "list_callers", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "prepare_run", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "submit_job", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "job_health", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-footprint"},
            {"name": "monitor_remote_slurm_job", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-hpc-slurm"},
            {"name": "submit_code", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-hpc-slurm"},
            {"name": "connect_hpc", "description": "", "input_schema": {"type": "object", "properties": {}}, "server": "yeti-hpc-slurm"},
        ]

    async def list_tools(self) -> list[dict[str, Any]]:
        return self._tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((name, args))
        return {"ok": True, "tool": name, "echo": args}


class FixtureClient(RecordingClient):
    """RecordingClient with per-fixture canned MCP responses."""

    def __init__(
        self,
        *,
        allowed_tools: list[str] | None = None,
        tool_responses: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(_fixture_tools(allowed_tools))
        self._responses = dict(tool_responses or {})

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((name, args))
        if name in self._responses:
            body = self._responses[name]
            payload = dict(body) if isinstance(body, dict) else {"ok": True, "value": body}
        else:
            payload = {"ok": True, "tool": name, "echo": args}
        return enrich_inspect_response(name, payload)


async def eval_models(
    model_specs: list[str],
    *,
    fixtures: list[dict[str, Any]] | None = None,
    live_client: Any | None = None,
) -> dict[str, Any]:
    """Offline unless `live_client` is passed. Mock scripts are per fixture."""
    cases = fixtures if fixtures is not None else load_fixtures()
    rows = []
    for spec in model_specs:
        for case in cases:
            policy_fixture = (
                case.get("decision_model") in ("evaluate_workflow", "resource_workflow")
                and spec == "mock"
                and not (case.get("scripts") or {}).get(spec)
            )
            if case.get("decision_model") in ("evaluate_workflow", "resource_workflow"):
                client = FixtureClient(
                    allowed_tools=list(case.get("allowed_tools") or []),
                    tool_responses=case.get("tool_responses"),
                )
            elif live_client is not None and not spec.startswith("mock"):
                client = live_client
            else:
                client = RecordingClient()
            llm: LLM
            if policy_fixture and case.get("decision_model") == "evaluate_workflow":
                from .evaluate_workflow import EvaluateWorkflowLLM

                llm = EvaluateWorkflowLLM(case, name=f"evaluate_workflow:{case.get('id', '')}")
            elif policy_fixture and case.get("decision_model") == "resource_workflow":
                llm = ResourceWorkflowLLM(case, name=f"resource_workflow:{case.get('id', '')}")
            elif spec.startswith("mock"):
                script = (case.get("scripts") or {}).get(spec) or case.get("mock_script") or []
                llm = MockLLM(script, name=spec)
            else:
                llm = make_llm(spec)
            trace = await run_agent(
                llm,
                client,
                case["prompt"],
                allow_submit=bool(case.get("allow_submit", False)),
                allowed_tools=set(case["allowed_tools"]) if case.get("allowed_tools") else None,
                session_state=case.get("session_state"),
            )
            errors = check_trace(case.get("expect") or {}, trace)
            if case.get("decision_model") == "evaluate_workflow":
                from .evaluate_workflow import check_evaluate_expect

                errors.extend(check_evaluate_expect(case.get("expect") or {}, trace))
            if case.get("decision_model") == "resource_workflow":
                errors.extend(check_resource_fixture_expect(case.get("expect") or {}, trace))
            rows.append(
                {
                    "fixture": case["id"],
                    "model": trace["model"],
                    "passed": not errors,
                    "errors": errors,
                    "tools": [c["name"] for c in trace["calls"]],
                    "blocked": [c["name"] for c in trace["calls"] if c.get("blocked")],
                    "final_text": trace["final_text"],
                    "trace": trace,
                }
            )
    passed = sum(1 for row in rows if row["passed"])
    return {"ok": passed == len(rows), "passed": passed, "total": len(rows), "rows": rows}


def render_report(report: dict[str, Any]) -> str:
    lines = [
        f"# Agent eval",
        "",
        f"Passed {report['passed']} / {report['total']}.",
        "",
        "| fixture | model | passed | tools | errors |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in report["rows"]:
        tools = ", ".join(row["tools"]) or "-"
        errors = "; ".join(row["errors"]) or "-"
        lines.append(
            f"| {row['fixture']} | {row['model']} | {row['passed']} | {tools} | {errors} |"
        )
    lines.append("")
    return "\n".join(lines)
