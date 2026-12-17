"""Plan and run bounded remediation after structured MCP tool failures.

Planning is pure and unit-testable. Execution only runs probe-class tools unless
the caller passes confirm flags that already satisfy the matching setup gates.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import DEFAULT_CONFIG
from .product_surface import AGENT_TOOL_ALIASES, PRODUCT_TOOLS, resolve_agent_tool_name

# Tools that may run inside run_remediation without new user confirms (probes only).
PROBE_TOOLS = frozenset({
    "check_run_readiness",
    "check_images",
    "plan_container_images",
    "server_config",
})

# Parsed from readiness next_steps; must match formal MCP tool names.
KNOWN_SETUP_TOOLS = frozenset({
    "plan_setup_environment",
    "install_remote_apptainer",
    "plan_workdir",
    "run_setup_environment",
    "fetch_benchmark_data",
    "search_then_download",
    "check_run_readiness",
    "ensure_references",
    "ensure_hint_rgtdata",
    "bootstrap_scprinter_offline_cache",
    "ensure_scprinter_cache",
    "build_peakseq_mapdir",
    "prepare_run",
    "ensure_fimo",
    "pull_container_images",
    "sync_drivers",
    "verify_benchmark_download",
    "check_images",
    "plan_container_images",
    "server_config",
    "check_reference_paths",
}) | frozenset(PROBE_TOOLS)

_MANUAL_MARKERS = (
    "plan_peaks_source",
    "prepare_run extra",
    "build_reference_spec",
    "site overlay",
)


def audit_log_path() -> Path:
    """Remediation audit. Default is the host cache, not the checkout."""
    from .config import outside_checkout, runtime_record_path

    raw = os.environ.get("FOOTPRINT_MCP_REMEDIATION_AUDIT", "").strip()
    if raw:
        dest = Path(raw)
        outside_checkout(dest.parent, what="the remediation audit")
        return dest
    return runtime_record_path("remediation_audit.jsonl")


def canonical_tool_name(raw: str) -> str | None:
    """First formal MCP tool name in a readiness hint string.

    Legacy aliases (for example ``pull_images_for_caller``) map onto the
    allowlisted product tool. Unknown or manual markers return None.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    for marker in _MANUAL_MARKERS:
        if marker in text:
            return None
    token = text.replace("|", " ").split()[0].split("/")[0].strip()
    mapped = resolve_agent_tool_name(token) or AGENT_TOOL_ALIASES.get(token)
    if mapped and (mapped in KNOWN_SETUP_TOOLS or mapped in PRODUCT_TOOLS):
        return mapped
    if token in KNOWN_SETUP_TOOLS:
        return token
    return None


@dataclass(frozen=True)
class RemediationContext:
    caller: str | None = None
    bam: str | None = None
    peaks: str | None = None
    assay: str | None = None
    genome: str | None = None
    run_dir: str | None = None


