"""Which confirmation questions this tool call still asks.

A waiver lives only on the call that passes ``waived_gates``. The server does
not write ``confirmation_policy.json`` and does not reuse a waiver from an
earlier call. A ``skip_*`` argument does not turn a question off.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

GATES: tuple[str, ...] = (
    "request_plan",
    "workdir",
    "workspace_create",
    "shift",
    "peaks",
    "tf_scope",
    "trait_scope",
    "phenotype_table",
    "annotation_group",
    "genome_scope",
    "method_config",
    "hint_env",
    "scprinter_env",
    "download",
    "download_complete",
    "pull",
    "setup",
    "import",
    "bam_layout",
    "merge_all",
    "cell_types",
    "external_evaluate",
    "metrics_axis",
    "record",
    "heartbeat",
    "autopilot",
    "autonomous_config",
    "auto_remediate",
)


_CALL_WAIVED: ContextVar[frozenset[str]] = ContextVar(
    "yeti_call_waived",
    default=frozenset(),
)

_NOT_STORED = (
    "Waivers are not stored. Pass waived_gates on the tool call that should "
    "skip those questions. The next call asks again unless it passes the same list."
)

_DOWNLOAD_GATES: tuple[str, ...] = ("download", "download_complete")
_DOWNLOAD_SOURCES = frozenset({"benchmark_template", "encode_search", "sra_search"})
_INPUT_PATH_KEYS = ("bam", "cram", "sam", "fragments", "fastq_r1")

_USER_RULE = (
    "Before the complete plan is shown, do not ask the user to confirm any "
    "workflow run. The only earlier confirmation is permission to download "
    "missing demo inputs. That download does not confirm the plan. Named "
    "inputs that are not the demo wait for the plan. One agreement on that "
    "plan covers creating directories, pulling images, installing the "
    "environment, downloading reference data and any other download, and "
    "submitting the job. Do not ask those as separate questions."
)


def asks(gate: str) -> bool:
    """True when this call still requires the question."""
    return gate not in _CALL_WAIVED.get()


def bind_call_waivers(gates: Any) -> Token[frozenset[str]]:
    """Apply waivers for this call only."""
    raw = gates if isinstance(gates, (list, tuple, set, frozenset)) else []
    valid = frozenset(str(item) for item in raw if str(item) in GATES)
    return _CALL_WAIVED.set(valid)


def reset_call_waivers(token: Token[frozenset[str]]) -> None:
    _CALL_WAIVED.reset(token)


def confirmation_satisfied(gate: str, confirmed: bool = False) -> bool:
    """True when the user just confirmed, or this call waived the question."""
    return bool(confirmed) or not asks(gate)


def input_download_pending(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Inputs not on disk yet. Only kind ``demo`` may be confirmed before the plan."""
    if not isinstance(plan, dict):
        return []
    pending: list[dict[str, Any]] = []
    demo = plan.get("demo") if isinstance(plan.get("demo"), dict) else {}
    packages = demo.get("packages") if isinstance(demo.get("packages"), list) else []
    missing = [
        str(row.get("package"))
        for row in packages
        if isinstance(row, dict) and row.get("ready") is False and row.get("package")
    ]
    scale = plan.get("library_scale") if isinstance(plan.get("library_scale"), dict) else {}
    if scale.get("status") == "missing" and "bulk" not in missing:
        missing.append("bulk")
    if missing:
        pending.append({
            "kind": "demo",
            "scenario": demo.get("scenario") or plan.get("demo_scenario"),
            "packages": missing,
        })
    user_inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    raw_paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
    has_input = any(str(raw_paths.get(key) or "").strip() for key in _INPUT_PATH_KEYS)
    source = str(plan.get("data_source") or "")
    if source in _DOWNLOAD_SOURCES and not has_input:
        pending.append({"kind": source})
    return pending


def user_confirmation_steps(
    *,
    download_pending: bool = False,
    confirmed: bool = False,
) -> dict[str, Any]:
    """User-facing confirmations: one plan, plus a download only when inputs are absent."""
    if confirmed:
        return {
            "max_steps": 2,
            "count": 0,
            "steps": [],
            "rule": "The plan is already confirmed. Do not ask these items again.",
        }
    waived = _CALL_WAIVED.get()
    steps: list[dict[str, Any]] = []
    download_gates = [gate for gate in _DOWNLOAD_GATES if gate not in waived]
    if download_pending and download_gates:
        steps.append({
            "id": "download_inputs",
            "order": 1,
            "gates": download_gates,
            "purpose": (
                "Demo packages are not on disk. Confirm this download before "
                "caller judgment and time estimates. It does not confirm any "
                "other workflow run."
            ),
        })
    covers = [
        gate for gate in GATES
        if gate not in waived and gate not in _DOWNLOAD_GATES
    ]
    steps.append({
        "id": "plan_signoff",
        "order": len(steps) + 1,
        "gates": covers,
        "purpose": (
            "List these items in one plan, including the step schedule. "
            "The user agrees once. That agreement covers creating directories, "
            "pulling images, installing the environment, downloading reference "
            "data and any other download, and submitting the job. Pass the "
            "matching confirm flags from that agreement. Do not ask those as "
            "separate questions, and do not ask again."
        ),
    })
    return {
        "max_steps": 2,
        "count": len(steps),
        "steps": steps,
        "rule": _USER_RULE,
    }


def view_policy() -> dict[str, Any]:
    waived = _CALL_WAIVED.get()
    presented = user_confirmation_steps(download_pending=False)
    return {
        "ok": True,
        "stored": False,
        "ask": [gate for gate in GATES if gate not in waived],
        "waived": sorted(waived),
        "user_confirmations": presented,
        "note": _NOT_STORED,
    }


def waive(gates: list[str]) -> dict[str, Any]:
    unknown = [gate for gate in gates if gate not in GATES]
    if unknown:
        return {"ok": False, "error": f"unknown gates: {unknown}", "gates": list(GATES)}
    accepted = [gate for gate in gates if gate in GATES]
    view = view_policy()
    view["accepted"] = accepted
    view["note"] = _NOT_STORED
    return view


def restore(gates: list[str] | None = None) -> dict[str, Any]:
    if gates is not None:
        unknown = [gate for gate in gates if gate not in GATES]
        if unknown:
            return {"ok": False, "error": f"unknown gates: {unknown}", "gates": list(GATES)}
    view = view_policy()
    view["note"] = _NOT_STORED
    return view
