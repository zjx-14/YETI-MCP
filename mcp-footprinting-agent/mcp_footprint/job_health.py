"""Decide whether a submitted job is still running, and what to do if it is not.

This does not resubmit or cancel. It classifies the scheduler state and the
job log so the agent can tell the user the job is alive, or name one concrete
change before any new submission. A running job contributes its last 40 log
lines. A job that has stopped contributes the whole log.
"""

from __future__ import annotations

import json
import re
import shlex
from datetime import datetime
from typing import Any

from .job_resources import estimate_runtime, format_duration
from .step_eta import (
    allocate_steps,
    apply_launch,
    elapsed_hours_from_message,
    launch_context,
    progress_lines,
)
from .job_scope import JOB_SCOPE_FILENAME, normalize_scope_stage, scope_fields_from_present

_ALIVE = {"RUNNING", "PENDING", "CONFIGURING", "COMPLETING"}
_FAILED = {"FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "NODE_FAIL", "BOOT_FAIL", "DEADLINE"}


def read_job_log(ex: Any, run_dir: str, state: str) -> tuple[str, bool]:
    """Return ``(text, complete)``.

    A live scheduler state keeps the last 40 lines. Any other state reads the
    whole ``job.log``, because the failure is often above that tail.
    """
    path = run_dir.rstrip("/") + "/job.log"
    alive = str(state or "").split("+")[0] in _ALIVE
    if alive:
        tail = ex.run(f"tail -n 40 {shlex.quote(path)} 2>/dev/null")
        return (tail.stdout if getattr(tail, "ok", False) else ""), False
    got = ex.read_file(path, max_bytes=None)
    return (got.stdout if getattr(got, "ok", False) else ""), True

# Same files the pipeline writes from pipelines/benchmark_step_progress.py.
# Evaluate writes its live step under the evaluate directory, because that
# tree is the read-write bind inside the evaluate container.
PROGRESS_FILES = (
    JOB_SCOPE_FILENAME,
    "run_metrics/current_step.txt",
    "evaluate/run_metrics/current_step.txt",
    "run_metrics/phase_steps.tsv",
    "run_metrics/step_progress.tsv",
    "evaluate/run_metrics/phase_steps.tsv",
    "evaluate/run_metrics/step_progress.tsv",
    "run_metrics/caller_progress.json",
    "footprint_motif/progress.json",
    "evaluate/progress.json",
    "evaluate/mpbs_peak/progress.json",
    "spec.json",
    "library.json",
    "annotation/annotation_manifest.json",
)

_CURRENT_STEP_PATHS = (
    "run_metrics/current_step.txt",
    "evaluate/run_metrics/current_step.txt",
)

# Fallback when the caller is unknown. A known caller replaces the single
# "caller" slot with that method's own steps, then these downstream stages.
PIPELINE_STAGES = ("caller", "motif", "evaluate", "mpbs_peak")
_POST_STEPS = (
    ("motif", "footprint_motif"),
    ("evaluate", "evaluate"),
    ("mpbs_peak", "mpbs_peak"),
)
_GWAS_STEPS = (
    ("finemapping", "finemapping"),
    ("ldsc", "ldsc"),
    ("gchromvar", "gchromvar"),
)

# Steps written by each caller's pipeline.run() / _run_step_profiled.
# Order is the overall-bar division.
CALLER_STEPS: dict[str, tuple[tuple[str, str], ...]] = {
    "HINT": (
        ("00", "validate"),
        ("1", "preflight"),
        ("2", "prepare"),
        ("3", "execute"),
        ("4", "summary"),
    ),
    "Wellington": (
        ("00", "validate"),
        ("1", "prepare"),
        ("2", "wellington"),
        ("3", "summary"),
    ),
    "TOBIAS": (
        ("0", "validate"),
        ("1", "prepare"),
        ("2", "snakemake"),
        ("3", "summary"),
    ),
    "DNase2TF": (
        ("00", "validate"),
        ("1", "preflight"),
        ("2", "prepare"),
        ("3", "readlength"),
        ("4", "peakseq"),
        ("5", "bam2compact"),
        ("7", "split_compact"),
        ("8", "dnase2tf"),
        ("9", "merge_beds"),
        ("10", "summary"),
    ),
    "Neph": (
        ("00", "validate"),
        ("1", "prepare"),
        ("2", "chrom_list"),
        ("3", "cleavage_counts"),
        ("4", "fp2012"),
        ("5", "summary"),
    ),
    "ACCESS-ATAC": (
        ("00", "validate"),
        ("1", "preflight"),
        ("2", "prepare"),
        ("3", "execute"),
        ("4", "summary"),
    ),
    "CENTIPEDE": (
        ("00", "validate"),
        ("1", "bam_index"),
        ("2", "peaks_bed3"),
        ("3", "prepare_meme"),
        ("4", "getfasta"),
        ("5", "fimo"),
        ("6", "centipede_r"),
        ("7", "summary"),
    ),
    "Footprint-tools": (
        ("0", "validate"),
        ("1", "index"),
        ("2", "intervals"),
        ("3", "bias_model"),
        ("4", "learn_dm"),
        ("5", "detect"),
        ("6", "denovo_merge"),
        ("7", "learn_beta"),
        ("8", "bgzip_tabix"),
        ("9", "posterior"),
        ("10", "merge_posterior"),
        ("11", "summary"),
    ),
    "ChromBPNet": (
        ("0", "preflight"),
        ("2.1", "blacklist_slop_intersect"),
        ("2.2", "main_chrom_sizes"),
        ("3", "prep_splits"),
        ("4", "prep_nonpeaks"),
        ("5", "bias_model"),
        ("5b", "resolve_bias_h5"),
        ("6", "chrombpnet_train"),
        ("7", "footprints"),
        ("8.1", "deliverables"),
        ("8.2", "h5_summary"),
    ),
    "scPrinter": (
        ("encode_cpu", "encode_cpu"),
        ("encode_gpu", "encode_gpu"),
        ("print", "print"),
        ("export", "export"),
        ("step4_7", "step4_7"),
        ("step4_8", "step4_8"),
    ),
    "PIQ": (
        ("piq_0", "piq_0"),
        ("piq_2", "piq_2"),
        ("piq_3", "piq_3"),
        ("piq_fimo", "piq_fimo"),
        ("piq_import", "piq_import"),
    ),
    "TraceBIND": tuple(
        (str(i), name)
        for i, name in enumerate((
            "packages",
            "fragments",
            "peaks",
            "print_model",
            "mito_regions",
            "mito_counts",
            "obs_bias",
            "finetune",
            "mito_bias",
            "mito_fdr",
            "peak_bias",
            "peak_counts",
            "footprints",
        ))
    ),
}

# Benchmark or inner step id/name -> (caller, step id in CALLER_STEPS).
_STEP_ALIAS = {
    "hint_0": ("HINT", "00"),
    "hint_1": ("HINT", "1"),
    "hint_2": ("HINT", "2"),
    "hint_3": ("HINT", "3"),
    "hint_4": ("HINT", "4"),
    "footprinting_calling_signal": ("HINT", "3"),
    "hint_execute": ("HINT", "3"),
    "wellington_2": ("Wellington", "2"),
    "wellington": ("Wellington", "2"),
    "tobias_2": ("TOBIAS", "2"),
    "snakemake": ("TOBIAS", "2"),
    "neph_0": ("Neph", "00"),
    "neph_2": ("Neph", "2"),
    "neph_3": ("Neph", "3"),
    "neph_4": ("Neph", "4"),
    "cleavage_counts": ("Neph", "3"),
    "fp2012": ("Neph", "4"),
    "chrom_list": ("Neph", "2"),
    "access_atac_2": ("ACCESS-ATAC", "2"),
    "access_atac_3": ("ACCESS-ATAC", "3"),
    "centipede_r": ("CENTIPEDE", "6"),
    "learn_dm": ("Footprint-tools", "4"),
    "chrombpnet_train": ("ChromBPNet", "6"),
    "chrombpnet_run": ("ChromBPNet", "6"),
    "dnase2tf_2": ("DNase2TF", "8"),
    "peakseq": ("DNase2TF", "4"),
}

_STAGE_ALIASES = {
    "caller": "caller",
    "motif": "motif",
    "footprint_motif": "motif",
    "annotation": "annotation",
    "eval": "evaluate",
    "evaluate": "evaluate",
    "evaluate_motif_auprc": "evaluate",
    "mpbs_peak": "mpbs_peak",
    "mpbs_peak_literature": "mpbs_peak",
    "mpbs": "mpbs_peak",
}

_CHECKPOINT_STAGE = {
    "run_metrics/caller_progress.json": "caller",
    "footprint_motif/progress.json": "motif",
    "evaluate/progress.json": "evaluate",
    "evaluate/mpbs_peak/progress.json": "mpbs_peak",
}

_CKPT_KEYS = (
    "path", "phase", "step_id", "step_name", "status", "updated_at",
    "done_tfs", "total_tfs", "done", "total", "pct", "last_tf", "message",
)

_BAR_WIDTH = 20

_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"out of memory|oom-kill|Exceeded job memory|OUT_OF_MEMORY", re.I),
     "memory",
     "Out of memory. Raise the memory limit for this run before submitting again. Do not resubmit with the same limit."),
    (re.compile(r"time limit|TIMEOUT|DUE TO TIME LIMIT|CANCELLED.*time", re.I),
     "walltime",
     "Hit the time limit. Raise the wall time before submitting again."),
    (re.compile(r"No such file|not found|FileNotFound|No such file or directory", re.I),
     "missing_input",
     "An input path is missing. Fix the path or add the file. Do not resubmit unchanged."),
    (re.compile(r"CUDA|no GPU|unrecognized device", re.I),
     "gpu",
     "This job needs a GPU and the node has none. Resubmit on a GPU partition."),
    (re.compile(r"No space left|Disk quota exceeded", re.I),
     "disk",
     "The disk is full. Free space for this run before submitting again."),
)


