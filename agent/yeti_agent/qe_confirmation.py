"""Show the session Q table and the execution gates before a run.

The query table is this session's questions, starting with genome. Execution
rows use ``confirmation_policy.GATES``, then any session extras.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .clarification import remember_fact

EXECUTION_TOOLS = frozenset({"prepare_run", "submit_job"})

_FACT_KEYS = {
    "Q1": ("goal",),
    "Q2": ("assay",),
    "Q3": ("motif_mode", "motif_strategy"),
    "Q4": ("data_source",),
    "Q5": ("bam", "peaks", "fragments"),
    "Q6": ("depth",),
    "Q7": ("runtime", "scheduler"),
    "Q8": ("resources",),
    "Q9": ("priority", "priorities", "caller"),
    "Q10": ("evaluate_enabled",),
    "Q14": ("pre_shifted",),
    "Q15": ("tf_scope",),
    "Q16": ("peaks_source",),
    "Q19": ("method_config",),
    "Q20": ("runs_root",),
    "Q21": ("phenotype_table",),
}

_EDITABLE = ("genome", "data_source", "assay", "caller", "priority", "goal")


def _load_definitions() -> tuple[Any, Any, tuple[str, ...], Any]:
    try:
        from mcp_footprint.confirmation_policy import GATES, asks
        from mcp_footprint.question_ledger import TABLE_A_ROWS, build_table_a
    except ImportError:
        root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
        sys.path.insert(0, str(root))
        from mcp_footprint.confirmation_policy import GATES, asks
        from mcp_footprint.question_ledger import TABLE_A_ROWS, build_table_a
    return TABLE_A_ROWS, build_table_a, GATES, asks


def fingerprint(tool: str, arguments: dict[str, Any]) -> str:
    body = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    return f"{tool}:{body}"


def _q_table_draft_from_task(task: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    facts = task.get("facts") or {}
    paths = {
        key: facts[key]
        for key in ("bam", "peaks", "fragments")
        if facts.get(key)
    }
    for key in ("bam", "peaks", "fragments"):
        if key in arguments and key not in paths:
            paths[key] = arguments[key]
    draft: dict[str, Any] = {
        "goal": facts.get("goal") or arguments.get("goal"),
        "assay": facts.get("assay") or arguments.get("assay"),
        "data_source": facts.get("data_source"),
        "paths": paths,
        "caller": facts.get("caller") or arguments.get("caller"),
        "priority": facts.get("priority"),
        "priorities": facts.get("priorities"),
        "objectives": facts.get("objectives"),
        "genome": facts.get("genome") or arguments.get("genome"),
        "runtime": facts.get("runtime"),
        "input_mode": facts.get("input_mode"),
        "resources": facts.get("resources"),
        "depth": facts.get("depth"),
        "motif_mode": facts.get("motif_mode"),
        "evaluate_enabled": facts.get("evaluate_enabled"),
        "method_config": facts.get("method_config"),
        "runs_root": facts.get("runs_root") or arguments.get("run_dir"),
        "pre_shifted": facts.get("pre_shifted"),
        "phenotype_table": facts.get("phenotype_table"),
        "table_b": list(task.get("table_b") or []),
    }
    return {key: value for key, value in draft.items() if value not in (None, "", [], {})}


def _source_for(q: str, value: str, resolution: str, sources: dict[str, str]) -> str:
    if value in {"pending", "not asked", "n/a"}:
        return "unresolved"
    keys = _FACT_KEYS.get(q, ())
    found = [sources.get(key) for key in keys if sources.get(key)]
    if any(item in {"prompt", "answer"} for item in found):
        return "user-provided"
    if "default" in resolution.lower():
        return "defaulted"
    if found:
        return "inferred"
    if value:
        return "inferred"
    return "unresolved"


def _validation(value: str, source: str) -> str:
    if value == "pending" or source == "unresolved":
        return "unresolved"
    return "ok"


def build_confirmation(
    task: dict[str, Any],
    tool: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Build the session Q table and the execution gates.

    The Q table is the agent's own questions, including genome.
    """
    _table_rows, _build_table_a, gates, asks = _load_definitions()
    from .clarification import genome_q_row

    genome = genome_q_row(task, status="pending")
    stored = [row for row in (task.get("q_table") or []) if isinstance(row, dict) and row.get("id") != "genome"]
    query_rows = [{
        "id": "genome",
        "text": genome["question"],
        "answer": genome.get("user_choice") or genome.get("inferred") or genome.get("stated") or "pending",
        "source": genome.get("confidence") or "unresolved",
        "validation": "ok" if genome.get("status") == "confirmed" else "unresolved",
        "remarks": genome.get("evidence") or "",
    }]
    for row in stored:
        query_rows.append({
            "id": str(row.get("id") or ""),
            "text": str(row.get("question") or row.get("text") or ""),
            "answer": str(row.get("user_choice") or row.get("status") or "pending"),
            "source": str(row.get("confidence") or "unresolved"),
            "validation": "ok" if row.get("status") == "confirmed" else "unresolved",
            "remarks": str(row.get("evidence") or ""),
        })
    execution_rows = []
    for gate in gates:
        required = asks(gate)
        execution_rows.append({
            "id": gate,
            "text": gate,
            "answer": "required" if required else "waived",
            "source": "unresolved" if required else "user-provided",
            "validation": "unresolved" if required else "ok",
            "remarks": "original execution gate from confirmation_policy.GATES",
        })
    for extra in task.get("table_b") or []:
        if not isinstance(extra, dict):
            continue
        execution_rows.append({
            "id": str(extra.get("e") or ""),
            "text": str(extra.get("asks") or extra.get("topic") or ""),
            "answer": str(extra.get("value") or "pending"),
            "source": str(extra.get("source") or "unresolved"),
            "validation": "ok" if extra.get("value") not in (None, "", "pending") else "unresolved",
            "remarks": str(extra.get("topic") or "session extra"),
        })
    sent = dict(arguments)
    payload = {
        "query": query_rows,
        "execution": execution_rows,
        "execution_arguments": sent,
        "tool": tool,
        "fingerprint": fingerprint(tool, sent),
        "definition_ids": {
            "query": [row["id"] for row in query_rows],
            "execution": list(gates),
        },
    }
    payload["text"] = render_confirmation(payload)
    return payload


