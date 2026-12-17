"""Persisted stage timings for a demo environment.

A report total without a run id is the sum of recorded image rows plus the
run. A report with a run id lists that run's setup steps and does not add
another run's image rows. Those setup seconds are already inside the run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def execution_run_id(dataset: str, strategy: str) -> str:
    """Identity of one strategy execution, not a multi-strategy session."""
    return f"{dataset}_{strategy.replace('-', '_')}"


SETUP_TRACE_TOOLS = {
    "pull_container_images",
    "pull_images_for_caller",
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "ensure_references",
    "check_run_readiness",
}


def record_run_setup(
    root: Path,
    run_id: str,
    trace: list[dict[str, Any]],
    *,
    caller: str = "",
) -> None:
    """Store this run's setup durations without changing another run's rows."""
    steps = []
    for row in trace:
        tool = str(row.get("tool") or "")
        if tool not in SETUP_TRACE_TOOLS or row.get("skipped"):
            continue
        steps.append({
            "tool": tool,
            "step": row.get("step"),
            "seconds": row.get("seconds"),
            "ok": row.get("ok"),
            "caller": caller,
        })
    ledger = load_ledger(root)
    runs = ledger.setdefault("runs", {})
    runs[run_id] = {"caller": caller, "steps": steps}
    save_ledger(root, ledger)


def ledger_path(root: Path) -> Path:
    return root / "logs" / "stage_timing.json"


def load_ledger(root: Path) -> dict[str, Any]:
    path = ledger_path(root)
    if not path.is_file():
        return {"images": {}}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return {"images": {}}
    images = loaded.get("images")
    if not isinstance(images, dict):
        loaded["images"] = {}
    return loaded


def save_ledger(root: Path, ledger: dict[str, Any]) -> None:
    path = ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def record_image(
    root: Path,
    image_id: str,
    *,
    seconds: float,
    status: str,
    digest: str = "",
    method: str = "",
) -> dict[str, Any]:
    """Keep a download duration. A later presence check does not replace it."""
    ledger = load_ledger(root)
    images = ledger.setdefault("images", {})
    current = images.get(image_id) if isinstance(images.get(image_id), dict) else {}
    elapsed = round(float(seconds), 3)
    same_digest = not digest or not current.get("digest") or current.get("digest") == digest
    if status == "present" and current.get("download_seconds") is not None and same_digest:
        current["check_seconds"] = elapsed
        current["status"] = "present"
    else:
        current["download_seconds"] = elapsed
        current["status"] = status or "ok"
        if digest:
            current["digest"] = digest
        if method:
            current["method"] = method
    images[image_id] = current
    save_ledger(root, ledger)
    return current


def image_rows(root: Path) -> list[dict[str, Any]]:
    ledger = load_ledger(root)
    rows: list[dict[str, Any]] = []
    images = ledger.get("images") or {}
    for image_id in sorted(images):
        row = images[image_id]
        if not isinstance(row, dict):
            continue
        if row.get("download_seconds") is not None:
            seconds = float(row["download_seconds"])
            label = f"image {image_id}"
        else:
            seconds = float(row.get("check_seconds") or 0)
            label = f"image {image_id} check"
        rows.append({
            "id": image_id,
            "label": label,
            "seconds": round(seconds, 3),
            "check_seconds": row.get("check_seconds"),
        })
    return rows


def _setup_rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for step in run.get("steps") or []:
        tool = str(step.get("tool") or "")
        caller = str(step.get("caller") or run.get("caller") or "")
        step_name = str(step.get("step") or "")
        label = f"setup {tool}"
        if caller:
            label += f" ({caller})"
        elif step_name:
            label += f" ({step_name})"
        rows.append({
            "id": tool,
            "label": label + " (included in this run)",
            "seconds": round(float(step.get("seconds") or 0), 3),
            "included_in_run": True,
            "ok": step.get("ok"),
        })
    return rows


def report_total(
    root: Path,
    run_seconds: float,
    *,
    run_id: str | None = None,
    run_ids: list[str] | None = None,
) -> tuple[float, list[dict[str, Any]]]:
    """Sum recorded image loads and the run that finishes at the report.

    ``run_id`` is one strategy execution. ``run_ids`` lists several executions
    in a session report without merging them into one execution id. Setup
    seconds are already inside ``run_seconds``. Image rows from other runs stay
    in the ledger and are not added.
    """
    ids: list[str] = []
    if run_id:
        ids.append(run_id)
    for rid in run_ids or []:
        if rid not in ids:
            ids.append(rid)
    if not ids:
        rows = image_rows(root)
    else:
        stored = load_ledger(root).get("runs") or {}
        rows = []
        for rid in ids:
            run = stored.get(rid) if isinstance(stored.get(rid), dict) else {}
            rows.extend(_setup_rows(run))
    run_row = {
        "id": "run",
        "label": "This run through the report",
        "seconds": round(float(run_seconds), 3),
    }
    rows.append(run_row)
    counted = [row for row in rows if not row.get("included_in_run")]
    total = round(sum(float(row["seconds"]) for row in counted), 3)
    return total, rows


def format_report_timing(rows: list[dict[str, Any]], total: float) -> list[str]:
    lines = [f"- {row['label']}: {row['seconds']}s" for row in rows]
    lines.append(f"- total: {total}s")
    return lines