def _annotation_record(text: str) -> tuple[str | None, str]:
    if not text.strip():
        return None, ""
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return None, ""
    if not isinstance(body, dict):
        return None, ""
    status = str(body.get("status") or "").strip()
    return (status or None), str(body.get("reason") or "")


def _annotation_status(text: str) -> str | None:
    return _annotation_record(text)[0]


def parse_current_step(text: str) -> dict[str, str]:
    """Parse ``run_metrics/current_step.txt`` (key=value lines)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def read_step_progress(files: dict[str, str]) -> dict[str, Any]:
    """Summarize pipeline progress files. ``files`` maps a relative path to its text.

    Missing files are omitted. A benchmark unit that is still inside one long step
    may only have the start line until the next tick; that is still a live step.
    When both the unit ``current_step.txt`` and the evaluate-local copy exist, the
    newer real snapshot wins. A parent ``heartbeat`` line does not replace a
    measured step. A failure that omitted its percent keeps that step's last percent.
    """
    present = {name: text for name, text in files.items() if text and text.strip()}
    if not present:
        return {"present": False}
    current = _pick_current_step(present)
    checkpoints: list[dict[str, Any]] = []
    for name, text in present.items():
        if name in {"spec.json", "library.json"} or not name.endswith(".json"):
            continue
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(body, dict):
            body = dict(body)
            body["path"] = name
            checkpoints.append(body)
    exit_code = current.get("exit_code")
    message = current.get("message", "")
    failed = (exit_code not in (None, "", "0")) or message.startswith("failed:")
    view: dict[str, Any] = {
        "present": True,
        "phase": current.get("phase"),
        "step_id": current.get("step_id"),
        "step_name": current.get("step_name"),
        "pct": current.get("pct"),
        "done": current.get("done"),
        "total": current.get("total"),
        "message": message or None,
        "updated_at": current.get("updated_at"),
        "current_step_path": current.get("_path"),
        "exit_code": exit_code,
        "failed": failed,
        "caller": _caller_from_spec(present.get("spec.json", "")),
        "annotation_status": _annotation_record(present.get("annotation/annotation_manifest.json", ""))[0],
        "annotation_reason": _annotation_record(present.get("annotation/annotation_manifest.json", ""))[1],
        **scope_fields_from_present(present),
        "checkpoints": [
            {k: row.get(k) for k in _CKPT_KEYS}
            for row in checkpoints
        ],
    }
    library = _library_from_spec(present.get("spec.json", ""))
    measured = _library_from_spec(present.get("library.json", ""))
    if measured:
        library = {**library, **measured}
    for key in (
        "assay", "depth", "n_reads", "n_fragments", "n_barcodes",
        "count_source", "count_note", "bam", "n_tfs", "cell_line", "sample",
        "n_loci", "locus_snps", "n_traits",
    ):
        if library.get(key) is not None:
            view[key] = library[key]
    for key, value in _launch_from_spec(present.get("spec.json", "")).items():
        view.setdefault(key, value)
    observed = _observed_step_hours(present, checkpoints)
    live_id = str(view.get("step_id") or "")
    live_name = str(view.get("step_name") or "")
    live_keys = [live_id, live_name, live_id.lower(), live_name.lower()]
    alias = _alias_step(live_id, live_name)
    if alias:
        live_keys.extend((alias[1], str(alias[1]).lower()))
    for key in live_keys:
        observed.pop(key, None)
    if observed:
        view["observed_hours"] = observed
    return view


def _remember_observed(found: dict[str, float], step_id: str, step_name: str, hours: float) -> None:
    if hours <= 0:
        return
    keys = [step_id, step_name]
    alias = _alias_step(step_id, step_name)
    if alias:
        keys.append(alias[1])
    for key in keys:
        text = str(key or "").strip()
        if not text:
            continue
        found[text] = hours
        found[text.lower()] = hours


def _parse_ts(text: str) -> datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _hours_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end <= start:
        return None
    return (end - start).total_seconds() / 3600.0


def _observed_from_phase_steps(text: str, found: dict[str, float]) -> None:
    for line in text.splitlines():
        if not line.strip() or line.startswith("phase\t"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 6:
            continue
        step_id, step_name, wall = parts[1], parts[2], parts[3]
        exit_code = parts[5].strip()
        notes = parts[6] if len(parts) > 6 else ""
        lowered = notes.lower()
        if "skipped" in lowered or "cancelled" in lowered or "canceled" in lowered:
            continue
        if exit_code not in {"", "0"}:
            continue
        try:
            hours = float(wall) / 3600.0
        except ValueError:
            continue
        _remember_observed(found, step_id, step_name, hours)


def _observed_from_step_progress(text: str, found: dict[str, float]) -> None:
    grouped: dict[str, list[tuple[datetime, str, str, float]]] = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("ts_utc\t"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 7:
            continue
        stamp = _parse_ts(parts[0])
        if stamp is None:
            continue
        try:
            pct = float(parts[6] or 0)
        except ValueError:
            pct = 0.0
        grouped.setdefault(parts[2] or parts[3], []).append((stamp, parts[2], parts[3], pct))
    for rows in grouped.values():
        rows.sort(key=lambda item: item[0])
        if rows[-1][3] < 99.9:
            continue
        hours = _hours_between(rows[0][0], rows[-1][0])
        if hours is None:
            continue
        step_id, step_name = rows[-1][1], rows[-1][2]
        if step_id in found or step_name in found or step_id.lower() in found:
            continue
        _remember_observed(found, step_id, step_name, hours)


def _observed_from_checkpoints(checkpoints: list[dict[str, Any]], found: dict[str, float]) -> None:
    for row in checkpoints:
        status = str(row.get("status") or "").lower()
        try:
            pct = float(row.get("pct") or 0)
        except (TypeError, ValueError):
            pct = 0.0
        if status not in {"done", "ok", "finished", "complete"} and pct < 99.9:
            continue
        hours = _hours_between(_parse_ts(str(row.get("started_at") or "")), _parse_ts(str(row.get("updated_at") or "")))
        if hours is None:
            continue
        step_id = str(row.get("step_id") or "")
        step_name = str(row.get("step_name") or "")
        if step_id in found or (step_name and step_name in found):
            continue
        _remember_observed(found, step_id, step_name, hours)


def _observed_step_hours(files: dict[str, str], checkpoints: list[dict[str, Any]]) -> dict[str, float]:
    """Wall hours of steps that already finished in this run."""
    found: dict[str, float] = {}
    for name, text in files.items():
        if name.endswith("phase_steps.tsv"):
            _observed_from_phase_steps(text, found)
    for name, text in files.items():
        if name.endswith("step_progress.tsv"):
            _observed_from_step_progress(text, found)
    _observed_from_checkpoints(checkpoints, found)
    return found


def _library_from_spec(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(body, dict):
        return {}
    library = body.get("library")
    if isinstance(library, dict):
        return library
    keys = (
        "assay", "depth", "n_reads", "n_fragments", "n_barcodes",
        "count_source", "count_note", "bam", "n_tfs", "cell_line", "sample",
        "n_loci", "locus_snps", "n_traits",
    )
    if any(key in body for key in keys):
        return {key: body[key] for key in keys if body.get(key) is not None}
    return {}


def _launch_from_spec(text: str) -> dict[str, Any]:
    """Cores, partition, and chromosome subset written on the run spec."""
    if not text.strip():
        return {}
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(body, dict):
        return {}
    out: dict[str, Any] = {}
    if body.get("cpus") is not None:
        out["cpus"] = body.get("cpus")
    if body.get("partition"):
        out["partition"] = body.get("partition")
    if body.get("chroms"):
        out["chroms"] = body.get("chroms")
    if body.get("genome"):
        out["genome"] = body.get("genome")
    return out


def _caller_from_spec(text: str) -> str | None:
    if not text.strip():
        return None
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        body = None
    if isinstance(body, dict) and body.get("caller"):
        return str(body["caller"])
    match = re.search(r'"caller"\s*:\s*"([^"]+)"', text)
    return match.group(1) if match else None


def _is_heartbeat_row(row: dict[str, str]) -> bool:
    return str(row.get("message") or "").startswith("heartbeat ")


def _row_measured(row: dict[str, str]) -> bool:
    return bool(str(row.get("pct") or "").strip() or str(row.get("done") or "").strip())


def _row_failed(row: dict[str, str]) -> bool:
    code = row.get("exit_code")
    message = str(row.get("message") or "")
    return (code not in (None, "", "0")) or message.startswith("failed:")


def _pick_current_step(present: dict[str, str]) -> dict[str, str]:
    """Choose the live step from the unit file and the evaluate-local copy.

    A parent heartbeat is not a new step: it must not hide a measured line just
    because its timestamp is newer. A failure that dropped its percent keeps the
    last measured percent of that same step, so the bar stays where the work was.
    """
    parsed: list[dict[str, str]] = []
    for path in _CURRENT_STEP_PATHS:
        text = present.get(path, "")
        if not text.strip():
            continue
        row = parse_current_step(text)
        row["_path"] = path
        parsed.append(row)
    if not parsed:
        return {}
    real = [row for row in parsed if not _is_heartbeat_row(row)]
    pool = real or parsed
    chosen = dict(max(pool, key=lambda row: row.get("updated_at") or ""))
    if _row_failed(chosen) and not _row_measured(chosen):
        donors = [row for row in parsed if _row_measured(row)]
        if donors:
            donor = max(donors, key=lambda row: row.get("updated_at") or "")
            coarse = str(chosen.get("step_id") or "").strip().lower() in {"", "caller"}
            same = coarse or (
                bool(chosen.get("step_id")) and chosen.get("step_id") == donor.get("step_id")
            ) or (
                bool(chosen.get("step_name")) and chosen.get("step_name") == donor.get("step_name")
            )
            if same:
                for key in ("pct", "done", "total"):
                    if donor.get(key):
                        chosen[key] = donor[key]
                if coarse:
                    for key in ("phase", "step_id", "step_name"):
                        if donor.get(key):
                            chosen[key] = donor[key]
    return chosen


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_count(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}"


def _fmt_pct(pct: float | None) -> str:
    if pct is None:
        return "—"
    rounded = round(float(pct), 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{int(round(rounded))}%"
    return f"{rounded:.1f}%"


def _clamp_pct(pct: float | None) -> float | None:
    if pct is None:
        return None
    return round(max(0.0, min(100.0, float(pct))), 2)


def render_bar(pct: float | None, *, width: int = _BAR_WIDTH) -> str:
    """One text bar. Unknown progress is an empty track."""
    if pct is None:
        return "[" + ("░" * width) + "]"
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round(width * clamped / 100.0))
    if clamped > 0 and filled == 0:
        filled = 1
    if clamped < 100 and filled == width:
        filled = width - 1
    filled = min(width, max(0, filled))
    return "[" + ("█" * filled) + ("░" * (width - filled)) + "]"


def _fraction(done: Any, total: Any) -> float | None:
    done_f = _as_float(done)
    total_f = _as_float(total)
    if done_f is None or total_f is None or total_f <= 0:
        return None
    return _clamp_pct(100.0 * done_f / total_f)


def _canon_caller(name: Any) -> str | None:
    raw = str(name or "").strip()
    if not raw:
        return None
    from .method_identity import canonical_method_id

    mapped = canonical_method_id(raw)
    if mapped and mapped in CALLER_STEPS:
        return mapped
    if raw in CALLER_STEPS:
        return raw
    folded = raw.lower().replace("_", "-")
    for key in CALLER_STEPS:
        if key.lower() == raw.lower() or key.lower().replace("_", "-") == folded:
            return key
    return None


def _plan_for(
    caller: str | None,
    workflow_stages: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Progress plan for this job only — not every downstream stage in the catalog."""
    caller_steps = CALLER_STEPS.get(caller or "")
    if caller_steps:
        caller_plan: list[tuple[str, str]] = list(caller_steps)
    else:
        caller_plan = [("caller", "caller")]

    if not workflow_stages:
        if caller_steps:
            return caller_plan + list(_POST_STEPS)
        return [(stage, stage) for stage in PIPELINE_STAGES]

    post = dict(_POST_STEPS + _GWAS_STEPS)
    post["annotation"] = "annotation"
    plan: list[tuple[str, str]] = []
    seen: set[str] = set()
    ordered: list[str] = []
    for stage in workflow_stages:
        key = normalize_scope_stage(str(stage))
        if key in seen:
            continue
        seen.add(key)
        ordered.append(key)
    if "caller" in seen:
        plan.extend(caller_plan)
    for key in ordered:
        if key != "caller" and key in post:
            plan.append((key, post[key]))
    return plan or caller_plan


