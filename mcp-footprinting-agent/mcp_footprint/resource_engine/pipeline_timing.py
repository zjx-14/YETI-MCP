"""Critical-path remaining time for pipeline ETA (serial plan + parallel GWAS)."""

from __future__ import annotations

from typing import Any

_GWAS = frozenset({"ldsc", "gchromvar"})


def _f(row: dict[str, Any], key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, (int, float)):
        return float(value)
    return None


def critical_path_remaining(
    rows: list[dict[str, Any]],
    *,
    plan_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Critical path over remaining work; LDSC and g-chromVAR run in parallel."""
    if not rows:
        return {
            "remaining_hours_naive_sum": None,
            "remaining_hours_critical_path": None,
            "elapsed_hours_measured": None,
            "predicted_total_hours": None,
            "parallel_gwas_slots": [],
        }
    order = plan_ids or [str(r.get("id") or "") for r in rows]
    by_id = {str(r.get("id")): r for r in rows if r.get("id")}

    elapsed = 0.0
    seen_elapsed = False
    naive = 0.0
    seen_naive = False
    gwas_remaining: list[float] = []
    serial_remaining = 0.0
    seen_path = False

    for sid in order:
        row = by_id.get(sid)
        if not row:
            continue
        state = row.get("state")
        rem = _f(row, "remaining_hours")
        if rem is not None and state != "done":
            seen_naive = True
            naive += rem
        obs = _f(row, "observed_hours")
        if state == "done" and obs is not None:
            seen_elapsed = True
            elapsed += obs
        elif state == "running" and obs is not None:
            seen_elapsed = True
            elapsed += obs
        if state == "done":
            continue
        if sid in _GWAS:
            if rem is not None and rem > 0:
                gwas_remaining.append(rem)
            continue
        if rem is not None:
            serial_remaining += rem
            seen_path = True

    if gwas_remaining:
        serial_remaining += max(gwas_remaining)
        seen_path = True

    predicted_total = None
    if seen_elapsed or seen_path:
        predicted_total = round(elapsed + serial_remaining, 4)

    return {
        "remaining_hours_naive_sum": round(naive, 4) if seen_naive else None,
        "remaining_hours_critical_path": round(serial_remaining, 4) if seen_path else None,
        "elapsed_hours_measured": round(elapsed, 4) if seen_elapsed else None,
        "predicted_total_hours": predicted_total,
        "parallel_gwas_slots": [sid for sid in order if sid in _GWAS],
        "timing_basis": "serial_plan_with_parallel_ldsc_gchromvar",
    }