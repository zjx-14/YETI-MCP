"""Authoritative job wall time / peak memory from Slurm or local run artifacts."""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Callable

from .spill_account import accounted_peak_mem_gb

_MEM_UNIT_GB = {"B": 1 / (1024 ** 3), "K": 1 / (1024 ** 2), "M": 1 / 1024,
                "G": 1.0, "T": 1024.0}

# Sources accepted for Track B wall-time labels (not submission→poll duration).
RELIABLE_WALL_SOURCES = frozenset({
    "sacct_elapsed_raw",
    "phase_steps_wall_elapsed",
    "caller_progress_elapsed",
})

# Slurm MaxRSS is the cgroup high-water mark. local_tree_rss is a sampled sum of
# the process tree on a scheduler-less run, recorded the same way but not a
# training label. spill_account is a sort-step RSS+tmpdir component only.
RELIABLE_MEMORY_SOURCES = frozenset({
    "sacct_max_rss",
    "sacct_max_rss+spill",
})

PARTIAL_MEMORY_SOURCES = frozenset({
    "spill_account_kb",
})


def _parse_elapsed_raw_seconds(token: str) -> float | None:
    raw = (token or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return float(raw)
    if re.fullmatch(r"\d+:\d{2}:\d{2}", raw):
        h, m, s = raw.split(":")
        return float(int(h) * 3600 + int(m) * 60 + int(s))
    return None


def _parse_mem_gb(token: str) -> float | None:
    mem = (token or "").strip()
    if not mem:
        return None
    match = re.fullmatch(r"([0-9.]+)\s*([KMGTB]?)", mem)
    if not match or float(match.group(1)) <= 0:
        return None
    return float(match.group(1)) * _MEM_UNIT_GB.get(match.group(2) or "K", 0.0)


def _is_step_job_id(job_id: str) -> bool:
    """Slurm step and batch/extern lines use a dot; array tasks use an underscore."""
    return "." in (job_id or "")


def _split_sacct_row(parts: list[str]) -> dict[str, str] | None:
    """Accept JobID|State|ElapsedRaw|MaxRSS|AllocTRES, JobID|Elapsed|MaxRSS, or Elapsed|MaxRSS."""
    if len(parts) >= 4 and _parse_elapsed_raw_seconds(parts[1]) is None:
        row = {
            "job_id": parts[0].strip(),
            "state": parts[1].strip(),
            "elapsed": parts[2].strip(),
            "mem": parts[3].strip(),
            "tres": parts[4].strip() if len(parts) > 4 else "",
        }
        return row
    if len(parts) >= 3 and (
        _parse_elapsed_raw_seconds(parts[1]) is not None or parts[1].strip() == ""
    ):
        return {
            "job_id": parts[0].strip(),
            "state": "",
            "elapsed": parts[1].strip(),
            "mem": parts[2].strip(),
            "tres": parts[3].strip() if len(parts) > 3 else "",
        }
    if len(parts) >= 2:
        return {
            "job_id": "",
            "state": "",
            "elapsed": parts[0].strip(),
            "mem": parts[1].strip(),
            "tres": "",
        }
    return None


def _gpu_from_tres(tres: str) -> dict[str, Any]:
    """Read an explicit GPU model from AllocTRES. Never invent one."""
    text = (tres or "").strip()
    if not text:
        return {"gpu_identity_status": "unverified"}
    if "gpu" not in text.lower():
        return {"gpu_count": 0, "gpu_type": "", "gpu_identity_status": "cpu_only"}
    named = re.search(r"gres/gpu:([A-Za-z][A-Za-z0-9._-]*)", text)
    count = re.search(r"gres/gpu(?::[A-Za-z0-9._-]+)?(?:=|:)?(\d+)", text)
    if named:
        if not count:
            return {
                "gpu_type": named.group(1),
                "gpu_identity_status": "unverified",
            }
        return {
            "gpu_type": named.group(1),
            "gpu_count": int(count.group(1)),
            "gpu_identity_status": "verified",
        }
    if count:
        return {
            "gpu_count": int(count.group(1)),
            "gpu_type": "",
            "gpu_identity_status": "unverified",
        }
    return {"gpu_identity_status": "unverified"}


def parse_slurm_sacct_usage(text: str, job_id: str | None = None) -> dict[str, Any]:
    """Parse parsable ``sacct -X -P`` rows for the main job only.

    Step lines (``job.batch``, ``job.extern``) are ignored. When ``job_id`` is
    given, only that exact main id is kept, so an array sibling is not merged in.
    Wall time is the maximum ElapsedRaw among kept lines, not a sum. MaxRSS is
    the maximum. A missing field stays missing.
    """
    wall_sec: float | None = None
    peak_gb: float | None = None
    state = ""
    kept_job = ""
    gpu: dict[str, Any] = {}
    saw_tres = False
    n_lines = 0
    wanted = str(job_id or "").strip()
    for line in (text or "").splitlines():
        parts = line.split("|")
        row = _split_sacct_row(parts)
        if row is None:
            continue
        n_lines += 1
        row_job = row["job_id"]
        if row_job and _is_step_job_id(row_job):
            continue
        if wanted and row_job and row_job != wanted:
            continue
        elapsed = _parse_elapsed_raw_seconds(row["elapsed"])
        mem_gb = _parse_mem_gb(row["mem"])
        if elapsed is None and mem_gb is None and not row["state"] and not row["tres"]:
            continue
        if row_job:
            kept_job = row_job
        if row["state"]:
            state = row["state"]
        if elapsed is not None:
            wall_sec = elapsed if wall_sec is None else max(wall_sec, elapsed)
        if mem_gb is not None:
            peak_gb = mem_gb if peak_gb is None else max(peak_gb, mem_gb)
        if len(parts) >= 5:
            saw_tres = True
            if row["tres"]:
                parsed = _gpu_from_tres(row["tres"])
                if parsed.get("gpu_identity_status") == "verified" or not gpu:
                    gpu = parsed
    if saw_tres and not gpu:
        gpu = {"gpu_identity_status": "unverified"}
    if wall_sec is None and peak_gb is None and not state and not gpu:
        return {}
    out: dict[str, Any] = {"sacct_lines": n_lines}
    if kept_job:
        out["sacct_job_id"] = kept_job
    if state:
        out["sacct_state"] = state
    if wall_sec is not None:
        out["wall_hours"] = round(wall_sec / 3600.0, 4)
        out["wall_source"] = "sacct_elapsed_raw"
    if peak_gb is not None:
        out["peak_mem_gb"] = round(peak_gb, 4)
        out["memory_source"] = "sacct_max_rss"
    out.update(gpu)
    return out


def spill_account_kb(run_dir: str, run_command: Callable[[str], Any]) -> int:
    path = f"{run_dir.rstrip('/')}/spill_account_kb"
    res = run_command(f"cat {shlex.quote(path)} 2>/dev/null")
    if not getattr(res, "ok", False):
        return 0
    token = (getattr(res, "stdout", "") or "").strip().split()
    if not token or not token[0].isdigit():
        return 0
    return int(token[0])


def _wall_from_phase_steps(text: str) -> float | None:
    """Sum wall_elapsed_sec for non-skipped caller steps in phase_steps.tsv."""
    total_sec = 0.0
    found = False
    for line in text.splitlines():
        if not line.strip() or line.startswith("phase\t"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 4:
            continue
        notes = parts[6] if len(parts) > 6 else ""
        if "skipped" in notes.lower():
            continue
        try:
            total_sec += float(parts[3])
            found = True
        except ValueError:
            continue
    if not found or total_sec <= 0:
        return None
    return round(total_sec / 3600.0, 4)


def _wall_from_caller_progress(body: dict[str, Any]) -> float | None:
    """Use caller_progress started_at→updated_at when step completed."""
    status = str(body.get("status") or "").lower()
    pct = float(body.get("pct") or 0)
    if status not in {"done", "ok", "finished", "complete"} and pct < 99.0:
        return None
    start = body.get("started_at") or body.get("started")
    end = body.get("updated_at") or body.get("finished_at")
    if body.get("elapsed_sec") is not None:
        try:
            return round(float(body["elapsed_sec"]) / 3600.0, 4)
        except (TypeError, ValueError):
            pass
    if not start or not end:
        return None
    from datetime import datetime

    def _parse(ts: str) -> datetime | None:
        try:
            return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None

    t0, t1 = _parse(str(start)), _parse(str(end))
    if t0 is None or t1 is None or t1 <= t0:
        return None
    return round((t1 - t0).total_seconds() / 3600.0, 4)


def slurm_job_metrics(job_id: str, run_command: Callable[[str], Any]) -> dict[str, Any]:
    if not job_id:
        return {}
    res = run_command(
        f"sacct -j {shlex.quote(str(job_id))} -n -X -P "
        "-o JobID,State,ElapsedRaw,MaxRSS,AllocTRES 2>/dev/null")
    if not getattr(res, "ok", False):
        return {}
    return parse_slurm_sacct_usage(getattr(res, "stdout", "") or "", job_id=str(job_id))


def local_job_metrics(
    run_dir: str,
    *,
    run_command: Callable[[str], Any],
    read_file: Callable[..., Any],
) -> dict[str, Any]:
    """Prefer in-run step telemetry over submission-to-collection duration."""
    base = run_dir.rstrip("/")
    out: dict[str, Any] = {}
    rc = run_command(f"cat {shlex.quote(base + '/job.exitcode')} 2>/dev/null")
    if not getattr(rc, "ok", False) or not (rc.stdout or "").strip().isdigit():
        return out

    for rel in ("run_metrics/phase_steps.tsv", "evaluate/run_metrics/phase_steps.tsv"):
        pf = read_file(f"{base}/{rel}", max_bytes=None)
        if getattr(pf, "ok", False) and pf.stdout:
            hours = _wall_from_phase_steps(pf.stdout)
            if hours is not None:
                out["wall_hours"] = hours
                out["wall_source"] = "phase_steps_wall_elapsed"
                break

    if "wall_hours" not in out:
        for rel in ("run_metrics/caller_progress.json",):
            cf = read_file(f"{base}/{rel}", max_bytes=None)
            if getattr(cf, "ok", False) and cf.stdout.strip():
                try:
                    body = json.loads(cf.stdout)
                except json.JSONDecodeError:
                    body = {}
                if isinstance(body, dict):
                    hours = _wall_from_caller_progress(body)
                    if hours is not None:
                        out["wall_hours"] = hours
                        out["wall_source"] = "caller_progress_elapsed"

    if "wall_hours" not in out:
        out["wall_unreliable_diagnostic"] = {
            "reason": "no phase_steps or caller_progress elapsed; submission-to-collection not used",
        }

    rss = run_command(f"cat {shlex.quote(base + '/job.maxrss_kb')} 2>/dev/null")
    token = (getattr(rss, "stdout", "") or "").strip().split() if getattr(rss, "ok", False) else []
    if token and token[0].isdigit() and int(token[0]) > 0:
        out["peak_mem_gb"] = round(int(token[0]) / (1024 ** 2), 4)
        out["memory_source"] = "local_tree_rss"

    spill_kb = spill_account_kb(run_dir, run_command)
    if spill_kb > 0 and "peak_mem_gb" not in out:
        out["peak_mem_gb"] = accounted_peak_mem_gb(None, spill_kb)
        out["memory_source"] = "spill_account_kb"
        out["memory_reliability"] = "partial_spill_component"
    return out


def annotate_metric_reliability(measured: dict[str, Any]) -> dict[str, Any]:
    """Attach wall_reliability / memory_reliability for eligibility filtering."""
    out = dict(measured)
    wall_src = out.get("wall_source")
    if wall_src in RELIABLE_WALL_SOURCES and out.get("wall_hours"):
        out["wall_reliability"] = "authoritative"
    elif out.get("wall_hours"):
        out["wall_reliability"] = "unreliable"
    else:
        out["wall_reliability"] = "unavailable"

    mem_src = out.get("memory_source")
    if mem_src in RELIABLE_MEMORY_SOURCES and out.get("peak_mem_gb"):
        out["memory_reliability"] = "authoritative"
    elif mem_src in {"local_tree_rss", "local_tree_rss+spill"} and out.get("peak_mem_gb"):
        out["memory_reliability"] = "sampled"
    elif mem_src in PARTIAL_MEMORY_SOURCES and out.get("peak_mem_gb"):
        out.setdefault("memory_reliability", "partial_spill_component")
    elif out.get("peak_mem_gb"):
        out["memory_reliability"] = "unreliable"
    else:
        out["memory_reliability"] = "unavailable"
    return out


def collect_measured_resources(
    *,
    job_id: str | None,
    run_dir: str | None,
    scheduler: str | None,
    run_command: Callable[[str], Any],
    read_file: Callable[..., Any],
) -> dict[str, Any]:
    """Merge Slurm sacct and local telemetry without using Slurm requests."""
    measured: dict[str, Any] = {}
    if scheduler == "slurm" or (scheduler and scheduler != "none"):
        measured.update(slurm_job_metrics(job_id or "", run_command))
    if run_dir:
        local = local_job_metrics(run_dir, run_command=run_command, read_file=read_file)
        for key, value in local.items():
            if key == "wall_unreliable_diagnostic":
                measured["wall_unreliable_diagnostic"] = value
                continue
            if key == "wall_hours" and measured.get("wall_hours") is not None:
                continue
            if key == "wall_source" and measured.get("wall_source"):
                continue
            if value is not None:
                measured[key] = value
        spill_kb = spill_account_kb(run_dir, run_command)
        if spill_kb and measured.get("peak_mem_gb") is not None:
            before = measured.get("peak_mem_gb")
            measured["peak_mem_gb"] = accounted_peak_mem_gb(before, spill_kb)
            if measured.get("memory_source") == "sacct_max_rss":
                measured["memory_source"] = "sacct_max_rss+spill"
            elif (
                measured.get("memory_source") == "local_tree_rss"
                and measured.get("peak_mem_gb") != before
            ):
                measured["memory_source"] = "local_tree_rss+spill"
    return annotate_metric_reliability(measured)