"""Running ledger of estimated and measured time and memory for each plan step."""

from __future__ import annotations

import json
from contextvars import ContextVar, Token
from typing import Any

_LEDGER: dict[str, Any] | None = None
_UNBOUND: Any = object()
_CALL_LEDGER: ContextVar[Any] = ContextVar("yeti_call_ledger", default=_UNBOUND)


def bind_call_ledger() -> Token[Any] | None:
    """Start a private step ledger for this call. Nested calls keep it."""
    if _CALL_LEDGER.get() is not _UNBOUND:
        return None
    return _CALL_LEDGER.set(None)


def reset_call_ledger(token: Token[Any] | None) -> None:
    if token is not None:
        _CALL_LEDGER.reset(token)


def reset_step_resource_record() -> None:
    global _LEDGER
    _LEDGER = None
    if _CALL_LEDGER.get() is not _UNBOUND:
        _CALL_LEDGER.set(None)


def current_ledger() -> dict[str, Any] | None:
    bound = _CALL_LEDGER.get()
    if bound is not _UNBOUND:
        return None if bound is None else dict(bound)
    return None if _LEDGER is None else dict(_LEDGER)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) < 0:
        return None
    return float(value)


def _signature(steps: list[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(str(row.get("id") or row.get("name") or "") for row in steps)


def _blank_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["estimated_hours"] = _number(row.get("estimated_hours", row.get("hours")))
    out["actual_hours"] = _number(row.get("actual_hours"))
    out["estimated_peak_mem_gb"] = _number(row.get("estimated_peak_mem_gb"))
    out["actual_peak_mem_gb"] = _number(row.get("actual_peak_mem_gb"))
    return out


def _new_ledger(steps: list[dict[str, Any]], signature: tuple[str, ...]) -> dict[str, Any]:
    return {
        "signature": signature,
        "steps": steps,
        "job_actual_hours": None,
        "job_actual_peak_mem_gb": None,
    }


def ensure_ledger(locked_steps: list[Any], *, peak_mem_gb: Any = None) -> dict[str, Any]:
    """Start from the signed-off steps. A new step list replaces the estimates."""
    global _LEDGER
    steps = [_blank_row(row) for row in locked_steps if isinstance(row, dict)]
    signature = _signature(steps)
    peak = _number(peak_mem_gb)
    if peak is not None:
        for row in steps:
            if row.get("kind") == "compute" and row.get("estimated_peak_mem_gb") is None:
                row["estimated_peak_mem_gb"] = round(peak, 4)
                row["memory_scope"] = "job"
    bound = _CALL_LEDGER.get()
    if bound is not _UNBOUND:
        if bound is None or bound.get("signature") != signature:
            bound = _new_ledger(steps, signature)
            _CALL_LEDGER.set(bound)
        return bound
    if _LEDGER is None or _LEDGER.get("signature") != signature:
        _LEDGER = _new_ledger(steps, signature)
    return _LEDGER


def _measured(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    block = result.get("measured_resources")
    if isinstance(block, dict):
        return block
    return {}


def _run_dir(arguments: dict[str, Any], result: Any) -> str:
    for source in (arguments, result if isinstance(result, dict) else {}):
        raw = source.get("run_dir") if isinstance(source, dict) else None
        if isinstance(raw, str) and raw.strip():
            return raw.strip().rstrip("/")
    return ""


def record_tool_step(
    tool: str,
    arguments: dict[str, Any] | None,
    result: Any,
    elapsed_s: float,
) -> dict[str, Any] | None:
    """Fill the matching step's actual time, and the job's measured memory."""
    from .request_plan import current_request_plan

    plan = current_request_plan() or {}
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    locked = estimates.get("locked_steps")
    if not isinstance(locked, list) or not locked:
        return current_ledger()
    ledger = ensure_ledger(locked, peak_mem_gb=estimates.get("peak_mem_gb"))
    run_dir = _run_dir(arguments or {}, result)
    if _CALL_LEDGER.get() is not _UNBOUND and not _has_actual(ledger):
        _adopt_saved(ledger, run_dir)
    hours = round(float(elapsed_s) / 3600.0, 4) if elapsed_s >= 0 else None
    name = str(tool or "")
    for row in ledger["steps"]:
        if row.get("actual_hours") is not None:
            continue
        if name and name in {str(row.get("tool") or ""), str(row.get("id") or ""), str(row.get("name") or "")}:
            row["actual_hours"] = hours
            break
    measured = _measured(result)
    wall = _number(measured.get("wall_hours"))
    mem = _number(measured.get("peak_mem_gb"))
    if wall is not None:
        ledger["job_actual_hours"] = round(wall, 4)
    if mem is not None:
        ledger["job_actual_peak_mem_gb"] = round(mem, 4)
        for row in ledger["steps"]:
            if row.get("kind") == "compute":
                row["actual_peak_mem_gb"] = round(mem, 4)
                row["memory_scope"] = "job"
    _write(ledger, run_dir)
    return ledger


def _has_actual(ledger: dict[str, Any]) -> bool:
    if ledger.get("job_actual_hours") is not None or ledger.get("job_actual_peak_mem_gb") is not None:
        return True
    return any(
        row.get("actual_hours") is not None or row.get("actual_peak_mem_gb") is not None
        for row in ledger.get("steps") or []
        if isinstance(row, dict)
    )


def _adopt_saved(ledger: dict[str, Any], run_dir: str) -> None:
    """Fill this call from the run directory file. The process ledger is not used."""
    if not run_dir:
        return
    try:
        from .config import load_config
        from .executor import Executor, is_safe_path

        if not is_safe_path(run_dir):
            return
        loaded = Executor(load_config().execution).read_file(
            f"{run_dir}/step_resources.json",
            max_bytes=None,
        )
        if not loaded.ok or not loaded.stdout.strip():
            return
        saved = json.loads(loaded.stdout)
    except Exception:
        return
    if not isinstance(saved, dict):
        return
    previous = {
        str(row.get("id") or row.get("name") or ""): row
        for row in saved.get("steps") or []
        if isinstance(row, dict)
    }
    for row in ledger.get("steps") or []:
        if not isinstance(row, dict):
            continue
        old = previous.get(str(row.get("id") or row.get("name") or ""))
        if not isinstance(old, dict):
            continue
        if row.get("actual_hours") is None and old.get("actual_hours") is not None:
            row["actual_hours"] = old["actual_hours"]
        if row.get("actual_peak_mem_gb") is None and old.get("actual_peak_mem_gb") is not None:
            row["actual_peak_mem_gb"] = old["actual_peak_mem_gb"]
            if old.get("memory_scope"):
                row["memory_scope"] = old["memory_scope"]
    if ledger.get("job_actual_hours") is None and saved.get("job_actual_hours") is not None:
        ledger["job_actual_hours"] = saved["job_actual_hours"]
    if ledger.get("job_actual_peak_mem_gb") is None and saved.get("job_actual_peak_mem_gb") is not None:
        ledger["job_actual_peak_mem_gb"] = saved["job_actual_peak_mem_gb"]


def _write(ledger: dict[str, Any], run_dir: str) -> None:
    if not run_dir:
        return
    body = {
        "steps": ledger.get("steps") or [],
        "job_actual_hours": ledger.get("job_actual_hours"),
        "job_actual_peak_mem_gb": ledger.get("job_actual_peak_mem_gb"),
        "note": (
            "Each row keeps the signed-off estimate. actual_hours is that tool call. "
            "actual_peak_mem_gb on a caller step is the whole job peak, not a separate sample of that sub-step. "
            "job_actual_hours is that same job."
        ),
    }
    from .estimate_table import build_estimate_table
    from .job_resources import format_duration

    table = build_estimate_table({
        "locked_steps": body["steps"],
        "grand_total_hours": None,
    })
    lines = [table.get("markdown_table") or ""]
    wall = ledger.get("job_actual_hours")
    mem = ledger.get("job_actual_peak_mem_gb")
    if wall is not None or mem is not None:
        wall_text = format_duration(float(wall)) if isinstance(wall, (int, float)) else ""
        mem_text = "" if mem is None else f"{float(mem):.4f}".rstrip("0").rstrip(".") + " GiB"
        lines.append(
            "Caller job measured"
            + (f" wall {wall_text}" if wall_text else "")
            + (f", peak memory {mem_text}" if mem_text else "")
            + ". Caller sub-steps share that peak; their own actual time stays empty until that sub-step is timed."
        )
    body["markdown"] = "\n\n".join(line for line in lines if line)
    text = json.dumps(body, indent=2, default=str) + "\n"
    try:
        from .config import load_config
        from .executor import Executor, is_safe_path

        if not is_safe_path(run_dir):
            return
        Executor(load_config().execution).write_file(f"{run_dir}/step_resources.json", text)
    except Exception:
        return
