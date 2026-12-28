"""Clarify which wall-time number is authoritative (table for user + agent)."""

from __future__ import annotations

from typing import Any

from .job_resources import format_duration


def _hours_label(value: float | None) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return ""
    return format_duration(float(value))


def _mem_label(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        return ""
    return f"{float(value):.4f}".rstrip("0").rstrip(".") + " GiB"


def _workflow_eta_text(est: dict[str, Any]) -> str:
    """Say whether the stored numbers are a full wall clock, a partial one, or a step sum."""
    wall = est.get("workflow_walltime_estimate")
    step_sum = est.get("sum_of_step_walltimes")
    if step_sum is None and isinstance(est.get("grand_total_hours"), (int, float)):
        step_sum = est.get("grand_total_hours")
    complete = est.get("estimate_complete")
    missing = [str(name) for name in (est.get("unestimated_steps") or []) if str(name)]
    lines = ["Queue time is excluded."]
    if isinstance(wall, (int, float)) and not isinstance(wall, bool):
        if complete is True and not missing:
            lines.append(f"Complete workflow ETA: wall-clock {_hours_label(float(wall))}.")
        else:
            lines.append(
                f"Partial workflow wall-clock estimate: {_hours_label(float(wall))}. "
                "This is not the full workflow ETA."
            )
    elif complete is False:
        lines.append("Workflow wall-clock estimate is incomplete. This is not the full workflow ETA.")
    else:
        lines.append("The total below is the sum of step walltimes.")
    if isinstance(step_sum, (int, float)) and not isinstance(step_sum, bool):
        lines.append(f"Sum of step walltimes: {_hours_label(float(step_sum))}.")
    if missing:
        lines.append("Unestimated: " + ", ".join(missing))
    return " ".join(lines)


def _locked_table(est: dict[str, Any], locked: list[Any]) -> dict[str, Any]:
    """One total: the sum of the locked steps that count."""
    grand = est.get("grand_total_hours")
    header = (
        "| Step | Estimated time | Actual time | Estimated peak memory | Actual peak memory | Counted | Size / URL | Note |"
    )
    sep = "| --- | --- | --- | --- | --- | --- | --- | --- |"
    body = []
    for row in locked:
        if not isinstance(row, dict):
            continue
        size = ""
        if isinstance(row.get("bytes"), int) and row["bytes"] > 0:
            nbytes = int(row["bytes"])
            size = f"{nbytes / 1024 ** 2:.1f} MiB" if nbytes < 1024 ** 3 else f"{nbytes / 1024 ** 3:.1f} GiB"
        url = str(row.get("url") or "")
        where = "; ".join(bit for bit in (size, url) if bit)
        estimated = row.get("estimated_hours", row.get("hours"))
        body.append(
            "| {name} | {est} | {actual} | {est_mem} | {act_mem} | {counted} | {where} | {note} |".format(
                name=row.get("name"),
                est=_hours_label(estimated if isinstance(estimated, (int, float)) else None),
                actual=_hours_label(row.get("actual_hours") if isinstance(row.get("actual_hours"), (int, float)) else None),
                est_mem=_mem_label(row.get("estimated_peak_mem_gb")),
                act_mem=_mem_label(row.get("actual_peak_mem_gb")),
                counted="yes" if row.get("counted") else "no",
                where=where,
                note=row.get("note") or "",
            )
        )
    body.append(
        f"| Total | {_hours_label(grand if isinstance(grand, (int, float)) else None)} |  |  |  | yes |  | sum of step walltimes, queue time excluded |"
    )
    markdown = "\n".join([header, sep, *body])
    return {
        "authoritative_id": "locked",
        "grand_total_hours": grand,
        "setup_hours_planned": est.get("setup_hours"),
        "setup_hours_probed": None,
        "compute_hours_planned": est.get("total_hours"),
        "rows": locked,
        "markdown_table": markdown,
        "step_schedule": build_step_schedule(est),
        "text": _workflow_eta_text(est) + "\n\n" + markdown,
    }


def build_step_schedule(step_estimates: dict[str, Any] | None) -> dict[str, Any]:
    """Major steps that will run, and the steps under each.

    Environment setup and preprocessing are two different major steps.
    A step that is already finished or will be skipped is omitted.
    ``rows`` stays one entry per step that will run. The Overall progress
    bar uses those hours as its weights. ``markdown_table`` is the major-step
    table. A major-step time is the sum of the steps under it that have an
    estimate. When some of those steps have no estimate, the row still shows
    that sum and names the unestimated steps. ``detail_markdown_table`` is
    the steps under those majors.
    """
    from .plan_majors import MAJOR_ORDER, major_id, major_label, omit_from_plan

    est = step_estimates or {}
    source = est.get("locked_steps")
    if not isinstance(source, list) or not source:
        source = est.get("steps") if isinstance(est.get("steps"), list) else []
    rows: list[dict[str, Any]] = []
    for row in source:
        if not isinstance(row, dict) or omit_from_plan(row, drop_finished=False):
            continue
        name = str(row.get("name") or row.get("id") or row.get("tool") or "").strip()
        if not name or name.isdigit():
            continue
        hours = row.get("estimated_hours", row.get("hours"))
        hours_value = hours if isinstance(hours, (int, float)) and not isinstance(hours, bool) else None
        mid = str(row.get("major") or major_id(row))
        rows.append({
            "id": row.get("id") or row.get("tool") or name,
            "name": name,
            "kind": row.get("kind"),
            "major": mid,
            "hours": hours_value,
            "counted": bool(row.get("counted")),
        })
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen: list[str] = []
    for row in rows:
        mid = str(row["major"])
        if mid not in grouped:
            grouped[mid] = []
            seen.append(mid)
        grouped[mid].append(row)
    order = [mid for mid in MAJOR_ORDER if mid in grouped]
    order.extend(mid for mid in seen if mid not in order)
    major_rows: list[dict[str, Any]] = []
    major_lines = ["| Major step | Estimated time |", "| --- | --- |"]
    detail_lines = ["| Major step | Step | Estimated time |", "| --- | --- | --- |"]
    for mid in order:
        members = grouped[mid]
        label = major_label(mid, str(members[0]["name"]) if len(members) == 1 else mid)
        known = [member for member in members if member["hours"] is not None]
        missing_names = [str(member["name"]) for member in members if member["hours"] is None]
        if known:
            hours_value = round(sum(float(member["hours"]) for member in known), 4)
            time_label = _hours_label(hours_value) or "no estimate"
            if missing_names:
                time_label = f"{time_label}; unestimated: {', '.join(missing_names)}"
        else:
            hours_value = None
            time_label = "no estimate"
        major_rows.append({
            "id": mid,
            "name": label,
            "hours": hours_value,
            "steps": [str(member["name"]) for member in members],
            "unestimated_steps": missing_names,
            "estimate_complete": not missing_names,
        })
        major_lines.append(f"| {label} | {time_label} |")
        for member in members:
            step_label = _hours_label(member["hours"]) if member["hours"] is not None else "no estimate"
            detail_lines.append(f"| {label} | {member['name']} | {step_label} |")
    return {
        "rows": rows,
        "major_rows": major_rows,
        "markdown_table": "\n".join(major_lines) if major_rows else "",
        "detail_markdown_table": "\n".join(detail_lines) if rows else "",
    }


def build_estimate_table(
    step_estimates: dict[str, Any] | None,
    *,
    setup_probed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build rows + markdown table comparing planning vs probed vs runtime ETAs."""
    est = step_estimates or {}
    locked = est.get("locked_steps")
    if isinstance(locked, list) and locked:
        return _locked_table(est, locked)
    setup_h = est.get("setup_hours")
    compute_h = est.get("total_hours")
    if setup_h is None and isinstance(est.get("setup_steps"), dict):
        setup_h = est["setup_steps"].get("total_hours")
    grand = est.get("grand_total_hours")
    if grand is None:
        parts = [h for h in (compute_h, setup_h) if isinstance(h, (int, float))]
        if parts:
            grand = round(sum(float(h) for h in parts), 4)

    rows: list[dict[str, Any]] = [
        {
            "id": "sign_off",
            "authoritative": True,
            "role": "user sign-off",
            "value": _hours_label(grand if isinstance(grand, (int, float)) else None),
            "source": "plan_request → step_estimates.grand_total_hours",
            "note": "stored sum of compute and setup hours; not a parallel wall clock; excludes Slurm queue time",
        },
        {
            "id": "setup_plan",
            "authoritative": False,
            "role": "of which: setup",
            "value": _hours_label(setup_h if isinstance(setup_h, (int, float)) else None),
            "source": "step_estimates.setup_hours",
            "note": "sum of setup steps; downloads usually use archive size plus a default rate, not a probe of every URL",
        },
        {
            "id": "compute_plan",
            "authoritative": False,
            "role": "of which: calling and downstream",
            "value": _hours_label(compute_h if isinstance(compute_h, (int, float)) else None),
            "source": "step_estimates.total_hours (forecast_steps)",
            "note": "scaled from historical runs; without a measured library, uses the depth assumed in the table",
        },
    ]

    probed_total = None
    if isinstance(setup_probed, dict):
        probed_total = setup_probed.get("total_hours")
        if probed_total is None:
            probed_total = setup_probed.get("remaining_hours")
        note = "short probe from the login node; if it cannot connect, switch the mirror or transfer locally; if both fail, do not price it as a successful download"
        rows.append({
            "id": "setup_probed",
            "authoritative": False,
            "role": "setup (probed, reference)",
            "value": _hours_label(probed_total if isinstance(probed_total, (int, float)) else None),
            "source": "plan_setup / setup_health → setup_eta",
            "note": note,
        })
        if isinstance(setup_h, (int, float)) and isinstance(probed_total, (int, float)):
            delta = round(float(probed_total) - float(setup_h), 2)
            if abs(delta) >= 0.05:
                rows[-1]["note"] += f"; about {_hours_label(delta)} above the planned setup"

    rows.append({
        "id": "runtime",
        "authoritative": False,
        "role": "time left while running",
        "value": "live",
        "source": "workflow_health / job_health",
        "note": "adjusted from checkpoints; for the progress display, not a replacement for the signed total",
    })

    header = "| Role | Value | Source | Note |"
    sep = "| --- | --- | --- | --- |"
    body = [
        f"| {r['role']} | {r['value']} | {r['source']} | {r['note']} |"
        for r in rows
    ]
    markdown_table = "\n".join([header, sep, *body])
    lead = (
        "The sign-off total is the first row. "
        "A longer setup bar is the probed upper reference and does not replace a confirmed grand_total. "
        "Before execution, tell the user when the probe is more pessimistic."
    )

    return {
        "authoritative_id": "sign_off",
        "grand_total_hours": grand,
        "setup_hours_planned": setup_h,
        "setup_hours_probed": probed_total,
        "compute_hours_planned": compute_h,
        "rows": rows,
        "markdown_table": markdown_table,
        "step_schedule": build_step_schedule(est),
        "text": lead + "\n\n" + markdown_table,
    }


def attach_estimate_table(payload: dict[str, Any], *, setup_probed: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add ``estimate_table`` to a tool response dict."""
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    if plan:
        from .request_plan import reconcile_step_estimates

        plan = reconcile_step_estimates(plan)
    est = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else payload.get("step_estimates")
    if not isinstance(est, dict):
        est = {}
    table = build_estimate_table(est, setup_probed=setup_probed)
    out = dict(payload)
    out["estimate_table"] = table
    schedule = table.get("step_schedule") if isinstance(table.get("step_schedule"), dict) else {}
    out["step_schedule"] = schedule
    parts: list[str] = []
    schedule_text = str(schedule.get("markdown_table") or "").strip()
    if str(plan.get("caller") or "").strip() and schedule_text:
        parts.append(
            "Major steps. Environment setup and preprocessing are separate. "
            "These hours are the weights of the Overall progress bar. "
            "A major step with nothing left to run is omitted.\n"
            + schedule_text
        )
    detail_text = str(schedule.get("detail_markdown_table") or "").strip()
    if str(plan.get("caller") or "").strip() and detail_text:
        parts.append(
            "Steps that will run. A finished or skipped step is not listed.\n"
            + detail_text
        )
    if table.get("text"):
        parts.append(str(table["text"]))
    if parts:
        base = str(out.get("summary") or out.get("next") or "").strip()
        block = "\n\n".join(parts)
        out["summary"] = (base + "\n\n" + block).strip() if base else block
    return out