def render_confirmation(payload: dict[str, Any]) -> str:
    """Two separate tables. Pending cells stay pending."""
    parts = ["Query questions (Q)", _render_table(payload["query"])]
    parts.append("Execution questions (E)")
    parts.append(_render_table(payload["execution"]))
    parts.append(
        "I will continue after you confirm this configuration. To change it, write the parameter, for example data_source=user_paths."
    )
    return "\n".join(parts)


def _render_table(rows: list[dict[str, str]]) -> str:
    lines = ["id | text | answer | source | validation | remarks"]
    for row in rows:
        lines.append(" | ".join(str(row.get(key, "")) for key in (
            "id", "text", "answer", "source", "validation", "remarks",
        )))
    return "\n".join(lines)


def apply_confirmation_edit(
    task: dict[str, Any],
    text: str,
    arguments: dict[str, Any],
) -> bool:
    """Copy an explicit ``key=value`` edit into the task and matching call arguments."""
    changed = False
    for key in _EDITABLE:
        value = re_search(key, text)
        if value is None:
            continue
        remember_fact(task, key, value, "answer")
        if key in arguments or key in {"genome", "caller", "assay"}:
            arguments[key] = value
        changed = True
    return changed


def re_search(key: str, text: str) -> str | None:
    import re
    match = re.search(rf"(?:^|[\s,;]){key}\s*=\s*([^\s,;]+)", text or "")
    if match is None:
        return None
    return match.group(1).strip()


def confirms(text: str) -> bool:
    import re
    raw = (text or "").strip()
    if raw.lower() in {"yes", "confirm", "confirmed"}:
        return True
    return bool(re.search(r"\bconfirm\b", raw, flags=re.I))