def _alias_step(step_id: Any, step_name: Any) -> tuple[str, str] | None:
    for key in (str(step_id or "").strip(), str(step_name or "").strip()):
        hit = _STEP_ALIAS.get(key) or _STEP_ALIAS.get(key.lower())
        if hit:
            return hit
    return None


def _resolve_caller(progress: dict[str, Any]) -> str | None:
    caller = _canon_caller(progress.get("caller"))
    if caller:
        return caller
    step_id = str(progress.get("step_id") or "").strip()
    step_name = str(progress.get("step_name") or "").strip()
    named = _canon_caller(step_name)
    if named and step_id.lower() in {"", "caller", named.lower()}:
        return named
    alias = _alias_step(step_id, step_name)
    if alias:
        return alias[0]
    if step_id.lower().startswith("hint"):
        return "HINT"
    return None


def _spread_caller(n_steps: int, pct: float) -> tuple[int, float]:
    """Map one caller-wide percent onto that caller's own steps."""
    if n_steps <= 0:
        return 0, 0.0
    pos = max(0.0, min(100.0, pct)) / 100.0 * n_steps
    if pos >= n_steps:
        return n_steps - 1, 100.0
    index = int(pos)
    if pos == index and index > 0:
        return index, 0.0
    return index, (pos - index) * 100.0