def classify_failure(result: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Return (category, blocked_reason). category is remediable when repair may be planned."""
    if not isinstance(result, dict):
        return "blocked_policy", "tool result is not a dict"
    if result.get("runtime_consistent") is False:
        return "blocked_policy", "runtime_identity_drift"
    err = str(result.get("error") or "")
    if "runtime identity drift" in err:
        return "blocked_policy", "runtime_identity_drift"
    if result.get("needs_input"):
        return "blocked_user", "needs_input"
    if result.get("needs_confirmation"):
        return "blocked_user", "needs_confirmation"
    for row in result.get("issues") or []:
        if "checksum_mismatch" in str(row):
            return "blocked_policy", "checksum_mismatch"
    for row in result.get("files") or []:
        if str((row or {}).get("status") or "") == "checksum_mismatch":
            return "blocked_policy", "checksum_mismatch"
    if "is not on the confirmed plan path" in err or "off_path" in err.lower():
        return "blocked_policy", "off_path"
    missing = [str(m) for m in (result.get("missing") or [])]
    if any("genome confirmation" in m for m in missing):
        return "blocked_science", "genome_confirmation"
    if result.get("ok") is not False and not missing and not result.get("blockers"):
        return "none", None
    return "remediable", None


def _has_stale_probe(result: Mapping[str, Any]) -> bool:
    for item in result.get("missing") or []:
        if "execution_probe is stale" in str(item):
            return True
    err = str(result.get("error") or "")
    return "execution_probe is stale" in err


def _step(
    tool: str,
    *,
    reason: str,
    arguments: dict[str, Any] | None = None,
    auto_executable: bool | None = None,
    source: str = "",
) -> dict[str, Any]:
    if auto_executable is None:
        auto_executable = tool in PROBE_TOOLS
    return {
        "tool": tool,
        "reason": reason,
        "arguments": dict(arguments or {}),
        "auto_executable": auto_executable,
        "source": source,
    }


def _readiness_context_args(ctx: RemediationContext) -> dict[str, Any]:
    args: dict[str, Any] = {"probe": True}
    if ctx.caller:
        args["caller"] = ctx.caller
    if ctx.bam:
        args["bam"] = ctx.bam
    if ctx.peaks:
        args["peaks"] = ctx.peaks
    if ctx.assay:
        args["assay"] = ctx.assay
    if ctx.genome:
        args["genome"] = ctx.genome
    return args


def steps_from_result(
    last_tool: str,
    result: Mapping[str, Any],
    ctx: RemediationContext,
) -> list[dict[str, Any]]:
    """Derive remediation steps from a failed tool payload."""
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(raw_tool: str, reason: str, *, arguments: dict[str, Any] | None = None, source: str) -> None:
        name = canonical_tool_name(raw_tool)
        if not name or name in seen:
            return
        seen.add(name)
        steps.append(_step(name, reason=reason, arguments=arguments, source=source))

    for row in result.get("next_steps") or []:
        if isinstance(row, dict):
            add(str(row.get("tool") or ""), str(row.get("reason") or ""), source="next_steps")

    for row in result.get("hint_rgtdata", {}).get("next_steps") or []:
        if isinstance(row, dict):
            add(str(row.get("tool") or ""), str(row.get("reason") or ""), source="hint_rgtdata")

    for row in result.get("scprinter_cache", {}).get("next_steps") or []:
        if isinstance(row, dict):
            add(str(row.get("tool") or ""), str(row.get("reason") or ""), source="scprinter_cache")

    n_missing = int(result.get("n_images_missing") or 0)
    if n_missing > 0 and ctx.caller:
        add(
            "pull_container_images",
            f"{n_missing} container image(s) missing for caller",
            arguments={"caller": ctx.caller},
            source="readiness_images",
        )
    elif n_missing > 0:
        add("pull_container_images", f"{n_missing} container image(s) missing", source="readiness_images")

    if _has_stale_probe(result):
        steps.insert(
            0,
            _step(
                "check_run_readiness",
                reason="execution_probe fingerprint is stale — refresh host facts",
                arguments=_readiness_context_args(ctx),
                source="stale_probe",
            ),
        )
        steps.append(_step(
            "prepare_run",
            reason="re-render spec.json after readiness is green",
            auto_executable=False,
            source="stale_probe",
        ))

    if last_tool == "check_images" and result.get("n_missing"):
        add(
            "pull_container_images",
            "check_images reported missing images",
            source="check_images",
        )

    resume = str(result.get("resume_hint") or "")
    if resume and "check_run_readiness" in resume:
        steps.insert(
            0,
            _step(
                "check_run_readiness",
                reason=resume,
                arguments=_readiness_context_args(ctx),
                source="resume_hint",
            ),
        )

    return steps


def filter_steps_by_plan(
    steps: list[dict[str, Any]],
    setup_tools: list[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split steps into allowed (on plan) and rejected (off plan)."""
    allowed_set = set(setup_tools or [])
    on_plan: list[dict[str, Any]] = []
    off_plan: list[dict[str, Any]] = []
    for row in steps:
        tool = str(row.get("tool") or "")
        probe_ok = tool in PROBE_TOOLS and not allowed_set
        if tool in allowed_set or probe_ok:
            on_plan.append(row)
        else:
            off_plan.append({**row, "reject_reason": "not in setup_tools"})
    return on_plan, off_plan


def plan_fingerprint(steps: list[dict[str, Any]]) -> str:
    body = json.dumps(
        [{"tool": s.get("tool"), "arguments": s.get("arguments"), "auto_executable": s.get("auto_executable")}
         for s in steps],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def build_remediation_plan(
    last_tool: str,
    last_result: Mapping[str, Any] | None,
    *,
    setup_tools: list[str] | None,
    context: RemediationContext | None = None,
    plan_confirmed: bool = True,
) -> dict[str, Any]:
    """Pure planner used by MCP plan_remediation and tests."""
    ctx = context or RemediationContext()
    audit_id = str(uuid.uuid4())
    if not plan_confirmed:
        return {
            "ok": False,
            "eligible": False,
            "category": "blocked_policy",
            "blocked_reason": "request_plan_not_confirmed",
            "steps": [],
            "manual_steps": [],
            "rejected_steps": [],
            "audit_id": audit_id,
            "plan_fingerprint": plan_fingerprint([]),
            "next": "plan_request(..., confirm=True) before auto remediation.",
        }

    category, blocked = classify_failure(last_result)
    if category in {"blocked_user", "blocked_policy", "blocked_science"}:
        return {
            "ok": False,
            "eligible": False,
            "category": category,
            "blocked_reason": blocked,
            "steps": [],
            "manual_steps": [],
            "rejected_steps": [],
            "audit_id": audit_id,
            "plan_fingerprint": plan_fingerprint([]),
            "next": _blocked_next(category, blocked),
        }
    if category == "none":
        return {
            "ok": True,
            "eligible": False,
            "category": "none",
            "blocked_reason": None,
            "steps": [],
            "manual_steps": [],
            "rejected_steps": [],
            "audit_id": audit_id,
            "plan_fingerprint": plan_fingerprint([]),
            "note": "last result does not look like a failure",
        }

    assert isinstance(last_result, dict)
    raw_steps = steps_from_result(last_tool, last_result, ctx)
    on_plan, off_plan = filter_steps_by_plan(raw_steps, setup_tools)
    auto_steps = [s for s in on_plan if s.get("auto_executable")]
    manual_steps = [s for s in on_plan if not s.get("auto_executable")]

    return {
        "ok": bool(on_plan),
        "eligible": bool(auto_steps),
        "category": "remediable",
        "blocked_reason": None,
        "steps": on_plan,
        "auto_steps": auto_steps,
        "manual_steps": manual_steps,
        "rejected_steps": off_plan,
        "audit_id": audit_id,
        "plan_fingerprint": plan_fingerprint(on_plan),
        "last_tool": last_tool,
        "setup_tools": list(setup_tools or []),
        "next": (
            "run_remediation(steps=plan.steps, plan_fingerprint=..., confirm_auto_remediate=True) "
            "runs auto_steps only; manual_steps still need normal confirm_* gates."
            if auto_steps
            else "No probe steps; execute manual_steps with the usual MCP confirms."
        ),
    }


def _blocked_next(category: str, reason: str | None) -> str:
    if reason == "runtime_identity_drift":
        return "Restart the MCP server; remediation cannot reload code in-process."
    if category == "blocked_user":
        return "Resolve needs_confirmation / needs_input with the user; do not auto-waive."
    if reason == "checksum_mismatch":
        return "Fix or re-download data, then verify_benchmark_download."
    if reason == "genome_confirmation":
        return "Confirm genome in the Q table before prepare_run."
    return "Fix the blocking condition, then call plan_remediation again."


def append_audit(record: dict[str, Any], path: Path | None = None) -> Path:
    from .config import outside_checkout

    dest = path or audit_log_path()
    outside_checkout(dest.parent, what="the remediation audit")
    dest.parent.mkdir(parents=True, exist_ok=True)
    row = {**record, "ts": time.time()}
    if "audit_id" not in row:
        row["audit_id"] = str(uuid.uuid4())
    with dest.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return dest


@dataclass
class RemediationRunResult:
    ok: bool
    executed: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def run_remediation_steps(
    steps: list[dict[str, Any]],
    *,
    setup_tools: list[str] | None,
    plan_fingerprint_expected: str,
    max_steps: int,
    dry_run: bool,
    execute: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Execute or simulate auto_executable probe steps. Pure aside from execute callback."""
    fp = plan_fingerprint(steps)
    if plan_fingerprint_expected and fp != plan_fingerprint_expected:
        return {
            "ok": False,
            "error": "plan_fingerprint mismatch — re-run plan_remediation",
            "expected": plan_fingerprint_expected,
            "actual": fp,
        }

    on_plan, off_plan = filter_steps_by_plan(steps, setup_tools)
    if off_plan:
        return {
            "ok": False,
            "error": "steps include tools not allowed on the confirmed plan",
            "rejected_steps": off_plan,
        }

    auto = [s for s in on_plan if s.get("auto_executable")]
    if not auto:
        return {
            "ok": False,
            "error": "no auto_executable steps in plan",
            "manual_steps": [s for s in on_plan if not s.get("auto_executable")],
        }

    if len(auto) > max_steps:
        return {
            "ok": False,
            "error": f"too many auto steps ({len(auto)} > {max_steps})",
        }

    executed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[str] = []

    for step in auto:
        tool = str(step.get("tool") or "")
        if tool not in PROBE_TOOLS:
            skipped.append({**step, "reason": "not a probe tool"})
            continue
        if dry_run:
            executed.append({**step, "dry_run": True, "result": None})
            continue
        try:
            outcome = execute(step)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{tool}: {exc}")
            executed.append({**step, "ok": False, "error": str(exc)})
            break
        ok = not (isinstance(outcome, dict) and outcome.get("ok") is False)
        executed.append({**step, "ok": ok, "result_summary": _summarize(outcome)})
        if not ok:
            errors.append(f"{tool}: {outcome.get('error') if isinstance(outcome, dict) else outcome}")
            break

    return {
        "ok": not errors,
        "dry_run": dry_run,
        "executed": executed,
        "skipped": skipped,
        "errors": errors,
        "plan_fingerprint": fp,
    }


def _summarize(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    keys = ("ok", "error", "caller", "n_missing", "n_images_missing", "blockers", "missing")
    return {k: result[k] for k in keys if k in result}


def execute_probe_step(step: dict[str, Any]) -> dict[str, Any]:
    """Run one probe-class MCP tool (shared by run_remediation and autopilot)."""
    tool = str(step.get("tool") or "")
    args = dict(step.get("arguments") or {})
    from . import server as srv

    if tool == "check_run_readiness":
        return srv.check_run_readiness(
            caller=str(args.get("caller") or ""),
            bam=args.get("bam"),
            peaks=args.get("peaks"),
            assay=args.get("assay"),
            genome=args.get("genome"),
            motif_db=args.get("motif_db"),
            chip_bed=args.get("chip_bed"),
            tf=args.get("tf"),
            extra=args.get("extra"),
            probe=bool(args.get("probe", True)),
        )
    if tool == "check_images":
        return srv.check_images(
            probe=bool(args.get("probe", False)),
            confirm_workdir=bool(args.get("confirm_workdir", False)),
            skip_workdir_check=bool(args.get("skip_workdir_check", False)),
        )
    if tool == "plan_container_images":
        return srv.plan_container_images(
            caller=args.get("caller"),
            downstream=args.get("downstream"),
            prep=args.get("prep"),
            reference=args.get("reference"),
            include_all_callers=bool(args.get("include_all_callers", False)),
        )
    if tool == "server_config":
        return srv.server_config()
    return {"ok": False, "error": f"unsupported remediation probe: {tool}"}


def autopilot_remediate_enabled(user_inputs: Mapping[str, Any] | None) -> bool:
    """Supervisor probe remediation: explicit flag or waived auto_remediate gate."""
    from .confirmation_policy import asks

    snap = user_inputs if isinstance(user_inputs, dict) else {}
    if snap.get("auto_remediate_probe"):
        return True
    return not asks("auto_remediate")


def infer_autopilot_last_tool(phase: str, failure: Mapping[str, Any]) -> str:
    if failure.get("run_dir") and failure.get("submitted") is False:
        return "submit_job"
    mapping = {
        "setup": "run_setup_environment",
        "caller": "prepare_run",
        "preprocess": "run_benchmark_preprocess",
        "benchmark": "benchmark_caller",
    }
    return mapping.get(phase, phase)


def autopilot_context_from_manifest(manifest: Mapping[str, Any]) -> RemediationContext:
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    frozen = manifest.get("frozen_config") if isinstance(manifest.get("frozen_config"), dict) else {}
    paths = frozen.get("paths") if isinstance(frozen.get("paths"), dict) else {}
    return RemediationContext(
        caller=str(manifest.get("caller") or plan.get("caller") or ""),
        bam=paths.get("bam"),
        peaks=paths.get("peaks"),
        assay=str(frozen.get("assay") or plan.get("assay") or ""),
        genome=str(frozen.get("genome") or plan.get("genome") or ""),
        run_dir=paths.get("run_dir"),
    )