def _locate_step(
    progress: dict[str, Any],
    step_pct: float,
) -> tuple[list[tuple[str, str]], int | None, float | None, bool]:
    """Return plan, index, fill used for the Overall progress bar, and whether the live step is coarse.

    The coarse caller slot (``step_id=caller``) is spread across that method's steps.
    A concrete step id stays on that step and keeps its own percent.
    """
    caller = _resolve_caller(progress)
    wf = progress.get("workflow_stages")
    stages = list(wf) if isinstance(wf, list) and wf else None
    plan = _plan_for(caller, stages)
    step_id = str(progress.get("step_id") or "").strip()
    step_name = str(progress.get("step_name") or "").strip()
    stage = _stage_of(step_id, step_name, progress.get("phase"))
    ids = [item[0] for item in plan]
    coarse_id = step_id.lower() in {"", "caller"}
    if stage in {"motif", "annotation", "evaluate", "mpbs_peak"} and stage in ids:
        return plan, ids.index(stage), step_pct, False
    alias = None if coarse_id else _alias_step(step_id, step_name)
    target = alias[1] if alias and (caller is None or alias[0] == caller) else step_id
    for index, (sid, name) in enumerate(plan):
        if not coarse_id and target and target == sid:
            return plan, index, step_pct, False
        if (
            not coarse_id
            and step_name
            and step_name.lower() == name.lower()
            and sid not in {"motif", "annotation", "evaluate", "mpbs_peak", "caller"}
        ):
            return plan, index, step_pct, False
    caller_slots = [i for i, (sid, _) in enumerate(plan) if sid not in {"motif", "annotation", "evaluate", "mpbs_peak", "caller"}]
    coarse = stage == "caller" or step_id.lower() in {"", "caller"}
    if caller and caller_slots and coarse:
        index, fill = _spread_caller(len(caller_slots), step_pct)
        return plan, caller_slots[index], fill, True
    if stage in ids:
        return plan, ids.index(stage), step_pct, False
    job_stage = str(progress.get("stage") or "").strip()
    if job_stage:
        from .workflow_progress import REFERENCE_STEPS, tool_for_job_stage

        tool = tool_for_job_stage(job_stage)
        if tool:
            label = REFERENCE_STEPS.get(tool, tool)
            ids = [item[0] for item in plan]
            if tool in ids:
                return plan, ids.index(tool), step_pct, False
            return [(tool, label), *plan], 0, step_pct, False
    return plan, None, step_pct, False


def _stage_of(step_id: Any, step_name: Any, phase: Any) -> str | None:
    for key in (step_id, step_name):
        mapped = _STAGE_ALIASES.get(str(key or "").strip().lower())
        if mapped:
            return mapped
    if str(phase or "").strip().lower() == "core":
        return "caller"
    return None


def _checkpoint_fraction(row: dict[str, Any]) -> tuple[float | None, str]:
    done_tfs = _as_float(row.get("done_tfs"))
    total_tfs = _as_float(row.get("total_tfs"))
    if done_tfs is not None and total_tfs is not None and total_tfs > 0:
        detail = f"{_fmt_count(done_tfs)}/{_fmt_count(total_tfs)} TFs"
        last = str(row.get("last_tf") or "").strip()
        if last:
            detail += f" · {last}"
        return _fraction(done_tfs, total_tfs), detail
    done = _as_float(row.get("done"))
    total = _as_float(row.get("total"))
    if done is not None and total is not None and total > 0:
        return _fraction(done, total), f"{_fmt_count(done)}/{_fmt_count(total)}"
    return _as_float(row.get("pct")), ""


def _checkpoints_by_stage(progress: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for row in progress.get("checkpoints") or []:
        if not isinstance(row, dict):
            continue
        stage = _CHECKPOINT_STAGE.get(str(row.get("path") or ""))
        if not stage:
            stage = _stage_of(row.get("step_id"), row.get("step_name"), row.get("phase"))
        if stage:
            found[stage] = row
    return found


def _bar_line(label: str, bar: str, pct: float | None, detail: str) -> str:
    tail = f"  {detail}" if detail else ""
    return f"{label}\n{bar}  {_fmt_pct(pct):>6}{tail}"


def parse_elapsed_hours(token: str | None) -> float | None:
    """Hours from a Slurm or ``ps`` elapsed field (``[DD-]HH:MM:SS`` or ``MM:SS``)."""
    text = str(token or "").strip()
    if not text or text.upper() in {"INVALID", "UNLIMITED", "UNKNOWN"}:
        return None
    days = 0
    if "-" in text:
        day, text = text.split("-", 1)
        if not day.isdigit():
            return None
        days = int(day)
    parts = text.split(":")
    if not 2 <= len(parts) <= 3:
        return None
    try:
        nums = [float(part) for part in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        hours, minutes, seconds = 0.0, nums[0], nums[1]
    else:
        hours, minutes, seconds = nums
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if total <= 0:
        return None
    return total / 3600.0


def _known_elapsed_hours(progress: dict[str, Any]) -> float | None:
    raw = progress.get("elapsed_hours")
    if isinstance(raw, (int, float)) and float(raw) > 0:
        return float(raw)
    return elapsed_hours_from_message(progress.get("message"))


def _with_scheduler_elapsed(progress: dict[str, Any] | None, status: dict[str, Any]) -> dict[str, Any]:
    """Use the scheduler clock when the step file has not recorded ``elapsed_s``."""
    progress = dict(progress or {})
    if _known_elapsed_hours(progress):
        return progress
    hours = parse_elapsed_hours(status.get("elapsed"))
    if hours:
        progress["elapsed_hours"] = hours
    return progress


_TIME_FILL_CAP = 95.0
_OUTSIDE_CALLER_WALL = {"motif", "annotation", "evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping"}


def _core_position(
    plan: list[tuple[str, str]] | None,
    index: int | None,
    fill: float | None,
) -> tuple[float | None, bool]:
    """Fraction of caller-plus-motif steps finished, and whether the live step is later."""
    if not plan or index is None:
        return None, False
    core = [
        i for i, (sid, _) in enumerate(plan)
        if sid not in {"evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping"}
    ]
    if not core:
        return None, False
    if index > core[-1]:
        return 1.0, True
    done = 0.0
    for i in core:
        if i < index:
            done += 1.0
        elif i == index:
            done += max(0.0, min(100.0, float(fill or 0.0))) / 100.0
    return done / len(core), False


def _launch_from_progress(progress: dict[str, Any]) -> dict[str, Any]:
    cpus = progress.get("cpus")
    try:
        cpus_n = int(cpus) if cpus is not None else None
    except (TypeError, ValueError):
        cpus_n = None
    return launch_context(
        scheduler=progress.get("scheduler"),
        container_runtime=progress.get("container_runtime"),
        cpus=cpus_n,
        partition=progress.get("partition"),
        chroms=progress.get("chroms"),
        genome=progress.get("genome"),
    )


def _core_remaining(rows: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    """Caller-plus-motif prior and remaining. Downstream stages stay out of this pair."""
    prior = 0.0
    left = 0.0
    seen = False
    for row in rows:
        if row.get("id") in {"evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping"}:
            continue
        hours = row.get("hours")
        if not isinstance(hours, (int, float)):
            continue
        seen = True
        prior += float(hours)
        rem = row.get("remaining_hours")
        if isinstance(rem, (int, float)):
            left += float(rem)
    if not seen:
        return None, None
    return round(prior, 4), round(left, 4)


def _eta_view(
    progress: dict[str, Any],
    *,
    plan: list[tuple[str, str]] | None = None,
    index: int | None = None,
    fill: float | None = None,
    finished: bool = False,
    queued: bool = False,
) -> dict[str, Any]:
    """Runtime estimate for the bar text. Every run gets a line, including a miss."""
    from .workflow_progress import PHASE_LABELS, REFERENCE_HOURS, tool_for_job_stage

    tool = tool_for_job_stage(progress.get("stage"))
    if tool and not _resolve_caller(progress):
        hours = REFERENCE_HOURS.get(tool)
        label = PHASE_LABELS.get(tool, tool)
        note = f"{label}, plan {hours:g} h" if isinstance(hours, (int, float)) else label
        step = {
            "id": tool,
            "name": label,
            "hours": hours,
            "state": "running",
            "remaining_hours": hours,
        }
        return {
            "available": True,
            "hours": hours,
            "basis": "this plan step",
            "note": note,
            "text": f"Estimate: {note}",
            "remaining_hours": hours,
            "steps": [step] if isinstance(hours, (int, float)) and float(hours) > 0 else [],
            "mode": "reference",
        }
    est = estimate_runtime(
        progress.get("caller"),
        assay=progress.get("assay"),
        depth=progress.get("depth"),
        n_reads=_as_float(progress.get("n_reads")),
        n_fragments=_as_float(progress.get("n_fragments")),
        n_barcodes=_as_float(progress.get("n_barcodes")),
        count_source=progress.get("count_source"),
        count_note=progress.get("count_note"),
        n_groups=_as_float(progress.get("n_tfs")),
        group_size=_as_float(progress.get("group_size")),
        n_loci=_as_float(progress.get("n_loci")),
        locus_snps=_as_float(progress.get("locus_snps")),
        n_traits=_as_float(progress.get("n_traits")),
        cell_line=progress.get("cell_line"),
        sample=progress.get("sample"),
    )
    if not est["available"]:
        return {**est, "text": f"Estimate: {est['note']}", "remaining_hours": None, "steps": []}
    if plan is None:
        wf = progress.get("workflow_stages")
        stages = list(wf) if isinstance(wf, list) and wf else None
        plan = _plan_for(_resolve_caller(progress), stages)
    adjusted, notes = apply_launch(est, _launch_from_progress(progress))
    observed = progress.get("observed_hours")
    rows = allocate_steps(
        plan,
        adjusted,
        index=None if finished or queued else index,
        fill=None if finished or queued else fill,
        elapsed_hours=None if finished else _known_elapsed_hours(progress),
        observed_hours=observed if isinstance(observed, dict) else None,
    )
    if finished:
        for row in rows:
            row["state"] = "done"
            if row.get("hours") is not None:
                row["remaining_hours"] = 0.0
    core_prior, core_left = _core_remaining(rows)
    if adjusted.get("split") == "history" and core_prior is not None:
        headline = core_prior
    else:
        headline = float(adjusted.get("hours") or est["hours"])
    total = format_duration(float(headline))
    basis = str(adjusted.get("basis") or est.get("basis") or "")
    if finished:
        text = f"about {total} ({basis})"
        remaining = 0.0
    elif queued:
        text = f"about {total}, not started ({basis})"
        remaining = float(headline)
    else:
        frac, past = _core_position(plan, index, fill)
        if adjusted.get("split") == "history" and core_left is not None and not past:
            remaining = core_left
            text = f"about {total}, about {format_duration(remaining)} left ({basis})"
        elif frac is None:
            text = f"about {total} ({basis})"
            remaining = None
        elif past:
            text = f"calling and motif about {total} finished ({basis})"
            remaining = 0.0
        elif any(row.get("pace_note") for row in rows) and core_left is not None:
            remaining = core_left
            text = f"about {total}, about {format_duration(remaining)} left ({basis})"
        else:
            remaining = float(headline) * (1.0 - frac)
            text = f"about {total}, about {format_duration(remaining)} left ({basis})"
    if not finished:
        extra = progress_lines(rows)
        if notes:
            extra.append("；".join(notes))
        if extra:
            text = text + "\n" + "\n".join(extra)
    total_left = 0.0
    have_left = False
    for row in rows:
        rem = row.get("remaining_hours")
        if isinstance(rem, (int, float)):
            total_left += float(rem)
            have_left = True
    return {
        **adjusted,
        "text": text,
        "remaining_hours": None if remaining is None else round(float(remaining), 4),
        "total_remaining_hours": round(total_left, 4) if have_left else None,
        "steps": rows,
        "notes": notes,
    }


def _fill_from_elapsed(
    progress: dict[str, Any],
    plan: list[tuple[str, str]],
    index: int | None,
    *,
    coarse: bool,
) -> float | None:
    """Percent from elapsed time over the step estimate, when the checkpoint is still 0.

    A coarse caller-wide clock is divided by the caller wall, not by the first sub-step.
    The result stays under 100 until the step actually finishes.
    """
    elapsed = _known_elapsed_hours(progress)
    if elapsed is None or index is None:
        return None
    preview = _eta_view(progress, plan=plan, index=index, fill=0.0)
    rows = [row for row in (preview.get("steps") or []) if isinstance(row, dict)]
    if coarse:
        hours = 0.0
        seen = False
        for row in rows:
            if row.get("id") in _OUTSIDE_CALLER_WALL:
                continue
            value = row.get("hours")
            if isinstance(value, (int, float)) and float(value) > 0:
                hours += float(value)
                seen = True
        if not seen:
            return None
    else:
        running = next((row for row in rows if row.get("state") == "running"), None)
        value = running.get("hours") if isinstance(running, dict) else None
        if not isinstance(value, (int, float)) or float(value) <= 0:
            return None
        hours = float(value)
    return min(_TIME_FILL_CAP, 100.0 * float(elapsed) / hours)


def build_progress_bars(
    progress: dict[str, Any] | None,
    *,
    finished: bool = False,
    queued: bool = False,
    warming_up: bool = False,
) -> dict[str, Any]:
    """Two bars: overall run position, and percent inside the active step.

    Overall progress walks only the stages in ``workflow_stages`` / ``goal`` (from
    ``job_scope.json`` or ``spec.json``). Default when unset: caller steps plus motif → evaluate →
    mpbs_peak. A single caller-wide percent is spread
    across those caller steps. A concrete step id stays on that step.     The step
    bar uses ``current_step.txt`` percent when that percent has moved, then
    done/total, then the matching checkpoint (``done_tfs``). A still-zero
    checkpoint uses elapsed time over that step's estimate, and stays below
    100 until the step finishes. The Overall progress bar counts finished steps plus
    that same fraction. An estimate line is always included, then one
    remaining time per step and a total. Caller and motif come from previous
    runs. Caller, evaluate, mpbs_peak, LDSC, g-chromVAR, and finemapping scale
    from the historical reference table by assay, depth, and group count.
    Finished parts of this run correct what is left. Environment setup and
    downloads are estimated from a short check.
    """
    progress = dict(progress or {})
    scheduler_done = bool(finished)
    if finished and progress.get("present"):
        progress["pct"] = "100"
        progress["failed"] = False
        if not str(progress.get("message") or "").strip():
            progress["message"] = "finished"
        finished = False
    elif finished:
        return _bars_at(
            100.0, 100.0, stage=None, detail="finished", step_name="finished", mark_done=True,
            eta=_eta_view(progress, finished=True),
        )

    present = bool(progress.get("present"))
    if not present:
        elapsed_known = _known_elapsed_hours(progress)
        running_without_checkpoint = (
            warming_up
            and isinstance(elapsed_known, (int, float))
            and float(elapsed_known) > 0
        )
        if not running_without_checkpoint:
            if queued:
                return _bars_at(
                    0.0, 0.0, stage=None, detail="not started", step_name="not started",
                    mark_pending=True, overall_note="queued",
                    eta=_eta_view(progress, queued=True),
                )
            if warming_up:
                return _bars_at(
                    0.0, 0.0, stage=None, detail="waiting for first checkpoint",
                    step_name="starting",
                    mark_pending=True, overall_note="job started",
                    eta=_eta_view(progress),
                )
            return _bars_at(
                0.0, 0.0, stage=None, detail="no checkpoint yet", step_name="waiting",
                mark_pending=True, overall_note="no checkpoint yet",
                eta=_eta_view(progress),
            )
        progress["present"] = True

    stage = _stage_of(progress.get("step_id"), progress.get("step_name"), progress.get("phase"))
    by_stage = _checkpoints_by_stage(progress)
    step_pct = _clamp_pct(_as_float(progress.get("pct")))
    if step_pct is None:
        step_pct = _fraction(progress.get("done"), progress.get("total"))
    step_detail = str(progress.get("message") or "").strip()
    matched = by_stage.get(stage or "")
    if matched:
        ckpt_pct, ckpt_detail = _checkpoint_fraction(matched)
        if step_pct is None:
            step_pct = ckpt_pct
        if ckpt_detail:
            step_detail = ckpt_detail
    if stage is None and by_stage:
        plan_ids = {sid for sid, _ in _plan_for(_resolve_caller(progress), progress.get("workflow_stages"))}
        scan = [s for s in reversed(PIPELINE_STAGES) if s in plan_ids] or list(reversed(PIPELINE_STAGES))
        for name in scan:
            if name in by_stage:
                stage = name
                if step_pct is None:
                    step_pct, extra = _checkpoint_fraction(by_stage[name])
                    if extra:
                        step_detail = extra
                break
    if step_pct is None:
        step_pct = 0.0
    step_name = str(progress.get("step_name") or progress.get("step_id") or stage or "").strip()
    plan, index, overall_fill, coarse = _locate_step(progress, step_pct)
    if not progress.get("failed") and float(step_pct or 0.0) <= 0.0 and index is not None:
        filled = _fill_from_elapsed(progress, plan, index, coarse=coarse)
        if filled:
            step_pct = filled
            note = "estimated from elapsed time"
            step_detail = f"{step_detail} · {note}" if step_detail else note
            plan, index, overall_fill, coarse = _locate_step(progress, step_pct)
    if index is not None and plan[index][0] not in {"motif", "annotation", "evaluate", "mpbs_peak", "caller"}:
        step_name = plan[index][1]
        if coarse:
            step_detail = step_detail or f"caller {_fmt_pct(step_pct)}"
            step_pct = float(overall_fill or 0.0)
    fill = overall_fill if overall_fill is not None else step_pct
    wf = progress.get("workflow_stages")
    scope_note = ""
    from .workflow_progress import tool_for_job_stage

    if tool_for_job_stage(progress.get("stage")):
        scope_note = "scope=" + ",".join(sid for sid, _name in plan)
    elif isinstance(wf, list) and wf:
        scope_note = f"scope={','.join(str(s) for s in wf)}"
    elif progress.get("goal"):
        scope_note = f"goal={progress.get('goal')}"
    return _bars_at(
        None if index is None else overall_fill,
        step_pct,
        stage=stage,
        detail=step_detail,
        step_name=step_name,
        failed=bool(progress.get("failed")),
        plan=plan,
        index=index,
        overall_fill=overall_fill,
        scope_note=scope_note,
        eta=_eta_view(
            progress, plan=plan, index=index, fill=fill, finished=scheduler_done,
        ),
    )


def _bars_at(
    overall_pct: float | None,
    step_pct: float | None,
    *,
    stage: str | None,
    detail: str,
    step_name: str,
    failed: bool = False,
    mark_done: bool = False,
    mark_pending: bool = False,
    overall_note: str | None = None,
    plan: list[tuple[str, str]] | None = None,
    index: int | None = None,
    overall_fill: float | None = None,
    scope_note: str = "",
    eta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rows = plan or [(name, name) for name in PIPELINE_STAGES]
    n = len(rows)
    if plan is None:
        idx = PIPELINE_STAGES.index(stage) if stage in PIPELINE_STAGES else None
        fill = step_pct
    else:
        idx = index
        fill = step_pct if overall_fill is None else overall_fill
    if mark_done:
        overall_pct = 100.0
        step_pct = 100.0
    elif idx is not None and fill is not None:
        overall_pct = _clamp_pct((idx * 100.0 + float(fill)) / n)
    elif overall_pct is None and step_pct is not None and stage is None and not mark_pending:
        overall_pct = step_pct
    stages: list[dict[str, Any]] = []
    for i, (sid, name) in enumerate(rows):
        if mark_done:
            state, pct = "done", 100.0
        elif mark_pending and idx is None:
            state, pct = "pending", 0.0
        elif idx is None:
            state, pct = "pending", 0.0
        elif i < idx:
            state, pct = "done", 100.0
        elif i == idx:
            if failed:
                state = "failed"
            elif float(step_pct or 0.0) >= 100.0:
                state = "done"
            else:
                state = "running"
            pct = float(fill or 0.0)
        else:
            state, pct = "pending", 0.0
        stages.append({"id": sid, "name": name, "state": state, "pct": _clamp_pct(pct)})
    for stage, row in zip(stages, list((eta or {}).get("steps") or [])):
        if isinstance(row, dict):
            stage["hours"] = row.get("hours")
            stage["remaining_hours"] = row.get("remaining_hours")
            if row.get("note"):
                stage["note"] = row.get("note")
    if idx is not None:
        shown = rows[idx][1]
        overall_detail = f"{shown} · {idx + 1}/{n}"
    elif mark_done:
        overall_detail = overall_note or "finished"
    else:
        overall_detail = overall_note or detail or "stage unknown"
    if scope_note:
        overall_detail = f"{overall_detail} · {scope_note}"
    step_label_detail = detail or step_name
    total_left = (eta or {}).get("total_remaining_hours")
    if not isinstance(total_left, (int, float)):
        total_left = (eta or {}).get("remaining_hours")
    if isinstance(total_left, (int, float)) and float(total_left) > 0:
        overall_detail = f"{overall_detail} · about {format_duration(float(total_left))} left"
    running_stage = next((row for row in stages if row.get("state") == "running"), None)
    step_left = running_stage.get("remaining_hours") if isinstance(running_stage, dict) else None
    if isinstance(step_left, (int, float)) and float(step_left) > 0:
        step_label_detail = f"{step_label_detail} · about {format_duration(float(step_left))} left"
    overall_bar = render_bar(overall_pct)
    step_bar = render_bar(step_pct)
    eta = eta or _eta_view({})
    eta_text = str(eta.get("text") or "").strip()
    lines = [_bar_line("Overall progress", overall_bar, overall_pct, overall_detail)]
    if eta_text:
        lines.append(eta_text)
    lines.append(_bar_line("Current step", step_bar, step_pct, step_label_detail))
    text = "\n".join(lines)
    return {
        "overall": {
            "label": "Overall progress",
            "pct": _clamp_pct(overall_pct),
            "bar": overall_bar,
            "detail": overall_detail,
            "stages": stages,
        },
        "step": {
            "label": "Current step",
            "pct": _clamp_pct(step_pct),
            "bar": step_bar,
            "name": step_name or None,
            "detail": step_label_detail or None,
        },
        "eta": eta,
        "text": text,
    }


def _step_clause(progress: dict[str, Any]) -> str:
    if not progress.get("present"):
        return ""
    bits = [progress.get("phase"), progress.get("step_name") or progress.get("step_id")]
    if progress.get("pct"):
        bits.append(f"{progress['pct']}%")
    if progress.get("message"):
        bits.append(str(progress["message"]))
    text = " ".join(str(b) for b in bits if b)
    return f" Pipeline step: {text}." if text else ""


def assess_job_health(
    status: dict[str, Any],
    log_tail: str = "",
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify one status record, an optional log tail, and pipeline step progress."""
    state = str(status.get("state") or "UNKNOWN").split("+")[0]
    exit_code = str(status.get("exit_code") or "")
    detail = str(status.get("detail") or "")
    text = "\n".join(part for part in (state, detail, log_tail) if part)

    problem = ""
    remedy = ""
    for pattern, kind, advice in _PATTERNS:
        if pattern.search(text):
            problem = kind
            remedy = advice
            break

    progress = _with_scheduler_elapsed(progress, status)
    step = _step_clause(progress)

    def _emit(payload: dict[str, Any]) -> dict[str, Any]:
        done = payload.get("state") == "COMPLETED" and payload.get("healthy") and not payload.get("alive")
        waiting = payload.get("state") == "PENDING" and not progress.get("present")
        warming = payload.get("state") == "RUNNING" and not progress.get("present")
        bars = build_progress_bars(
            progress,
            finished=bool(done),
            queued=bool(waiting),
            warming_up=bool(warming),
        )
        payload = dict(payload)
        payload["bars"] = bars
        text = str(bars.get("text") or "").strip()
        if text:
            payload["summary"] = str(payload.get("summary") or "").rstrip() + "\n" + text
        return payload

    if progress.get("failed") and state in _ALIVE:
        return _emit({
            "alive": True,
            "healthy": False,
            "state": state,
            "problem": problem or "step_failed",
            "remedy": remedy or (
                "The run step progress file reports a failure while the scheduler still "
                "lists the job. Tell the user the step and the log tail. If this is not memory, "
                "wall time, a missing path, GPU, or disk, call recommend_caller and wait for "
                "confirmation before switching callers."
            ),
            "switch_caller": not problem,
            "progress": progress,
            "summary": f"Scheduler state is {state}, but the run step failed.{step}",
        })
    if state in _ALIVE and not problem:
        waiting = state == "PENDING"
        base = "Job is queued and has not started." if waiting else "Job is still running."
        if progress.get("present") and not waiting:
            base = f"Job is still running.{step}"
        return _emit({
            "alive": True,
            "healthy": True,
            "state": state,
            "problem": "",
            "remedy": "",
            "progress": progress,
            "summary": base,
        })
    ann_status = str(progress.get("annotation_status") or "")
    if ann_status == "failed" and (state == "COMPLETED" or exit_code in {"0", "3"} or state in _FAILED):
        reason = str(progress.get("annotation_reason") or "")
        caller_missing = "footprint BED not found" in reason
        return _emit({
            "alive": False,
            "healthy": False,
            "state": "PARTIAL",
            "problem": "annotation_failed",
            "caller_status": "unverified" if caller_missing else "succeeded",
            "annotation_status": "failed",
            "overall_status": "partial",
            "remedy": (
                "The caller output footprints.bed is missing, so annotation cannot resume."
                if caller_missing else
                "Resume from the annotation stage. Do not rerun the caller."
            ),
            "progress": progress,
            "summary": (
                "Annotation failed and the caller output could not be verified. "
                "The composite job is partial."
                if caller_missing else
                "Caller finished successfully. Annotation failed, so the composite "
                "job is partial. Downstream stages that need the TF annotation were "
                "not run."
            ) + step,
        })
    if state == "COMPLETED" or (exit_code == "0" and state not in _FAILED):
        return _emit({
            "alive": False,
            "healthy": True,
            "state": "COMPLETED",
            "problem": "",
            "caller_status": "succeeded",
            "annotation_status": ann_status or None,
            "overall_status": "complete",
            "remedy": "Call collect_results to retrieve the outputs.",
            "progress": progress,
            "summary": "Job finished successfully." + step,
        })
    if state == "SUSPENDED":
        return _emit({
            "alive": True,
            "healthy": False,
            "state": state,
            "problem": problem or "suspended",
            "remedy": remedy or "Job is suspended. Check the queue reason and confirm before cancelling this job id.",
            "progress": progress,
            "summary": "Job is still present but suspended, not computing." + step,
        })
    if not problem and (state in _FAILED or (exit_code.isdigit() and exit_code != "0")):
        problem = "failed"
        remedy = (
            "Not memory, wall time, a missing path, GPU, or disk. Tell the user which caller failed "
            "and show the log tail. Call recommend_caller for the next caller and wait for confirmation "
            "before prepare_run or submit_job. Do not resubmit unchanged, and do not switch callers before confirmation."
        )
    if not problem:
        return _emit({
            "alive": False,
            "healthy": False,
            "state": state,
            "problem": "unknown",
            "remedy": "State is unknown. Call job_health once more; if it is still unknown, read job.log in the run directory.",
            "progress": progress,
            "summary": f"Cannot tell whether the job is still running (state={state})." + step,
        })
    return _emit({
        "alive": False,
        "healthy": False,
        "state": state if state not in {"COMPLETED"} else "FAILED",
        "problem": problem,
        "remedy": remedy,
        "switch_caller": problem == "failed",
        "progress": progress,
        "summary": f"Job stopped: {problem}." + step,
    })
