"""Plan, attempt, and evidence records for one existing task.

This module does not mint a ``task_id``. The caller passes the id from
``ContextManager``. ``run_id``, ``job_id``, and a session directory are not
accepted as a task id.

A plan revision is immutable once frozen. A retry writes a new attempt for
the same ``step_id``. An open attempt whose external effect cannot be
verified stays ``UNKNOWN`` and is not submitted again.

``lifecycle/cursor.json`` is the workflow cursor: the step and unit position
for one ``task_id`` and one plan revision. It is not the full execution
state. Attempts, evidence, and plan revisions are separate files in the same
task directory. A host session or an MCP connection does not own it. The
on-disk name stays ``cursor.json``. ``execution_state.json`` is not read.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import uuid
from pathlib import Path
from typing import Any, Callable

from .context_store import SCHEMA_VERSION, utc_now

# On-disk names for the workflow cursor (step and unit position).
EXECUTION_CURSOR_FILE = "cursor.json"
EXECUTION_CURSOR_MIRROR = "cursor.mirror.json"
_CURSOR_CONFLICT_DETAIL = (
    "The workflow cursor mirror does not match "
    "tasks/<task_id>/lifecycle/cursor.json. That file is the step and unit "
    "position for this task. It is not the full execution state. "
    "Neither file was overwritten."
)

_EXPERIENCE_HOURS = {
    "setup": (0.1, 0.25, 1.0),
    "preprocess": (0.5, 2.0, 8.0),
    "prep_chain": (0.2, 1.0, 4.0),
    "caller": (1.0, 4.0, 24.0),
    "motif": (0.2, 1.0, 6.0),
    "evaluate": (0.2, 1.0, 6.0),
    "evaluate.mpbs": (0.1, 0.5, 3.0),
    "genetic": (0.5, 2.0, 12.0),
    "figures": (0.05, 0.2, 1.0),
    "report": (0.05, 0.1, 0.5),
    "external_evaluate": (0.2, 1.0, 6.0),
    "benchmark": (1.0, 4.0, 24.0),
    "downstream": (0.2, 1.0, 6.0),
}
_QUEUE_HOURS = (0.0, 1.0, 12.0)
_UNIT_LOCAL = frozenset({"prep_chain", "caller", "downstream", "external_evaluate"})
_TERMINAL = frozenset({"SUCCEEDED", "FAILED", "SKIPPED"})
_OPEN = frozenset({"PREPARED", "RUNNING"})


def _manager(manager):
    if manager is not None:
        return manager
    from .context_manager import default_manager

    return default_manager()


def _task_id(task_id: str) -> str:
    from .context_manager import require_task_id

    return require_task_id(task_id)


def _root(manager, task_id: str) -> Path:
    return manager.store.directory / "tasks" / _task_id(task_id)


def _read(manager, path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    body = manager.store.read_json(path)
    return body if isinstance(body, dict) else None


def _write(manager, path: Path, body: dict[str, Any]) -> None:
    body.setdefault("schema_version", SCHEMA_VERSION)
    manager.store.write_json(path, body)


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex


def _plan_id(task_id: str) -> str:
    return "plan-" + _task_id(task_id)


def _fingerprint(request: dict[str, Any]) -> dict[str, Any]:
    paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    return {
        "caller": request.get("caller"),
        "assay": request.get("assay"),
        "genome": request.get("genome"),
        "genome_status": request.get("genome_status"),
        "workdir": request.get("workdir"),
        "execution": request.get("execution"),
        "goal": request.get("goal"),
        "stages": sorted(str(item) for item in (request.get("stages") or [])),
        "paths": {str(key): str(value) for key, value in sorted(paths.items()) if value},
    }


def _genome_resolved(request: dict[str, Any]) -> bool:
    genome = str(request.get("genome") or "").strip()
    if not genome:
        return False
    if request.get("genome_confirmed") is True:
        return True
    return str(request.get("genome_status") or "") == "confirmed"


def _input_identity(request: dict[str, Any], explicit: str | None = None) -> str:
    if explicit:
        return str(explicit)
    payload = repr(_fingerprint(request)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _experience(step_id: str) -> dict[str, Any]:
    band = _EXPERIENCE_HOURS.get(step_id, (0.1, 1.0, 8.0))
    return {
        "optimistic_hours": band[0],
        "likely_hours": band[1],
        "conservative_hours": band[2],
        "kind": "ESTIMATED",
        "confidence": "low",
        "basis": "experience band; not a calibrated resource-table prediction",
        "runtime_hours": band[1],
        "queue_wait_hours": None,
        "included_in": None,
    }


def _caller_hours(request: dict[str, Any]) -> dict[str, Any] | None:
    """Calibrated caller time when the resource table matches this request.

    The table's wall hours are caller-plus-motif time. They are not the
    workflow total. A missing table or a missing caller returns None.
    """
    caller = str(request.get("caller") or "").strip()
    if not caller or request.get("force_unscoped_estimate"):
        return None
    try:
        from .job_resources import estimate_runtime
    except Exception:
        return None
    try:
        estimated = estimate_runtime(
            caller,
            assay=request.get("assay"),
            n_reads=request.get("n_reads"),
            n_fragments=request.get("n_fragments"),
            n_barcodes=request.get("n_barcodes"),
            depth=request.get("depth"),
        )
    except Exception:
        return None
    if not isinstance(estimated, dict) or not estimated.get("available"):
        return None
    hours = estimated.get("hours")
    if not isinstance(hours, (int, float)):
        return None
    likely = float(hours)
    return {
        "optimistic_hours": round(likely * 0.7, 4),
        "likely_hours": round(likely, 4),
        "conservative_hours": round(likely * 1.6, 4),
        "kind": "calibrated",
        "confidence": "medium" if estimated.get("mode") == "library" else "low",
        "basis": str(estimated.get("basis") or "resource table"),
        "runtime_hours": round(likely, 4),
        "queue_wait_hours": None,
        "included_in": None,
        "covers": "caller_and_motif",
        "note": estimated.get("note"),
    }


def _units(request: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, str]:
    raw = request.get("units")
    units: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or not item.get("unit_id"):
                continue
            units.append({
                "unit_id": str(item["unit_id"]),
                "bam": item.get("bam") or (item.get("inputs") or {}).get("bam"),
                "inputs": dict(item.get("inputs") or {}),
            })
    if not units:
        units = [{"unit_id": str(request.get("out_name") or "run"), "bam": None, "inputs": {}}]
        return units, False, "skip_remaining"
    independent = (
        str(request.get("aggregation_mode") or "") == "by-celltype"
        and len(units) >= 2
        and len({unit.get("bam") for unit in units}) == len(units)
        and all(unit.get("bam") for unit in units)
    )
    requested = str(request.get("unit_failure_policy") or "")
    if independent:
        policy = "isolate_independent_units"
    else:
        policy = "skip_remaining"
    note = ""
    if requested == "isolate_independent_units" and not independent:
        note = "isolate was requested without distinct per-unit inputs; shared failure policy stays skip_remaining"
    return units, independent, policy if not note else "skip_remaining"


def _prep_steps(request: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        from .user_autopilot import _prep_chain_steps
    except Exception:
        return []
    user_inputs = {"paths": dict(request.get("paths") or {})}
    user_inputs.update({key: request.get(key) for key in ("downsample_pct", "downsample_seed", "paired_scatac")})
    try:
        return list(_prep_chain_steps(request, user_inputs) or [])
    except Exception:
        return []


def select_steps(request: dict[str, Any]) -> dict[str, Any]:
    """Choose steps from the request. A fixed phase list is not copied through."""
    data_source = str(request.get("data_source") or "")
    input_mode = str(request.get("input_mode") or "")
    stages = {str(item) for item in (request.get("stages") or [])}
    goal = str(request.get("goal") or "")
    paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    selected: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []

    def add(step_id: str, *, needs_genome: bool, parent: str | None = None, internal: bool = False) -> None:
        selected.append({
            "step_id": step_id,
            "needs_genome": needs_genome,
            "parent_step_id": parent,
            "top_level": not internal,
            "retry_allowed": step_id not in {"report"},
            "parallel_across_units": (
                not internal and (step_id in _UNIT_LOCAL or (independent_units and step_id in {"motif", "evaluate", "genetic"}))
            ),
        })

    environment_ready = request.get("environment_ready") is True
    _unit_rows, independent_units, _unit_policy = _units(request)
    single = str(request.get("single_stage") or "").strip()
    if single:
        add(single, needs_genome=single not in {"figures", "report", "setup"})
    elif data_source == "benchmark_template" and request.get("dataset"):
        if not environment_ready:
            add("setup", needs_genome=False)
        else:
            excluded.append({"step_id": "setup", "reason": "environment already recorded ready"})
        add("preprocess", needs_genome=True)
        add("benchmark", needs_genome=True)
    elif input_mode == "evaluate_external_only":
        if not environment_ready:
            add("setup", needs_genome=False)
        add("external_evaluate", needs_genome=False)
    else:
        if not environment_ready:
            add("setup", needs_genome=False)
        else:
            excluded.append({"step_id": "setup", "reason": "environment already recorded ready"})
        prep = _prep_steps(request)
        if prep:
            add("prep_chain", needs_genome=True)
            for step in prep:
                stage = str(step.get("mcp_stage") or "")
                if stage:
                    excluded.append({
                        "step_id": stage,
                        "reason": "internal prep_chain substep; not a top-level task",
                    })
        elif paths.get("bam") or paths.get("fragments") or paths.get("bedpe"):
            excluded.append({"step_id": "prep_chain", "reason": "recorded inputs do not need a prep chain"})
        wants_caller = "caller" in stages or goal.startswith("footprint") or not stages
        if input_mode != "evaluate_external_only" and wants_caller and goal != "report_only":
            add("caller", needs_genome=True)
        if "motif" in stages:
            add("motif", needs_genome=True)
        if "evaluate" in stages or goal in {"footprint_evaluate", "gwas_full"}:
            add("evaluate", needs_genome=True)
            add("evaluate.mpbs", needs_genome=True, parent="evaluate", internal=True)
            excluded.append({"step_id": "mpbs", "reason": "MPBS stays inside evaluate"})
        if stages & {"ldsc", "gwas_ldsc", "gchromvar", "gwas_gchromvar", "finemapping", "genetic"} or goal.startswith("gwas"):
            add("genetic", needs_genome=True)
        if "downstream" in stages:
            have = {item["step_id"] for item in selected}
            if "motif" not in have:
                add("motif", needs_genome=True)
            if "evaluate" not in have:
                add("evaluate", needs_genome=True)
                add("evaluate.mpbs", needs_genome=True, parent="evaluate", internal=True)
                excluded.append({"step_id": "mpbs", "reason": "MPBS stays inside evaluate"})
            if "genetic" not in have and (stages & {"ldsc", "gwas_ldsc", "gchromvar", "gwas_gchromvar", "finemapping", "genetic"} or goal.startswith("gwas")):
                add("genetic", needs_genome=True)
            excluded.append({
                "step_id": "downstream",
                "reason": "expanded into motif, evaluate, and genetic steps on this task",
            })
        if "figures" in stages or goal in {"footprint_evaluate", "gwas_ldsc", "gwas_gchromvar", "gwas_full"} or goal.startswith("footprint"):
            add("figures", needs_genome=False)
    if not single:
        add("report", needs_genome=False)
    preferred = [
        "setup", "preprocess", "prep_chain", "benchmark", "caller", "external_evaluate",
        "motif", "evaluate", "evaluate.mpbs", "genetic", "figures", "report",
    ]
    rank = {name: index for index, name in enumerate(preferred)}
    selected.sort(key=lambda step: rank.get(step["step_id"], len(preferred)))
    for index, step in enumerate(selected, start=1):
        step["order"] = index
        previous = [item["step_id"] for item in selected[: index - 1] if item.get("top_level") or item["step_id"] == step.get("parent_step_id")]
        if step.get("parent_step_id"):
            step["depends_on"] = [step["parent_step_id"]]
        elif previous:
            step["depends_on"] = [previous[-1]]
        else:
            step["depends_on"] = []
        step["outputs"] = [f"{step['step_id']}.result"]
        step["evidence"] = f"{step['step_id']} exit status and declared outputs"
    return {"steps": selected, "excluded": excluded}


WORKFLOW_SCHEMA = "workflow-plan-1"
_STEP_OUTPUTS = {
    "caller": ("caller.footprints", "bed", "readable footprint bed; a path that merely exists is not READY"),
    "motif": ("motif.scored_bed", "bed", "scored motif bed with the declared TF rows"),
    "evaluate": ("evaluate.summary", "table", "evaluate summary written by this attempt"),
    "figures": ("figures.delivery", "image", "figure file named by the frozen figure plan"),
    "report": ("report.markdown", "markdown", "report file written on the execution host"),
    "setup": ("setup.environment", "record", "environment readiness recorded by this attempt; exit 0 is not the condition"),
}


def genetic_operations(request: dict[str, Any]) -> set[str]:
    """Sub-operations inside the genetic step. The frozen request selects them."""
    stages = {str(item) for item in (request.get("stages") or [])}
    goal = str(request.get("goal") or "")
    paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    ops: set[str] = set()
    if stages & {"ldsc", "gwas_ldsc"} or goal in {"gwas", "gwas_ldsc", "gwas_full"}:
        ops.add("ldsc")
    if "finemapping" in stages or goal in {"gwas", "gwas_full"}:
        ops.add("finemapping")
    if stages & {"gchromvar", "gwas_gchromvar"} or goal == "gwas_gchromvar" or (goal == "gwas_full" and paths.get("footprint_dir")):
        ops.add("gchromvar")
    if "genetic" in stages and not ops:
        ops.update({"ldsc", "finemapping"})
    return ops


_GENETIC_OUTPUTS = {
    "ldsc": ("genetic.ldsc_summary", "table", "ldsc_summary.json written by run_ldsc.sh", "ldsc_summary.json"),
    "finemapping": ("genetic.pip_bed", "bed", "pip.bed written by run_finemapping.sh", "pip.bed"),
    "gchromvar": ("genetic.gchromvar_tsv", "table", "gchromvar.tsv written by run_gchromvar.sh", "gchromvar.tsv"),
}


def _genetic_output_specs(ops: set[str]) -> list[tuple[str, str, str]]:
    return [(_GENETIC_OUTPUTS[name][0], _GENETIC_OUTPUTS[name][1], _GENETIC_OUTPUTS[name][2]) for name in ("ldsc", "finemapping", "gchromvar") if name in ops]


def _genetic_suboperations(ops: set[str], *, motif_selected: bool) -> list[dict[str, Any]]:
    """Inputs and outputs each sub-operation actually reads and writes."""
    footprint = "motif.scored_bed" if motif_selected else "caller.footprints"
    rows: list[dict[str, Any]] = []
    if "ldsc" in ops:
        rows.append({
            "id": "ldsc",
            "inputs": ["input.sumstats", "input.ld_reference", footprint],
            "outputs": ["genetic.ldsc_summary"],
            "program_output": "ldsc_summary.json",
        })
    if "finemapping" in ops:
        rows.append({
            "id": "finemapping",
            "inputs": ["input.sumstats", "input.ld_reference"],
            "outputs": ["genetic.pip_bed"],
            "program_output": "pip.bed",
        })
    if "gchromvar" in ops:
        pip = "genetic.pip_bed" if "finemapping" in ops else "input.pip_bed"
        rows.append({
            "id": "gchromvar",
            "inputs": ["input.annotation", "input.footprint_dir", pip],
            "outputs": ["genetic.gchromvar_tsv"],
            "program_output": "gchromvar.tsv",
        })
    return rows


def _prep_output_specs(steps: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """File outputs the selected prep route actually names. Unused routes add nothing."""
    bam = False
    peaks = False
    for step in steps:
        stage = str(step.get("mcp_stage") or "")
        tool = str(step.get("mcp_tool") or "")
        lowered = str(step.get("outputs") or "").lower()
        if ".bam" in lowered or lowered.strip().endswith("bam"):
            bam = True
        produces_peaks = stage == "peaks" or tool == "run_peak_calling" or "narrowpeak" in lowered or "peaks.bed" in lowered
        if produces_peaks and stage != "peaks_optional":
            peaks = True
        elif stage == "peaks_optional" and ("narrowpeak" in lowered or "peaks.bed" in lowered):
            peaks = True
    specs: list[tuple[str, str, str]] = []
    if bam:
        specs.append(("prep.bam", "bam", "bam produced by prep_chain; an external input file is not this artifact"))
    if peaks:
        specs.append(("prep.peaks", "bed", "peaks produced by prep_chain; a user-supplied peaks file is not this artifact"))
    if steps and not specs:
        specs.append(("prep.record", "record", "prep route recorded its selected substeps; exit 0 is not the condition"))
    return specs


def _first_path(paths: dict[str, Any], request: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        recorded = str(paths.get(key) or request.get(key) or "")
        if recorded:
            return recorded
    return ""


def _task_input_artifacts(request: dict[str, Any], enriched: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """External inputs stay unresolved until a later check reads the file."""
    paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    genome = str(request.get("genome") or "").strip()
    confirmed = str(request.get("genome_status") or "") == "confirmed" and bool(genome)
    lengths = request.get("chromosome_lengths") if isinstance(request.get("chromosome_lengths"), dict) else {}
    bam_locations: dict[str, str] = {}
    units = request.get("units") if isinstance(request.get("units"), list) else []
    if str(request.get("aggregation_mode") or "") == "by-celltype":
        for unit in units:
            if isinstance(unit, dict) and unit.get("unit_id") and unit.get("bam"):
                bam_locations[str(unit["unit_id"])] = str(unit["bam"])
    if not bam_locations:
        bam_locations["run"] = str(paths.get("bam") or "")
    explicit_index = str(paths.get("bai") or paths.get("index") or "")
    index_locations = {
        unit: explicit_index if explicit_index and unit == "run" else (f"{bam}.bai" if bam else "")
        for unit, bam in bam_locations.items()
    }
    peaks = str(paths.get("peaks") or "")
    peak_locations = {unit: peaks for unit in bam_locations}
    created: list[dict[str, Any]] = []

    def add(artifact_id: str, kind: str, locations: dict[str, str], source_type: str = "task_input") -> None:
        consumers = [step["step_id"] for step in enriched if artifact_id in (step.get("inputs") or [])]
        if not consumers and artifact_id not in {"input.motif_reference", "input.sumstats", "input.ld_reference", "input.annotation", "input.chip"}:
            return
        primary = next((value for value in locations.values() if value), "")
        created.append({
            "artifact_id": artifact_id,
            "artifact_type": kind,
            "type": kind,
            "producer": "task_input",
            "producer_step_id": "task_input",
            "source_type": source_type,
            "source_uri": primary,
            "physical_location": primary,
            "locations": locations,
            "format": kind,
            "genome_build": genome if confirmed else "",
            "unit_id": "run" if list(locations) == ["run"] else None,
            "scope": "unit" if len(locations) > 1 else "task",
            "validation_status": "unresolved" if artifact_id == "input.genome" and not confirmed else "MISSING",
            "status": "unresolved" if artifact_id == "input.genome" and not confirmed else "MISSING",
            "validation_evidence": "",
            "consumers": consumers,
            "required": True,
            "chromosome_lengths": lengths if artifact_id in {"input.genome", "input.bam"} else {},
            "required_genome": genome if confirmed and artifact_id != "input.genome" else "",
            "verification": "validated at execution; a recorded path is not READY",
        })

    add("input.bam", "bam", bam_locations)
    add("input.bai", "bai", index_locations)
    add("input.peaks", "bed", peak_locations)
    add("input.genome", "genome_build", {"run": genome if confirmed else ""})
    for artifact_id, key, kind in (
        ("input.fragments", "fragments", "text"),
        ("input.fastq", "fastq_r1", "text"),
        ("input.bedpe", "bedpe", "text"),
        ("input.cram", "cram", "text"),
    ):
        if any(artifact_id in (step.get("inputs") or []) for step in enriched):
            add(artifact_id, kind, {"run": str(paths.get(key) or "")})
    ops = genetic_operations(request)
    motif_selected = any(step.get("step_id") == "motif" for step in enriched)
    forced = []
    if motif_selected:
        forced.append(("input.motif_reference", ("motif_reference", "motif_db", "motif_database"), "text", "motif"))
    if ops & {"ldsc", "finemapping"}:
        forced.append(("input.sumstats", ("sumstats",), "table", "genetic"))
        forced.append(("input.ld_reference", ("ld_reference", "ldsc_ref"), "reference_bundle", "genetic"))
    if "gchromvar" in ops:
        forced.append(("input.annotation", ("annotation",), "bed", "genetic"))
        forced.append(("input.footprint_dir", ("footprint_dir",), "directory", "genetic"))
        if "finemapping" not in ops:
            forced.append(("input.pip_bed", ("pip_bed",), "bed", "genetic"))
    for artifact_id, keys, kind, step_id in forced:
        for step in enriched:
            if step.get("step_id") == step_id and artifact_id not in (step.get("inputs") or []):
                step.setdefault("inputs", []).append(artifact_id)
        add(artifact_id, kind, {"run": _first_path(paths, request, keys)}, "external_reference")
    chip = str(paths.get("chip") or paths.get("chip_bed") or request.get("chip") or "")
    if chip:
        for step in enriched:
            if step.get("step_id") == "evaluate" and "input.chip" not in (step.get("inputs") or []):
                step.setdefault("inputs", []).append("input.chip")
        add("input.chip", "bed", {"run": chip}, "external_reference")
    return created


def build_workflow_contract(steps: list[dict[str, Any]], request: dict[str, Any], decision: dict[str, Any] | None = None) -> dict[str, Any]:
    """One plan both executors read. Neither executor recomputes this graph."""
    decision = decision or {}
    artifacts: list[dict[str, Any]] = []
    enriched: list[dict[str, Any]] = []
    prep_steps = _prep_steps(request) if any(step.get("step_id") == "prep_chain" for step in steps) else []
    prep_specs = _prep_output_specs(prep_steps)
    prep_ids = {item[0] for item in prep_specs}
    declared_paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    genome = str(request.get("genome") or "").strip()
    confirmed = str(request.get("genome_status") or "") == "confirmed" and bool(genome)
    ops = genetic_operations(request)
    for step in steps:
        produced: list[str] = []
        if step.get("step_id") == "prep_chain":
            output_specs = prep_specs
        elif step.get("step_id") == "genetic":
            output_specs = _genetic_output_specs(ops)
        else:
            one = _STEP_OUTPUTS.get(str(step.get("step_id") or ""))
            output_specs = [one] if one else []
        for artifact_id, kind, verification in output_specs:
            artifacts.append({
                "artifact_id": artifact_id,
                "artifact_type": kind,
                "type": kind,
                "format": kind,
                "producer": step["step_id"],
                "producer_step_id": step["step_id"],
                "source_type": "step_output",
                "consumers": [],
                "status": "MISSING",
                "validation_status": "MISSING",
                "required": True,
                "genome_build": genome if confirmed else "",
                "unit_id": "run",
                "scope": "task",
                "verification": verification,
                "provenance": "step_output",
                "sub_operation": next((name for name, spec in _GENETIC_OUTPUTS.items() if spec[0] == artifact_id), ""),
                "program_output": next((spec[3] for spec in _GENETIC_OUTPUTS.values() if spec[0] == artifact_id), ""),
            })
            produced.append(artifact_id)
        consumes: list[str] = []
        if step.get("step_id") == "caller":
            if "prep.bam" in prep_ids:
                consumes.append("prep.bam")
            else:
                consumes.extend(["input.bam", "input.bai"])
            if "prep.peaks" in prep_ids:
                consumes.append("prep.peaks")
            else:
                consumes.append("input.peaks")
            consumes.append("input.genome")
        elif step.get("step_id") == "prep_chain":
            if declared_paths.get("bam"):
                consumes.extend(["input.bam", "input.bai"])
            elif declared_paths.get("cram"):
                consumes.append("input.cram")
            elif declared_paths.get("fragments"):
                consumes.append("input.fragments")
            elif declared_paths.get("fastq_r1"):
                consumes.append("input.fastq")
            elif declared_paths.get("bedpe"):
                consumes.append("input.bedpe")
            consumes.append("input.genome")
            if declared_paths.get("peaks"):
                consumes.append("input.peaks")
        elif step.get("needs_genome"):
            consumes.append("input.genome")
        if step.get("step_id") in {"motif", "evaluate", "figures"}:
            consumes.append("caller.footprints")
        if step.get("step_id") == "genetic":
            motif_selected = any(item.get("step_id") == "motif" for item in steps)
            for sub in _genetic_suboperations(ops, motif_selected=motif_selected):
                for artifact_id in sub["inputs"]:
                    if artifact_id.startswith("genetic."):
                        continue
                    if artifact_id not in consumes:
                        consumes.append(artifact_id)
        for extra in step.get("declared_reference_inputs") or []:
            if extra not in consumes:
                consumes.append(extra)
        enriched.append({
            "step_id": step.get("step_id"),
            "order": step.get("order"),
            "depends_on": list(step.get("depends_on") or []),
            "top_level": step.get("top_level", True),
            "parent_step_id": step.get("parent_step_id"),
            "needs_genome": bool(step.get("needs_genome")),
            "condition": "selected_by_request",
            "inputs": consumes,
            "outputs": produced,
            "executor": decision.get("selected_path"),
            "failure_policy": "isolate_unit" if step.get("parallel_across_units") else "stop_following",
            "optional": step.get("step_id") == "figures",
            "retry_allowed": step.get("retry_allowed", True),
            "sub_operations": _genetic_suboperations(ops, motif_selected=any(item.get("step_id") == "motif" for item in steps)) if step.get("step_id") == "genetic" else [],
        })
    for artifact in artifacts:
        artifact["consumers"] = [
            item["step_id"] for item in enriched if artifact["artifact_id"] in item["inputs"]
        ]
    artifacts.extend(_task_input_artifacts(request, enriched))
    if any(step.get("step_id") == "evaluate" for step in enriched):
        artifacts.append({
            "artifact_id": "evaluate.mpbs",
            "artifact_type": "bed",
            "type": "bed",
            "producer": "evaluate",
            "producer_step_id": "evaluate",
            "source_type": "step_output",
            "required": False,
            "status": "MISSING",
            "consumers": [],
            "format": "bed",
            "verification": "optional MPBS bed produced inside evaluate",
        })
    for artifact in artifacts:
        artifact["consumer_step_ids"] = list(artifact.get("consumers") or [])
    return {
        "schema": WORKFLOW_SCHEMA,
        "frozen": False,
        "goal": request.get("goal"),
        "execution": decision.get("selected_path"),
        "steps": enriched,
        "artifacts": artifacts,
        "failure_policy": {
            "missing_input": "BLOCKED",
            "optional_without_input": "SKIPPED",
            "unit_local_failure": "continue_other_units",
            "unknown_side_effect": "reconcile_no_resubmit",
        },
        "remote_completion": "a Slurm job finishes its own steps; it does not wait for a local daemon to write the report",
    }


def phase_order(plan: dict[str, Any] | None) -> list[str] | None:
    """Top-level step ids from a frozen or drafted workflow contract."""
    workflow = plan.get("workflow") if isinstance(plan, dict) else None
    if not isinstance(workflow, dict) or workflow.get("schema") != WORKFLOW_SCHEMA:
        return None
    steps = workflow.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    return [
        str(step.get("step_id"))
        for step in steps
        if step.get("top_level", True) and step.get("step_id") not in {None, "evaluate.mpbs"}
    ]


def execution_phases(plan: dict[str, Any] | None) -> list[str] | None:
    """Phase order an executor must follow when a workflow contract is present."""
    return phase_order(plan)


def artifact_gate(workflow: dict[str, Any], ready: set[str] | list[str]) -> dict[str, Any]:
    """Block a step whose required artifact is not READY. Optional steps are skipped."""
    ready_ids = set(ready or [])
    blocked = []
    skipped = []
    for step in workflow.get("steps") or []:
        if not step.get("top_level", True):
            continue
        missing = [item for item in step.get("inputs") or [] if item not in ready_ids]
        if not missing:
            continue
        if step.get("optional"):
            skipped.append({
                "step_id": step.get("step_id"),
                "status": "SKIPPED",
                "reason": "optional step has no ready input",
                "missing": missing,
            })
        else:
            blocked.append({
                "step_id": step.get("step_id"),
                "status": "BLOCKED",
                "missing": missing,
            })
    return {"blocked": blocked, "skipped": skipped}


def _artifact_file(manager, task_id: str, artifact_id: str, unit_id: str | None) -> Path:
    unit = unit_id or "run"
    name = str(artifact_id).replace("/", "_") + "__" + unit + ".json"
    return _root(manager, task_id) / "lifecycle" / "artifacts" / name


def list_artifacts(task_id: str, *, manager=None) -> list[dict[str, Any]]:
    manager = _manager(manager)
    directory = _root(manager, _task_id(task_id)) / "lifecycle" / "artifacts"
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        body = _read(manager, path)
        if body:
            rows.append(body)
    return rows


def _output_spec(plan: dict[str, Any], step_id: str) -> dict[str, Any] | None:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    for artifact in workflow.get("artifacts") or []:
        if isinstance(artifact, dict) and artifact.get("producer") == step_id:
            return artifact
    return None


def _workflow_step(plan: dict[str, Any], step_id: str) -> dict[str, Any] | None:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    for step in workflow.get("steps") or []:
        if isinstance(step, dict) and step.get("step_id") == step_id:
            return step
    return None


def _declared_input_paths(plan: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    for item in workflow.get("artifacts") or []:
        if not isinstance(item, dict) or item.get("source_type") not in {"task_input", "external_reference"}:
            continue
        if item.get("physical_location"):
            found.add(str(item["physical_location"]))
        locations = item.get("locations") if isinstance(item.get("locations"), dict) else {}
        found.update(str(value) for value in locations.values() if value)
    return found


def publish_step_artifact(manager, task_id: str, plan: dict[str, Any], attempt: dict[str, Any], unit_id: str | None, path: str | None, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify one declared output and store that status. Remote READY is not copied."""
    from .workflow_gate import accept_step_output

    spec = spec or _output_spec(plan, str(attempt.get("step_id") or ""))
    if not spec:
        return {"status": "MISSING", "reason": "step has no declared output"}
    if path and path in _declared_input_paths(plan):
        view = {
            "artifact_id": spec.get("artifact_id"),
            "status": "INVALID",
            "reason": "external input cannot impersonate a step output",
            "path": path,
            "physical_location": path,
        }
        _write(manager, _artifact_file(manager, task_id, str(spec.get("artifact_id")), unit_id), view)
        return view
    provenance = {
        "task_id": task_id,
        "plan_revision": attempt.get("plan_revision"),
        "step_id": attempt.get("step_id"),
        "unit_id": unit_id or "run",
        "attempt_id": attempt.get("attempt_id"),
        "operation_key": attempt.get("operation_key"),
    }
    view = accept_step_output(spec, path, provenance)
    if spec.get("sub_operation"):
        view["sub_operation"] = spec.get("sub_operation")
    view["path"] = path
    view["physical_location"] = path
    if view.get("status") == "READY":
        view["validation_status"] = "READY"
        view["validation_evidence"] = view.get("reason") or "format and provenance checked"
    _write(manager, _artifact_file(manager, task_id, str(spec.get("artifact_id")), unit_id), view)
    return view


def input_artifact_decision(plan: dict[str, Any], step_id: str, unit_id: str | None, *, manager=None, task_id: str | None = None) -> dict[str, Any]:
    """READY artifacts for this unit may be consumed. Anything else blocks or skips."""
    from .workflow_gate import verify_artifact

    step = _workflow_step(plan, step_id)
    if not step or not step.get("top_level", True):
        return {"action": "RUN", "submit": True}
    from .workflow_gate import assess_declared_inputs

    external = assess_declared_inputs(plan, step_id, unit_id)
    if external.get("action") != "RUN":
        return external
    producers = {
        str(item.get("step_id"))
        for item in (plan.get("steps") or [])
        if isinstance(item, dict) and item.get("top_level", True)
    }
    specs = {
        str(item.get("artifact_id")): item
        for item in (plan.get("workflow") or {}).get("artifacts") or []
        if isinstance(item, dict)
    }
    manager = _manager(manager) if task_id else None
    unit = unit_id or "run"
    recorded = list_artifacts(task_id, manager=manager) if task_id and manager is not None else []
    for artifact_id in step.get("inputs") or []:
        spec = specs.get(artifact_id)
        producer = str((spec or {}).get("producer") or "")
        if spec is None or producer not in producers:
            continue
        rows = [
            row for row in recorded
            if row.get("artifact_id") == artifact_id and (row.get("unit_id") or "run") in {unit, "run"}
        ]
        own = [row for row in rows if (row.get("unit_id") or "run") == unit]
        row = (own or rows)[-1] if rows else None
        if row and (row.get("unit_id") or "run") not in {unit, "run"}:
            row = None
        state = "MISSING"
        if row:
            state = str(row.get("status") or "MISSING")
            if row.get("path"):
                spec = next(
                    (item for item in (plan.get("workflow") or {}).get("artifacts") or [] if item.get("artifact_id") == artifact_id),
                    {"artifact_id": artifact_id, "type": row.get("type")},
                )
                state = verify_artifact(
                    spec,
                    row.get("path"),
                    row,
                    {
                        "task_id": plan.get("task_id"),
                        "step_id": spec.get("producer"),
                        "attempt_id": row.get("attempt_id"),
                        "plan_revision": row.get("plan_revision"),
                        "unit_id": row.get("unit_id"),
                        "operation_key": row.get("operation_key"),
                    },
                )["status"]
        if state == "READY":
            continue
        if step.get("optional"):
            return {"action": "SKIPPED", "submit": False, "reason": "optional step input is not ready", "artifact": artifact_id}
        if state == "UNKNOWN":
            return {"action": "UNKNOWN", "submit": False, "reason": "input artifact is unknown", "artifact": artifact_id}
        reason = "input artifact is invalid" if state == "INVALID" else "input artifact is missing"
        from .workflow_gate import _unready_artifact_ask

        producer = str((spec or {}).get("producer") or "")
        return {
            "action": "BLOCKED",
            "submit": False,
            "reason": reason,
            "artifact": artifact_id,
            "artifact_status": state,
            "needs_confirmation": True,
            "ask": _unready_artifact_ask(artifact_id, producer, state),
        }
    return {"action": "RUN", "submit": True}


def allow_genetic_suboperation(plan: dict[str, Any], operation: str, unit_id: str | None = None) -> dict[str, Any]:
    """Block one genetic sub-operation unless the frozen contract allows it."""
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    step = next((item for item in workflow.get("steps") or [] if isinstance(item, dict) and item.get("step_id") == "genetic"), None)
    rows = {
        str(item.get("id")): item
        for item in (step or {}).get("sub_operations") or []
        if isinstance(item, dict) and item.get("id")
    }
    if operation not in rows:
        return {
            "ok": False,
            "action": "BLOCKED",
            "submit": False,
            "reason": "sub-operation is not in the frozen plan",
            "operation": operation,
        }
    decision = input_artifact_decision(plan, "genetic", unit_id, task_id=str(plan.get("task_id") or "") or None)
    if decision.get("action") != "RUN":
        return {"ok": False, "operation": operation, **decision}
    locations = dict(decision.get("locations") or {})
    for artifact_id in rows[operation].get("inputs") or []:
        if not str(artifact_id).startswith("genetic."):
            continue
        ready = _ready_step_output(plan, str(artifact_id), unit_id)
        if not ready:
            return {
                "ok": False,
                "action": "BLOCKED",
                "submit": False,
                "operation": operation,
                "artifact": artifact_id,
                "reason": "sub-operation input is not ready",
            }
        locations[str(artifact_id)] = ready
    return {"ok": True, "action": "RUN", "submit": True, "operation": operation, "locations": locations}


def _ready_step_output(plan: dict[str, Any], artifact_id: str, unit_id: str | None) -> str:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    for item in workflow.get("artifacts") or []:
        if isinstance(item, dict) and item.get("artifact_id") == artifact_id and item.get("status") == "READY" and item.get("physical_location"):
            location = str(item["physical_location"])
            if _artifact_location_present(location):
                return location
    task_id = str(plan.get("task_id") or "")
    if not task_id:
        return ""
    unit = unit_id or "run"
    try:
        recorded = list_artifacts(task_id)
    except Exception:
        recorded = []
    for row in recorded:
        if row.get("artifact_id") != artifact_id or str(row.get("status") or "") != "READY":
            continue
        if (row.get("unit_id") or "run") not in {unit, "run"}:
            continue
        location = str(row.get("physical_location") or row.get("path") or "")
        if location and _artifact_location_present(location) and _stored_output_still_ready(plan, artifact_id, row, location):
            return location
    return ""


def _artifact_location_present(location: str) -> bool:
    """True when the artifact file is on this disk or on the bound SSH host."""
    if location and Path(location).is_file():
        return True
    from .workflow_gate import _bound_ssh_executor, _remote_classify

    executor = _bound_ssh_executor()
    if executor is None or not location:
        return False
    status, _detail = _remote_classify(executor, location)
    return status == "FILE"


_DOWNSTREAM_ARGV = {
    "ldsc": {"footprint_bed": "footprint", "sumstats": "input.sumstats", "ldsc_ref_root": "input.ld_reference"},
    "finemapping": {"sumstats": "input.sumstats", "ld_reference_template": "input.ld_reference"},
    "gchromvar": {"peaks": "input.annotation", "pip_bed": "pip", "footprint_dir": "input.footprint_dir"},
    "motif": {"footprint_bed": "caller.footprints"},
    "motif_import": {"footprint_bed": "caller.footprints"},
    "evaluate": {"footprint_bed": "motif.scored_bed"},
    "mpbs_peak": {"footprint_bed": "caller.footprints"},
    "annotation": {"footprint_bed": "caller.footprints"},
}


def caller_output_mapping(plan: dict[str, Any], *, outdir: str = "", executor: str | None = None) -> dict[str, Any]:
    """Map the caller program's footprints.bed onto caller.footprints.

    The filename is the program's physical contract. The directory is the bound
    artifact location for this executor, or the attempt outdir when nothing is
    bound yet. This function does not look for another BED.
    """
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    spec = next(
        (item for item in workflow.get("artifacts") or [] if isinstance(item, dict) and item.get("artifact_id") == "caller.footprints"),
        None,
    )
    if spec is None:
        return {"ok": False, "artifact_id": "caller.footprints", "reason": "caller.footprints is not in the frozen contract"}
    selected = executor or str((plan.get("decision") or {}).get("selected_path") or "local")
    locations = spec.get("locations") if isinstance(spec.get("locations"), dict) else {}
    bound = str(locations.get(selected) or "")
    if bound:
        path = bound
    elif outdir:
        path = str(Path(outdir) / "footprints.bed")
    else:
        return {"ok": False, "artifact_id": "caller.footprints", "reason": "caller output location is not bound"}
    if Path(path).name != "footprints.bed":
        return {"ok": False, "artifact_id": "caller.footprints", "reason": "caller adapter only accepts footprints.bed", "path": path}
    return {"ok": True, "artifact_id": "caller.footprints", "path": path, "outdir": str(Path(path).parent), "executor": selected}


def consume_registered_artifact(plan: dict[str, Any], artifact_id: str, *, unit_id: str | None = None, manager=None) -> dict[str, Any]:
    """A downstream consumer may use one path only after that artifact is READY."""
    location = (
        _ready_step_output_with_manager(plan, artifact_id, unit_id, manager)
        if manager is not None
        else _ready_step_output(plan, artifact_id, unit_id)
    )
    if not location:
        return {
            "ok": False,
            "executes": False,
            "submit": False,
            "lifecycle": "BLOCKED",
            "error": f"{artifact_id} is not ready",
            "artifact": artifact_id,
            "artifact_status": "MISSING",
        }
    return {"ok": True, "path": location, "artifact": artifact_id}


def resolve_qc_input(
    plan: dict[str, Any] | None,
    run_dir: str,
    footprint_bed: str | None = None,
    *,
    unit_id: str | None = None,
) -> dict[str, Any]:
    """The one BED this QC call may read.

    A bound plan contributes only its READY caller.footprints. An unbound call
    contributes the file it named, or footprints.bed in the directory it named.
    Nothing is searched above or beside that directory.
    """
    if isinstance(plan, dict) and isinstance(plan.get("workflow"), dict):
        ready = consume_registered_artifact(plan, "caller.footprints", unit_id=unit_id)
        if not ready.get("ok"):
            return ready
        path = str(ready["path"])
        if footprint_bed and str(Path(footprint_bed)) != path:
            return {
                "ok": False,
                "executes": False,
                "submit": False,
                "lifecycle": "BLOCKED",
                "error": "task-bound QC cannot replace the ready artifact with another file",
                "artifact": "caller.footprints",
                "path": str(footprint_bed),
            }
        return {"ok": True, "path": path, "source": "artifact", "artifact": "caller.footprints", "task_bound": True}
    named = str(footprint_bed or "").strip()
    if named:
        return {"ok": True, "path": named, "source": "explicit_file", "task_bound": False}
    if not str(run_dir or "").strip():
        return {"ok": False, "executes": False, "error": "pass a footprint file or a directory"}
    return {
        "ok": True,
        "path": str(Path(run_dir) / "footprints.bed"),
        "source": "bounded_directory",
        "task_bound": False,
    }


def qc_executor_stage(authorized: str, token: str) -> dict[str, Any]:
    """Shell that copies one BED into a new directory. The executor runs it.

    The command names that file twice: once as the source and once as
    ``footprints.bed`` in the new directory. It does not list or copy the parent.
    """
    if not re.fullmatch(r"[A-Za-z0-9]{8,32}", str(token or "")):
        return {"ok": False, "executes": False, "error": "qc stage token is not valid"}
    source = str(authorized)
    directory = str(Path(source).parent / f".yeti-qc-{token}")
    bed = str(Path(directory) / "footprints.bed")
    command = " && ".join((
        f"rm -rf {shlex.quote(directory)}",
        f"mkdir -p {shlex.quote(directory)}",
        f"cp {shlex.quote(source)} {shlex.quote(bed)}",
        f"test -s {shlex.quote(bed)}",
    ))
    return {
        "ok": True,
        "directory": directory,
        "bed": bed,
        "source": source,
        "command": command,
    }


def qc_read_arguments(kind: str, staged_bed: str, staged_dir: str) -> str:
    """Flags that point QC at the staged file, not at the directory it came from."""
    outdir = shlex.quote(staged_dir)
    bed = shlex.quote(staged_bed)
    if kind == "analyze":
        return f"--outdir {outdir} --footprints {bed}"
    if kind == "check":
        return f"--outdir {outdir} --bed {bed}"
    return ""


def apply_qc_stage(executor: Any, authorized: str, *, token: str, timeout: int = 60) -> dict[str, Any]:
    """Ask the current executor to create the isolated QC directory."""
    planned = qc_executor_stage(authorized, token)
    if not planned.get("ok"):
        return planned
    result = executor.run(planned["command"], timeout=timeout)
    ok = bool(result.get("ok")) if isinstance(result, dict) else bool(getattr(result, "ok", False))
    if not ok:
        detail = result.get("stderr") or result.get("stdout") if isinstance(result, dict) else (
            getattr(result, "stderr", "") or getattr(result, "stdout", "")
        )
        return {
            "ok": False,
            "executes": False,
            "error": "authorized footprint was not staged",
            "detail": str(detail or ""),
            "command": planned["command"],
            "input_path": authorized,
        }
    return planned


def isolate_qc_directory(bed_path: str, staging_root: str) -> str:
    """A directory whose only file is the authorized footprints.bed."""
    import shutil

    source = Path(bed_path)
    dest = Path(staging_root)
    dest.mkdir(parents=True, exist_ok=True)
    for child in dest.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
    shutil.copyfile(source, dest / "footprints.bed")
    return str(dest)


def consensus_inputs_from_contract(plan: dict[str, Any], runs: list[dict[str, Any]] | None, *, unit_id: str | None = None) -> dict[str, Any] | None:
    """Formal consensus names READY artifact paths. A run directory is not an identity."""
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    ready = {
        _ready_step_output(plan, str(item.get("artifact_id")), unit_id)
        for item in workflow.get("artifacts") or []
        if isinstance(item, dict) and item.get("artifact_id")
    }
    ready.discard("")
    for item in runs or []:
        if not isinstance(item, dict):
            continue
        if item.get("run_dir") and not item.get("footprint_bed"):
            return {
                "ok": False,
                "executes": False,
                "submit": False,
                "lifecycle": "BLOCKED",
                "error": "formal consensus does not infer footprints.bed from a run directory",
            }
        bed = str(item.get("footprint_bed") or "")
        if bed and bed not in ready:
            return {
                "ok": False,
                "executes": False,
                "submit": False,
                "lifecycle": "BLOCKED",
                "error": "footprint is not a ready artifact",
                "path": bed,
            }
    return None


def resolve_downstream_contract(plan: dict[str, Any], stage: str, *, manager=None, unit_id: str | None = None, expected_revision: Any = None, planned_outputs: dict[str, str] | None = None) -> dict[str, Any]:
    """Formal downstream argv comes only from this plan revision. Missing inputs block."""
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if not plan.get("frozen") or workflow.get("schema") != WORKFLOW_SCHEMA:
        return {"ok": False, "action": "BLOCKED", "executes": False, "submit": False, "reason": "frozen artifact contract is required", "stage": stage}
    revision = plan.get("plan_revision")
    if expected_revision not in (None, "") and str(expected_revision) != str(revision):
        return {"ok": False, "action": "BLOCKED", "executes": False, "submit": False, "reason": "plan revision does not match the artifact contract", "stage": stage}
    if stage in {"ldsc", "finemapping", "gchromvar"}:
        rows = _genetic_rows(workflow)
        if rows and not any(item.get("id") == stage for item in rows):
            return {"ok": True, "skipped": True, "action": "SKIPPED", "executes": False, "submit": False, "stage": stage, "argv": {}, "required_args": []}
    mapping = _DOWNSTREAM_ARGV.get(stage)
    if mapping is None:
        return {"ok": False, "action": "BLOCKED", "executes": False, "submit": False, "reason": "stage is not declared on the artifact contract", "stage": stage}
    specs = {
        str(item.get("artifact_id")): item
        for item in workflow.get("artifacts") or []
        if isinstance(item, dict)
    }
    sub = next((item for item in _genetic_rows(workflow) if item.get("id") == stage), None)
    resolved_args: list[tuple[str, str]] = []
    for argument, artifact_id in mapping.items():
        chosen = artifact_id
        if artifact_id == "footprint":
            chosen = next((item for item in (sub or {}).get("inputs") or [] if item in {"motif.scored_bed", "caller.footprints"}), "caller.footprints")
        elif artifact_id == "pip":
            chosen = next((item for item in (sub or {}).get("inputs") or [] if item in {"genetic.pip_bed", "input.pip_bed"}), "input.pip_bed")
        if chosen not in specs:
            return {"ok": False, "action": "BLOCKED", "executes": False, "submit": False, "reason": "downstream planning cannot declare an artifact", "artifact": chosen, "stage": stage}
        resolved_args.append((argument, chosen))
    argv: dict[str, str] = {}
    for argument, chosen in resolved_args:
        spec = specs[chosen]
        if spec.get("source_type") in {"task_input", "external_reference"}:
            from .workflow_gate import validate_task_input

            view = validate_task_input(spec, unit_id)
            if view.get("status") != "READY":
                from .workflow_gate import _unready_artifact_ask

                return {
                    "ok": False,
                    "action": "BLOCKED",
                    "executes": False,
                    "submit": False,
                    "reason": view.get("reason") or "input artifact is not ready",
                    "artifact": chosen,
                    "artifact_status": view.get("status"),
                    "stage": stage,
                    "needs_confirmation": True,
                    "ask": _unready_artifact_ask(chosen, str(spec.get("producer") or ""), str(view.get("status") or "MISSING")),
                }
            argv[argument] = str(view.get("physical_location") or "")
            continue
        location = _ready_step_output(plan, chosen, unit_id) if manager is None else _ready_step_output_with_manager(plan, chosen, unit_id, manager)
        if not location:
            from .workflow_gate import _unready_artifact_ask

            return {
                "ok": False,
                "action": "BLOCKED",
                "executes": False,
                "submit": False,
                "reason": "input artifact is not ready",
                "artifact": chosen,
                "artifact_status": "MISSING",
                "stage": stage,
                "needs_confirmation": True,
                "ask": _unready_artifact_ask(chosen, str(spec.get("producer") or ""), "MISSING"),
            }
        argv[argument] = location
    return {
        "ok": True,
        "action": "RUN",
        "executes": False,
        "submit": True,
        "stage": stage,
        "plan_revision": revision,
        "argv": argv,
        "required_args": list(mapping),
    }


def _genetic_rows(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    for step in workflow.get("steps") or []:
        if isinstance(step, dict) and step.get("step_id") == "genetic":
            return [item for item in step.get("sub_operations") or [] if isinstance(item, dict)]
    return []


def _ready_step_output_with_manager(plan: dict[str, Any], artifact_id: str, unit_id: str | None, manager) -> str:
    task_id = str(plan.get("task_id") or "")
    unit = unit_id or "run"
    if task_id and manager is not None:
        for row in list_artifacts(task_id, manager=manager):
            if row.get("artifact_id") != artifact_id or str(row.get("status") or "") != "READY":
                continue
            if (row.get("unit_id") or "run") not in {unit, "run"}:
                continue
            location = str(row.get("physical_location") or row.get("path") or "")
            if location and _artifact_location_present(location) and _stored_output_still_ready(plan, artifact_id, row, location):
                return location
    return _ready_step_output(plan, artifact_id, unit_id)


def _stored_output_still_ready(plan: dict[str, Any], artifact_id: str, row: dict[str, Any], location: str) -> bool:
    """A stored READY flag is consumed only when the file and provenance still match."""
    from .workflow_gate import verify_artifact

    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    spec = next(
        (item for item in workflow.get("artifacts") or [] if isinstance(item, dict) and item.get("artifact_id") == artifact_id),
        {"artifact_id": artifact_id, "type": row.get("type") or "bed"},
    )
    expected = {
        "task_id": plan.get("task_id") or row.get("task_id"),
        "plan_revision": plan.get("plan_revision"),
        "step_id": spec.get("producer") or row.get("step_id"),
        "unit_id": row.get("unit_id"),
        "attempt_id": row.get("attempt_id"),
        "operation_key": row.get("operation_key"),
    }
    return verify_artifact(spec, location, row, expected).get("status") == "READY"


def _depends_cycle(steps: list[dict[str, Any]]) -> list[str]:
    graph = {step["step_id"]: list(step.get("depends_on") or []) for step in steps}
    seen: set[str] = set()
    stack: set[str] = set()

    def walk(name: str) -> bool:
        if name in stack:
            return True
        if name in seen:
            return False
        stack.add(name)
        for parent in graph.get(name, []):
            if walk(parent):
                return True
        stack.remove(name)
        seen.add(name)
        return False

    return [name for name in graph if walk(name)]


def _critical_path(steps: list[dict[str, Any]], units: list[dict[str, Any]], parallel: bool) -> dict[str, Any]:
    shared = [step for step in steps if step.get("top_level") and step["step_id"] not in _UNIT_LOCAL]
    local = [step for step in steps if step.get("top_level") and step["step_id"] in _UNIT_LOCAL]
    internal = [step for step in steps if not step.get("top_level") and not step.get("time", {}).get("included_in")]

    def hours(step: dict[str, Any], field: str) -> float:
        if step.get("time", {}).get("included_in"):
            return 0.0
        return float(step.get("time", {}).get(field) or 0.0)

    def total(field: str) -> float:
        shared_sum = sum(hours(step, field) for step in shared)
        internal_sum = sum(hours(step, field) for step in internal)
        per_unit = sum(hours(step, field) for step in local)
        if not local:
            unit_part = 0.0
        elif parallel and len(units) > 1:
            unit_part = per_unit
        else:
            unit_part = per_unit * len(units)
        return round(shared_sum + internal_sum + unit_part, 4)

    return {
        "optimistic_hours": total("optimistic_hours"),
        "likely_hours": total("likely_hours"),
        "conservative_hours": total("conservative_hours"),
        "parallel_units": bool(parallel and len(units) > 1 and local),
        "unit_count": len(units),
        "method": "critical path; parallel unit-local steps contribute once, not once per unit",
    }


def _check(name: str, status: str, method: str, detail: str, *, side_effect: bool = False) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "method": method,
        "detail": detail,
        "side_effect": side_effect,
        "evidence": detail,
    }


def _path_status(checks: list[dict[str, Any]]) -> str:
    statuses = {item["status"] for item in checks}
    if "BLOCKED" in statuses:
        return "BLOCKED"
    critical = [item for item in checks if item["name"] in {"genome", "inputs", "executor"}]
    if any(item["status"] == "NOT_TESTED" for item in critical):
        return "NOT_TESTED"
    if "NOT_TESTED" in statuses or "PASS_WITH_LIMITATIONS" in statuses:
        return "PASS_WITH_LIMITATIONS"
    if statuses <= {"PASS"}:
        return "PASS"
    return "NOT_TESTED"


def _candidate(request: dict[str, Any], name: str, capabilities: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    needs_genome = any(step.get("needs_genome") for step in steps)
    checks: list[dict[str, Any]] = []
    if needs_genome:
        if _genome_resolved(request):
            checks.append(_check("genome", "PASS", "confirmed genome field", str(request.get("genome"))))
        elif request.get("genome"):
            checks.append(_check("genome", "BLOCKED", "genome present but not confirmed", "unresolved genome"))
        else:
            checks.append(_check("genome", "BLOCKED", "required genome missing", "genome was not assumed"))
    else:
        checks.append(_check("genome", "PASS", "no genome-dependent step", "not required"))
    paths = request.get("paths") if isinstance(request.get("paths"), dict) else {}
    files = capabilities.get("files") if isinstance(capabilities.get("files"), dict) else {}
    if paths:
        missing = [path for path in paths.values() if files.get(path) == "missing"]
        unchecked = [path for path in paths.values() if path not in files]
        if missing:
            checks.append(_check("inputs", "BLOCKED", "declared file check", "missing " + ", ".join(map(str, missing))))
        elif unchecked:
            checks.append(_check("inputs", "NOT_TESTED", "file check not run", "paths were not probed"))
        else:
            checks.append(_check("inputs", "PASS", "declared file check", "readable"))
    else:
        checks.append(_check("inputs", "PASS_WITH_LIMITATIONS", "no input paths declared", "nothing to read"))
    available = bool(capabilities.get(name))
    checks.append(_check(
        "executor",
        "PASS" if available else "BLOCKED",
        "capability flag",
        "available" if available else f"{name} is not available",
    ))
    if capabilities.get("software_probed") is True:
        checks.append(_check("software", "PASS", "probe supplied by caller", "probed"))
    else:
        checks.append(_check("software", "NOT_TESTED", "no software probe in this process", "real caller and images were not run"))
    dry = capabilities.get("dry_run")
    if dry == "pass":
        checks.append(_check("dry_run", "PASS", "caller-supplied dry run", "pass"))
    elif dry == "fail":
        checks.append(_check("dry_run", "BLOCKED", "caller-supplied dry run", "fail"))
    else:
        checks.append(_check("dry_run", "NOT_TESTED", "dry run not executed", "not a substitute for a real run"))
    if capabilities.get("workdir_writable") is False:
        checks.append(_check("workdir", "BLOCKED", "workdir flag", "not writable"))
    elif capabilities.get("workdir_writable") is True:
        checks.append(_check("workdir", "PASS", "workdir flag", "writable"))
    else:
        checks.append(_check("workdir", "NOT_TESTED", "workdir not checked", "not checked"))
    status = _path_status(checks)
    queue = None
    if name == "slurm":
        queue = {
            "optimistic_hours": _QUEUE_HOURS[0],
            "likely_hours": _QUEUE_HOURS[1],
            "conservative_hours": _QUEUE_HOURS[2],
            "kind": "ESTIMATED",
            "confidence": "low",
            "basis": "queue wait is not in the caller runtime model",
        }
    return {
        "path_id": name,
        "executor": name,
        "scheduler": "slurm" if name == "slurm" else "none",
        "status": status,
        "checks": checks,
        "queue_wait": queue,
        "side_effect": False,
    }


def _apply_times(steps: list[dict[str, Any]], request: dict[str, Any]) -> None:
    calibrated = _caller_hours(request)
    for step in steps:
        step["time"] = _experience(step["step_id"])
        if step["step_id"] == "caller" and calibrated:
            step["time"] = dict(calibrated)
        if step["step_id"] == "motif" and calibrated and calibrated.get("covers") == "caller_and_motif":
            step["time"] = {
                **_experience("motif"),
                "likely_hours": 0.0,
                "optimistic_hours": 0.0,
                "conservative_hours": 0.0,
                "runtime_hours": 0.0,
                "included_in": "caller",
                "basis": "historical caller row already includes motif; not added again",
            }


def _select_path(candidates: list[dict[str, Any]], request: dict[str, Any], critical: dict[str, Any]) -> dict[str, Any]:
    wanted = str(request.get("execution") or "").strip().lower()
    ranked = {"PASS": 0, "PASS_WITH_LIMITATIONS": 1, "NOT_TESTED": 2, "BLOCKED": 3}
    usable = [item for item in candidates if item["status"] != "BLOCKED"]
    if wanted in {"local", "slurm"}:
        usable = [item for item in usable if item["path_id"] == wanted]
        excluded = [item for item in candidates if item["path_id"] != wanted]
    else:
        excluded = [item for item in candidates if item["status"] == "BLOCKED"]
    usable.sort(key=lambda item: (ranked.get(item["status"], 9), critical["likely_hours"]))
    selected = usable[0] if usable else None
    fallback = None
    if selected is not None:
        others = [item for item in candidates if item["path_id"] != selected["path_id"] and item["status"] != "BLOCKED"]
        if others and wanted not in {"local", "slurm"}:
            fallback = others[0]["path_id"]
    reason = "no feasible path"
    if selected is not None and wanted in {"local", "slurm"}:
        reason = f"user required {wanted}"
    elif selected is not None:
        reason = f"highest verified feasible path; ETA is not the only key ({selected['status']})"
    eta = None
    if selected is not None:
        queue = (selected.get("queue_wait") or {}).get("likely_hours") or 0.0
        eta = {
            "runtime_likely_hours": critical["likely_hours"],
            "queue_wait_likely_hours": queue,
            "total_likely_hours": round(critical["likely_hours"] + float(queue), 4),
            "optimistic_hours": round(critical["optimistic_hours"] + float((selected.get("queue_wait") or {}).get("optimistic_hours") or 0.0), 4),
            "conservative_hours": round(critical["conservative_hours"] + float((selected.get("queue_wait") or {}).get("conservative_hours") or 0.0), 4),
            "kind": "critical_path",
        }
    return {
        "selected_path": None if selected is None else selected["path_id"],
        "reason": reason,
        "excluded": [
            {"path_id": item["path_id"], "status": item["status"], "reason": item["status"]}
            for item in excluded
        ],
        "fallback": fallback,
        "fallback_trigger": "only after the selected path is reconciled and a new plan revision is frozen"
        if fallback else None,
        "eta": eta,
    }


def _canonical_request(request: dict[str, Any] | None) -> dict[str, Any]:
    """Store one assay label, one caller id, and one assembly id.

    An unknown genome is not confirmed. A caller that is not a known alias
    keeps the text the user typed.
    """
    from .genome_refs import explicit_genome_build
    from .method_identity import canonical_method_id
    from .registry import normalize_assay

    body = dict(request or {})
    assay = str(body.get("assay") or "").strip()
    if assay:
        body["assay"] = normalize_assay(assay)
    caller = str(body.get("caller") or "").strip()
    if caller:
        body["caller"] = canonical_method_id(caller) or caller
    genome = str(body.get("genome") or "").strip()
    if genome:
        build = explicit_genome_build(genome)
        if build:
            body["genome"] = build
        else:
            body["genome_status"] = "unresolved"
            body["genome_confirmed"] = False
    return body


def build_task_plan(task_id: str, request: dict[str, Any], *, manager=None, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write the next plan revision under an existing task. Does not execute it."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    root = _root(manager, safe)
    if not (root / "task.json").is_file():
        return {"ok": False, "error": "task_not_found", "task_id": safe}
    request = _canonical_request(request)
    capabilities = dict(capabilities or {})
    chosen = select_steps(request)
    steps = chosen["steps"]
    cycles = _depends_cycle(steps)
    units, independent, policy = _units(request)
    if request.get("unit_failure_policy") == "isolate_independent_units" and not independent:
        chosen["excluded"].append({
            "step_id": "unit_policy",
            "reason": "isolate_independent_units ignored because units do not have distinct inputs",
        })
    _apply_times(steps, request)
    critical = _critical_path(steps, units, independent)
    names = []
    if capabilities.get("local"):
        names.append("local")
    if capabilities.get("slurm"):
        names.append("slurm")
    if not names:
        names = ["local"]
        capabilities = {**capabilities, "local": False}
    candidates = [_candidate(request, name, capabilities, steps) for name in names]
    decision = _select_path(candidates, request, critical)
    unresolved = []
    needs_genome = any(step.get("needs_genome") for step in steps)
    if needs_genome and not _genome_resolved(request):
        unresolved.append("genome")
    if needs_genome and _genome_resolved(request):
        from .genome_refs import reference_label_vs_task

        label = request.get("reference_genome_label")
        if label is None:
            try:
                from .config import load_config

                label = load_config().genome
            except Exception:
                label = None
        if reference_label_vs_task(request.get("genome"), None if label is None else str(label))["conflict"]:
            unresolved.append("reference_genome_conflict")
    if not str(request.get("caller") or "").strip() and any(step["step_id"] == "caller" for step in steps):
        unresolved.append("caller")
    validation = validate_plan_body(steps, unresolved, decision, cycles)
    lock = manager.store.lock()
    try:
        index = _read(manager, root / "plans" / "index.json") or {
            "schema_version": SCHEMA_VERSION,
            "task_id": safe,
            "plan_id": _plan_id(safe),
            "revisions": [],
        }
        revision = int(index.get("latest_revision") or 0) + 1
        body = {
            "schema_version": SCHEMA_VERSION,
            "task_id": safe,
            "plan_id": index["plan_id"],
            "plan_revision": revision,
            "created_at": utc_now(),
            "frozen": False,
            "goal": request.get("goal"),
            "fingerprint": _fingerprint(request),
            "input_identity": _input_identity(request, request.get("input_identity")),
            "unresolved": unresolved,
            "steps": steps,
            "excluded_steps": chosen["excluded"],
            "units": units,
            "unit_failure_policy": policy,
            "units_independent": independent,
            "dependencies_cyclic": cycles,
            "candidates": candidates,
            "decision": decision,
            "critical_path": critical,
            "resources": {
                "cpu": None,
                "memory_gb": None,
                "kind": "ESTIMATED",
                "confidence": "low",
                "basis": "no matched memory model was applied",
            },
            "validation": validation,
            "workflow": build_workflow_contract(steps, request, decision),
            "workflow_ref": request.get("session_dir"),
        }
        _write(manager, root / "plans" / f"rev-{revision:04d}.json", body)
        index["latest_revision"] = revision
        index["revisions"] = list(index.get("revisions") or []) + [revision]
        index["task_id"] = safe
        _write(manager, root / "plans" / "index.json", index)
        _write(manager, root / "lifecycle" / "workflow.json", {
            "schema_version": SCHEMA_VERSION,
            "task_id": safe,
            "plan_id": body["plan_id"],
            "plan_revision": revision,
            "workflow_ref": body.get("workflow_ref"),
            "frozen": False,
        })
    finally:
        manager.store.unlock(lock)
    return {"ok": True, "plan": body, "task_id": safe}


def validate_plan_body(steps, unresolved, decision, cycles) -> dict[str, Any]:
    problems = []
    if not steps:
        problems.append("no steps")
    if unresolved:
        problems.append("unresolved:" + ",".join(unresolved))
    if cycles:
        problems.append("cycle")
    if not decision.get("selected_path"):
        problems.append("no feasible path")
    return {"ok": not problems, "problems": problems}


def freeze_plan(task_id: str, *, manager=None, revision: int | None = None) -> dict[str, Any]:
    manager = _manager(manager)
    safe = _task_id(task_id)
    root = _root(manager, safe)
    lock = manager.store.lock()
    try:
        index = _read(manager, root / "plans" / "index.json")
        if not index:
            return {"ok": False, "error": "plan_missing", "task_id": safe}
        chosen = int(revision or index.get("latest_revision") or 0)
        path = root / "plans" / f"rev-{chosen:04d}.json"
        body = _read(manager, path)
        if not body:
            return {"ok": False, "error": "revision_missing", "task_id": safe}
        if not (body.get("validation") or {}).get("ok"):
            return {"ok": False, "error": "plan_blocked", "task_id": safe, "validation": body.get("validation"), "plan": body}
        body["frozen"] = True
        body["frozen_at"] = utc_now()
        if isinstance(body.get("workflow"), dict):
            body["workflow"]["frozen"] = True
            body["workflow"]["plan_revision"] = chosen
        _write(manager, path, body)
        index["frozen_revision"] = chosen
        _write(manager, root / "plans" / "index.json", index)
        workflow = _read(manager, root / "lifecycle" / "workflow.json") or {"schema_version": SCHEMA_VERSION, "task_id": safe}
        workflow["frozen"] = True
        workflow["plan_revision"] = chosen
        _write(manager, root / "lifecycle" / "workflow.json", workflow)
        return {"ok": True, "task_id": safe, "plan": body}
    finally:
        manager.store.unlock(lock)


def load_plan(task_id: str, *, manager=None, revision: int | None = None) -> dict[str, Any]:
    manager = _manager(manager)
    safe = _task_id(task_id)
    root = _root(manager, safe)
    index = _read(manager, root / "plans" / "index.json")
    if not index:
        return {"ok": False, "error": "plan_missing", "task_id": safe}
    chosen = int(revision or index.get("frozen_revision") or index.get("latest_revision") or 0)
    body = _read(manager, root / "plans" / f"rev-{chosen:04d}.json")
    if not body:
        return {"ok": False, "error": "revision_missing", "task_id": safe}
    return {"ok": True, "task_id": safe, "plan": body, "index": index}


def replan(task_id: str, request: dict[str, Any], *, reason: str, manager=None, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep the task and older revisions. Refuse while an attempt is UNKNOWN."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    pending = [
        item for item in list_attempts(safe, manager=manager)
        if item.get("status") in {"UNKNOWN", "PREPARED", "RUNNING"}
    ]
    if pending:
        return {"ok": False, "error": "reconcile_required", "task_id": safe, "attempts": pending}
    built = build_task_plan(safe, request, manager=manager, capabilities=capabilities)
    if not built.get("ok"):
        return built
    plan = built["plan"]
    plan["replan_reason"] = reason
    root = _root(manager, safe)
    _write(manager, root / "plans" / f"rev-{int(plan['plan_revision']):04d}.json", plan)
    return built


def list_attempts(task_id: str, *, manager=None) -> list[dict[str, Any]]:
    manager = _manager(manager)
    directory = _root(manager, _task_id(task_id)) / "lifecycle" / "attempts"
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("attempt-*.json")):
        body = _read(manager, path)
        if body:
            rows.append(body)
    return rows


def list_evidence(task_id: str, *, manager=None) -> list[dict[str, Any]]:
    manager = _manager(manager)
    directory = _root(manager, _task_id(task_id)) / "lifecycle" / "evidence"
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("evidence-*.json")):
        body = _read(manager, path)
        if body:
            rows.append(body)
    return rows


def _recorded_job(row: dict[str, Any]) -> str:
    if row.get("job_id"):
        return str(row["job_id"])
    side = row.get("side_effect")
    if isinstance(side, dict) and side.get("job_id"):
        return str(side["job_id"])
    return ""


def _journal_conflict_path(manager, task_id: str) -> Path:
    return _root(manager, task_id) / "lifecycle" / "journal_conflicts.json"


def list_journal_conflicts(task_id: str, *, manager=None) -> list[dict[str, Any]]:
    manager = _manager(manager)
    body = _read(manager, _journal_conflict_path(manager, _task_id(task_id))) or {}
    return [
        row for row in body.get("conflicts") or []
        if isinstance(row, dict) and not row.get("resolved")
    ]


def journal_conflict_block(task_id: str, plan: dict[str, Any], step_id: str, *, manager=None) -> dict[str, Any] | None:
    """Stop a step whose own result, or a predecessor's result, is in conflict."""
    conflicts = list_journal_conflicts(task_id, manager=manager)
    if not conflicts:
        return None
    if any(row.get("scope") == "task" for row in conflicts):
        blocked = True
    else:
        names = {str(row.get("step_id") or "") for row in conflicts}
        ancestors = {step_id}
        pending = [step_id]
        while pending:
            current = pending.pop()
            step = _workflow_step(plan, current) or {}
            for dep in step.get("depends_on") or []:
                dep = str(dep)
                if dep not in ancestors:
                    ancestors.add(dep)
                    pending.append(dep)
        blocked = bool(names & ancestors)
    if not blocked:
        return None
    return {
        "ok": False,
        "error": "journal_ledger_conflict",
        "submit": False,
        "executes": False,
        "scientific_side_effect": False,
        "created_task": False,
        "task_id": task_id,
        "step_id": step_id,
    }


def _remember_conflict(manager, task_id: str, row: dict[str, Any]) -> None:
    path = _journal_conflict_path(manager, task_id)
    body = _read(manager, path) or {"task_id": task_id, "conflicts": []}
    conflicts = [item for item in body.get("conflicts") or [] if isinstance(item, dict)]
    signature = (
        row.get("scope"),
        row.get("operation_key"),
        row.get("step_id"),
        row.get("ledger_status"),
        row.get("journal_status"),
        row.get("ledger_job_id"),
        row.get("journal_job_id"),
        row.get("error"),
    )
    for item in conflicts:
        current = (
            item.get("scope"),
            item.get("operation_key"),
            item.get("step_id"),
            item.get("ledger_status"),
            item.get("journal_status"),
            item.get("ledger_job_id"),
            item.get("journal_job_id"),
            item.get("error"),
        )
        if current == signature:
            return
    conflicts.append(row)
    body["conflicts"] = conflicts
    body["task_id"] = task_id
    _write(manager, path, body)


def reconcile_remote_journal(task_id: str, journal: dict[str, Any], *, manager=None) -> dict[str, Any]:
    """Merge a remote journal into the original task. Does not create a task or submit.

    The ledger stays authoritative for a confirmed terminal attempt. A contradicting
    journal is kept beside it and does not overwrite that attempt.
    """
    import json as _json

    from .workflow_gate import inspect_journal_text, verify_artifact

    try:
        manager = _manager(manager)
        safe = _task_id(task_id)
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "created_task": False,
            "executes": False,
            "scientific_side_effect": False,
            "action": "INSPECT",
        }
    refused = {
        "ok": False,
        "created_task": False,
        "executes": False,
        "scientific_side_effect": False,
        "action": "INSPECT",
        "task_id": safe,
        "merged": 0,
        "conflict": False,
    }
    if not isinstance(journal, dict):
        return {**refused, "error": "journal_corrupt", "state": "BLOCKED"}
    inspected = inspect_journal_text(_json.dumps(journal))
    if not inspected.get("ok"):
        return {**refused, "error": inspected.get("error") or "journal_invalid", "state": inspected.get("state") or "UNKNOWN"}
    journal = inspected["journal"]
    if str(journal.get("task_id") or "") != safe:
        return {**refused, "error": "journal_identity_mismatch", "state": "BLOCKED"}
    root = _root(manager, safe)
    if not (root / "task.json").is_file():
        return {**refused, "error": "task_not_found"}
    lock = manager.store.lock()
    try:
        loaded = load_plan(safe, manager=manager)
        plan = loaded.get("plan") if isinstance(loaded.get("plan"), dict) else {}
        frozen_rev = plan.get("plan_revision") if plan else None
        if frozen_rev not in (None, "") and str(frozen_rev) != str(journal.get("plan_revision")):
            _remember_conflict(manager, safe, {
                "scope": "task",
                "error": "plan_revision_mismatch",
                "step_id": "",
                "plan_revision": frozen_rev,
                "journal_plan_revision": journal.get("plan_revision"),
                "ledger_status": "",
                "journal_status": "",
                "resolved": False,
            })
            return {**refused, "error": "plan_revision_mismatch", "state": "BLOCKED", "conflict": True}
        existing = list_attempts(safe, manager=manager)
        specs = {
            str(item.get("artifact_id")): item
            for item in (plan.get("workflow") or {}).get("artifacts") or []
            if isinstance(item, dict)
        }
        by_key = {row.get("operation_key"): row for row in existing if row.get("operation_key")}
        merged = 0
        conflicted = False
        for row in journal.get("attempts") or []:
            if not isinstance(row, dict) or row.get("step_id") == "report":
                continue
            prior = by_key.get(row.get("operation_key"))
            journal_attempt = str(row.get("attempt_id") or "")
            if (
                prior
                and journal_attempt
                and journal_attempt != str(prior.get("attempt_id") or "")
                and str(prior.get("status") or "") in {"FAILED", "RETRY", "BLOCKED"}
            ):
                prior = None
            attempt_id = str((prior or row).get("attempt_id") or journal_attempt or "")
            if not attempt_id:
                continue
            body = dict(row)
            body["attempt_id"] = attempt_id
            body["task_id"] = safe
            related: list[dict[str, Any]] = []
            for artifact in journal.get("artifacts") or []:
                if not isinstance(artifact, dict):
                    continue
                same_attempt = artifact.get("attempt_id") in {attempt_id, row.get("attempt_id")}
                same_step = artifact.get("step_id") == body.get("step_id")
                if not same_attempt and not same_step:
                    continue
                claim = dict(artifact)
                claim.pop("status", None)
                claim.pop("ok", None)
                spec = specs.get(str(artifact.get("artifact_id"))) or {
                    "artifact_id": artifact.get("artifact_id"),
                    "type": artifact.get("type"),
                    "producer": artifact.get("step_id"),
                }
                view = verify_artifact(
                    spec,
                    artifact.get("path"),
                    claim,
                    {
                        "task_id": safe,
                        "step_id": spec.get("producer") or artifact.get("step_id"),
                        "attempt_id": artifact.get("attempt_id") or attempt_id,
                        "plan_revision": artifact.get("plan_revision") or journal.get("plan_revision"),
                        "unit_id": artifact.get("unit_id") or "run",
                        "operation_key": artifact.get("operation_key") or body.get("operation_key"),
                    },
                )
                view["artifact_id"] = artifact.get("artifact_id")
                related.append(view)
            from .workflow_gate import apply_completion

            execution = str(body.get("execution_status") or body.get("status") or "UNKNOWN")
            body = apply_completion(body, plan, execution, related)
            if prior and str(prior.get("status") or "") in _TERMINAL | {"BLOCKED"}:
                same_status = str(prior.get("status") or "") == str(body.get("status") or "")
                same_job = _recorded_job(prior) == _recorded_job(body)
                if not same_status or not same_job:
                    conflicted = True
                    _remember_conflict(manager, safe, {
                        "scope": "step",
                        "error": "journal_ledger_conflict",
                        "step_id": prior.get("step_id") or body.get("step_id"),
                        "unit_id": prior.get("unit_id") or body.get("unit_id") or "run",
                        "attempt_id": prior.get("attempt_id"),
                        "operation_key": prior.get("operation_key"),
                        "plan_revision": prior.get("plan_revision") or journal.get("plan_revision"),
                        "ledger_status": prior.get("status"),
                        "journal_status": body.get("status"),
                        "ledger_job_id": prior.get("job_id"),
                        "journal_job_id": body.get("job_id"),
                        "ledger": {
                            "status": prior.get("status"),
                            "job_id": prior.get("job_id"),
                            "attempt_id": prior.get("attempt_id"),
                            "operation_key": prior.get("operation_key"),
                        },
                        "journal": {
                            "status": body.get("status"),
                            "job_id": body.get("job_id"),
                            "attempt_id": body.get("attempt_id"),
                            "operation_key": body.get("operation_key"),
                        },
                        "resolved": False,
                    })
                continue
            if prior and prior.get("status") == body.get("status") and prior.get("job_id") == body.get("job_id"):
                continue
            _write(manager, _attempt_path(manager, safe, attempt_id), body)
            by_key[body.get("operation_key")] = body
            merged += 1
        specs = {
            str(item.get("artifact_id")): item
            for item in (plan.get("workflow") or {}).get("artifacts") or []
            if isinstance(item, dict)
        }
        for row in journal.get("artifacts") or []:
            if not isinstance(row, dict) or not row.get("artifact_id"):
                continue
            claim = dict(row)
            claim.pop("status", None)
            claim.pop("ok", None)
            spec = specs.get(str(row.get("artifact_id"))) or {
                "artifact_id": row.get("artifact_id"),
                "type": row.get("type"),
                "producer": row.get("step_id"),
            }
            view = verify_artifact(
                spec,
                row.get("path"),
                claim,
                {
                    "task_id": safe,
                    "step_id": spec.get("producer") or row.get("step_id"),
                    "attempt_id": row.get("attempt_id"),
                    "plan_revision": row.get("plan_revision") or journal.get("plan_revision"),
                    "unit_id": row.get("unit_id") or "run",
                    "operation_key": row.get("operation_key"),
                },
            )
            view["task_id"] = safe
            view["plan_revision"] = row.get("plan_revision") or journal.get("plan_revision")
            view["step_id"] = row.get("step_id")
            view["unit_id"] = row.get("unit_id") or "run"
            view["attempt_id"] = row.get("attempt_id")
            view["operation_key"] = row.get("operation_key")
            view["path"] = row.get("path")
            destination = _artifact_file(manager, safe, str(row.get("artifact_id")), view.get("unit_id"))
            stored_view = _read(manager, destination)
            if stored_view and stored_view.get("status") == "READY" and view.get("status") != "READY":
                continue
            if stored_view and all(stored_view.get(field) == view.get(field) for field in (
                "status", "path", "attempt_id", "operation_key", "task_id", "plan_revision", "unit_id",
            )):
                continue
            _write(manager, destination, view)
        report = journal.get("report") if isinstance(journal.get("report"), dict) else None
        report_status = None if report is None else report.get("status")
        if report:
            report_path = root / "lifecycle" / "report_status.json"
            current_report = _read(manager, report_path)
            replacement = {
                "task_id": safe,
                "step_id": "report",
                "status": report.get("status"),
                "reason": report.get("reason") or "",
            }
            if not current_report or any(current_report.get(field) != replacement[field] for field in replacement):
                _write(manager, report_path, replacement)
        stored = dict(journal)
        stored["task_id"] = safe
        _write(manager, root / "lifecycle" / "remote_journal.json", stored)
        return {
            "ok": True,
            "action": "INSPECT",
            "executes": False,
            "scientific_side_effect": False,
            "created_task": False,
            "task_id": safe,
            "merged": merged,
            "conflict": conflicted,
            "report_status": report_status,
        }
    finally:
        manager.store.unlock(lock)


def recover_task(task_id: str, *, manager=None) -> dict[str, Any]:
    """Read the task, plan, attempts, and evidence. Does not create a task."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    root = _root(manager, safe)
    task = _read(manager, root / "task.json")
    if not task:
        return {"ok": False, "error": "task_not_found", "task_id": safe}
    loaded = load_plan(safe, manager=manager)
    plan = loaded.get("plan") if isinstance(loaded.get("plan"), dict) else None
    if isinstance(plan, dict):
        for row in list_attempts(safe, manager=manager):
            if row.get("execution_status") == "SUCCEEDED" and row.get("status") != "SUCCEEDED":
                revalidate_attempt_outputs(safe, row, plan, manager=manager)
    result = {
        "ok": True,
        "action": "INSPECT",
        "executes": False,
        "task_id": safe,
        "task": task,
        "plan": loaded.get("plan"),
        "index": loaded.get("index"),
        "attempts": list_attempts(safe, manager=manager),
        "evidence": list_evidence(safe, manager=manager),
        "cursor": _read(manager, root / "lifecycle" / EXECUTION_CURSOR_FILE),
        "conflict": cursor_conflict(safe, manager=manager),
        "created_task": False,
        "resume": "context_resolve(action='resume', task_id=...) associates this task and does not submit",
    }
    try:
        stored = _read(manager, root / "lifecycle" / "remote_journal.json")
    except Exception as exc:
        from .context_store import StoreError

        code = exc.code if isinstance(exc, StoreError) else "journal_corrupt"
        result["remote_reconciliation"] = {
            "ok": False,
            "error": code,
            "state": "UNKNOWN",
            "executes": False,
            "scientific_side_effect": False,
            "created_task": False,
            "task_id": safe,
        }
        result["science_complete"] = False
        result["followed"] = False
        return result
    if isinstance(stored, dict) and stored.get("schema") == "workflow-journal-1":
        done = task_completion_from_journal(safe, stored, manager=manager)
        result["remote_reconciliation"] = done.get("reconciliation") if done.get("ok") else done
        result["science_complete"] = done.get("science_complete")
        result["report_ok"] = done.get("report_ok")
        result["followed"] = False
        result["attempts"] = list_attempts(safe, manager=manager)
    return result


def resume_formal_task(task_id: str, *, manager=None) -> dict[str, Any]:
    """Read one task back from its ledger. This does not submit or create a task.

    A stored remote journal is evidence already accepted by ``recover_task``.
    A confirmed terminal attempt stays as it is. UNKNOWN is left for
    reconciliation and is not started again from this function.
    """
    recovered = recover_task(task_id, manager=manager)
    recovered.setdefault("executes", False)
    recovered["submitted"] = False
    recovered["scientific_side_effect"] = False
    recovered.setdefault("created_task", False)
    if not recovered.get("ok"):
        recovered["authority"] = "task_ledger"
        return recovered
    decisions = []
    for row in recovered.get("attempts") or []:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "")
        confirmed = bool(
            row.get("submission_confirmed")
            or (isinstance(row.get("side_effect"), dict) and row["side_effect"].get("job_id"))
        )
        if status in _TERMINAL or status == "BLOCKED":
            action = "keep"
        elif status == "UNKNOWN" or confirmed:
            action = "reconcile_no_resubmit"
        elif status in _OPEN:
            action = "hold_until_dispatch"
        else:
            action = "inspect"
        decisions.append({
            "attempt_id": row.get("attempt_id"),
            "step_id": row.get("step_id"),
            "unit_id": row.get("unit_id"),
            "status": status,
            "action": action,
            "submit": False,
        })
    recovered["recovery"] = decisions
    recovered["authority"] = "task_ledger"
    return recovered


def standard_request(plan: dict[str, Any] | None, user_inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Project a demo preset or a user plan into one request shape.

    A field already stored on the plan wins. This does not fill a user plan
    from demo defaults, and an unconfirmed genome stays unresolved.
    """
    plan = dict(plan or {})
    inputs = dict(user_inputs or {})
    if not inputs and isinstance(plan.get("user_inputs"), dict):
        inputs = dict(plan["user_inputs"])
    demo = str(plan.get("demo_scenario") or "").strip()
    origin = "demo_preset" if demo else "user"
    sources = dict(inputs.get("sources") or {})
    genome_status = str(plan.get("genome_status") or inputs.get("genome_status") or "")
    confirmed = plan.get("genome_confirmed") is True or genome_status == "confirmed"
    genome = plan.get("genome")
    if genome in (None, ""):
        genome = inputs.get("genome")
    paths: dict[str, str] = {}
    raw_paths = inputs.get("paths") if isinstance(inputs.get("paths"), dict) else {}
    for key, value in raw_paths.items():
        if value not in (None, ""):
            paths[str(key)] = str(value)
    for key in ("bam", "cram", "peaks", "fragments", "barcodes"):
        if plan.get(key) not in (None, "") and key not in paths:
            paths[key] = str(plan[key])
            sources.setdefault("paths." + key, origin)
    nested = plan.get("paths") if isinstance(plan.get("paths"), dict) else {}
    for key, value in nested.items():
        if value not in (None, "") and str(key) not in paths:
            paths[str(key)] = str(value)
            sources.setdefault("paths." + str(key), origin)
    request: dict[str, Any] = {
        "origin": origin,
        "demo_scenario": demo or None,
        "input_mode": plan.get("input_mode"),
        "data_source": plan.get("data_source"),
        "assay": plan.get("assay") or inputs.get("assay"),
        "goal": plan.get("goal"),
        "caller": plan.get("caller") or inputs.get("caller"),
        "genome": genome or None,
        "genome_status": "confirmed" if confirmed else "unresolved",
        "genome_confirmed": confirmed,
        "stages": [str(item) for item in (plan.get("stages") or [])],
        "paths": paths,
        "execution": plan.get("execution") or inputs.get("execution"),
        "dataset": plan.get("dataset"),
        "environment_ready": plan.get("environment_ready") is True,
        "value_sources": sources,
        "scale": {},
    }
    for key in ("n_reads", "n_fragments", "n_barcodes", "n_libraries", "n_tfs", "chroms", "region"):
        value = inputs.get(key)
        if value in (None, ""):
            value = plan.get(key)
        if value not in (None, ""):
            request["scale"][key] = value
            request[key] = value
            sources.setdefault(key, origin)
    request["value_sources"] = sources
    for key in ("n_reads", "n_fragments", "n_barcodes", "n_libraries", "n_tfs", "chroms", "region"):
        request.setdefault(key, None)
    return request


def _entry_capabilities(request: dict[str, Any]) -> dict[str, Any]:
    wanted = str(request.get("execution") or "").strip().lower()
    caps: dict[str, Any] = {}
    if wanted == "slurm":
        caps["slurm"] = True
    else:
        caps["local"] = True
    return caps


def open_authoritative_cursor(task_id: str, plan: dict[str, Any], *, manager=None) -> dict[str, Any]:
    """Write the YETI execution cursor for one frozen revision.

    The file is ``lifecycle/cursor.json``. A conflicting mirror is not
    overwritten. An open item on another revision is not replaced.
    """
    manager = _manager(manager)
    safe = _task_id(task_id)
    if cursor_conflict(safe, manager=manager):
        return {
            "ok": False,
            "error": "cursor_conflict",
            "detail": _CURSOR_CONFLICT_DETAIL,
            "task_id": safe,
            "executes": False,
        }
    revision = int(plan.get("plan_revision") or 0)
    existing = _cursor(manager, safe)
    open_items = [
        item for item in (existing.get("items") or [])
        if item.get("status") in _OPEN | {"UNKNOWN"} and int(item.get("plan_revision") or 0) != revision
    ]
    if open_items:
        return {
            "ok": False,
            "error": "reconcile_required",
            "task_id": safe,
            "executes": False,
            "attempts": open_items,
        }
    if int(existing.get("plan_revision") or 0) == revision and existing.get("items"):
        body = existing
    else:
        body = {
            "schema_version": SCHEMA_VERSION,
            "task_id": safe,
            "plan_id": plan.get("plan_id"),
            "plan_revision": revision,
            "items": [
                {
                    "step_id": step["step_id"],
                    "unit_id": unit_id,
                    "status": "PENDING",
                    "plan_revision": revision,
                    "input_identity": plan.get("input_identity"),
                }
                for step, unit_id in _work_items(plan)
            ],
            "version": int(existing.get("version") or 0) + 1,
        }
        written = _put_cursor(manager, safe, body)
        if not written.get("ok"):
            return {**written, "task_id": safe, "executes": False}
    task = _read(manager, _root(manager, safe) / "task.json") or {}
    task["frozen_plan_revision"] = revision
    task["plan_id"] = plan.get("plan_id")
    task["updated_at"] = utc_now()
    _write(manager, _root(manager, safe) / "task.json", task)
    return {"ok": True, "task_id": safe, "cursor": body, "frozen_plan_revision": revision, "executes": False}


def stage_request_plan(plan: dict[str, Any], *, confirm: bool, manager=None) -> dict[str, Any]:
    """Record one plan revision on the bound task. Confirmation freezes it.

    This does not create a task and does not start execution.
    """
    from .context_manager import require_bound_task
    from .context_store import StoreError

    try:
        manager = _manager(manager)
    except StoreError as exc:
        return {
            "ok": False,
            "error": "context_required",
            "detail": exc.detail,
            "task_id": None,
            "executes": False,
        }
    ident = require_bound_task(manager=manager)
    if not ident.get("ok"):
        return {**ident, "executes": False}
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    if confirm:
        manifest = {
            "request_plan": plan,
            "user_inputs": inputs,
            "session_dir": plan.get("session_dir"),
        }
        return bind_unified_lifecycle(manifest, manager=manager, ensure_task=False)
    request = standard_request(plan, inputs)
    identity = _input_identity(request)
    loaded = load_plan(ident["task_id"], manager=manager)
    current = loaded.get("plan") if loaded.get("ok") else None
    if current and current.get("input_identity") == identity:
        return {
            "ok": True,
            "executes": False,
            "task_id": ident["task_id"],
            "context_handle": ident["context_handle"],
            "plan_revision": current.get("plan_revision"),
            "frozen": bool(current.get("frozen")),
            "frozen_plan_revision": current.get("plan_revision") if current.get("frozen") else None,
        }
    built = build_task_plan(
        ident["task_id"], request, manager=manager, capabilities=_entry_capabilities(request),
    )
    if not built.get("ok"):
        return {**built, "executes": False, "context_handle": ident["context_handle"]}
    return {
        "ok": True,
        "executes": False,
        "task_id": ident["task_id"],
        "context_handle": ident["context_handle"],
        "plan_revision": built["plan"]["plan_revision"],
        "frozen": False,
        "plan": built["plan"],
    }


def bind_unified_lifecycle(manifest: dict[str, Any], *, manager=None, ensure_task: bool = False) -> dict[str, Any]:
    """Freeze the plan on the task already bound to this context.

    ``ensure_task`` does not create a context or a task. A missing handle,
    an unbound context, or a mismatched task id stops the call. A matching
    frozen revision is reused. This function does not submit work.
    """
    del ensure_task
    from .context_store import StoreError
    from .context_manager import require_bound_task

    try:
        manager = _manager(manager)
    except StoreError as exc:
        manifest["lifecycle"] = {
            "status": "BLOCKED",
            "authority": None,
            "executes_on_ledger": False,
            "reason": "context_required",
        }
        return {
            "ok": False,
            "error": "context_required",
            "detail": exc.detail,
            "task_id": None,
            "executes": False,
            "lifecycle": manifest["lifecycle"],
        }

    explicit = str(manifest.get("task_id") or "").strip() or None
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    inputs = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    request = standard_request(plan, inputs)
    request["session_dir"] = manifest.get("session_dir")
    manifest["standard_request"] = request
    ident = require_bound_task(explicit, manager=manager)
    if not ident.get("ok"):
        manifest["lifecycle"] = {
            "status": "BLOCKED",
            "authority": None,
            "executes_on_ledger": False,
            "reason": ident.get("error"),
        }
        return {**ident, "lifecycle": manifest["lifecycle"], "executes": False}
    task_id = str(ident["task_id"])
    manifest["context_id"] = ident["context_handle"]
    manifest["task_id"] = task_id
    identity = _input_identity(request)
    root = _root(manager, task_id)
    if not (root / "task.json").is_file():
        manifest["lifecycle"] = {"status": "BLOCKED", "reason": "task_not_found", "authority": None}
        return {"ok": False, "error": "task_not_found", "task_id": task_id, "lifecycle": manifest["lifecycle"]}
    lock = manager.store.lock()
    try:
        loaded = load_plan(task_id, manager=manager)
        current = loaded.get("plan") if loaded.get("ok") else None
        if current and current.get("input_identity") == identity and not current.get("frozen"):
            frozen = freeze_plan(task_id, manager=manager, revision=int(current["plan_revision"]))
        elif current and current.get("frozen") and current.get("input_identity") == identity:
            frozen = {"ok": True, "plan": current, "task_id": task_id}
        elif current and current.get("frozen"):
            revised = replan(task_id, request, reason="request identity changed", manager=manager, capabilities=_entry_capabilities(request))
            if not revised.get("ok"):
                manifest["lifecycle"] = {"status": "BLOCKED", "reason": revised.get("error"), "authority": "tasks/%s/lifecycle" % task_id}
                return {**revised, "lifecycle": manifest["lifecycle"]}
            frozen = freeze_plan(task_id, manager=manager, revision=int(revised["plan"]["plan_revision"]))
        else:
            built = build_task_plan(task_id, request, manager=manager, capabilities=_entry_capabilities(request))
            if not built.get("ok"):
                manifest["lifecycle"] = {"status": "BLOCKED", "reason": built.get("error"), "authority": "tasks/%s/lifecycle" % task_id}
                return {**built, "lifecycle": manifest["lifecycle"]}
            frozen = freeze_plan(task_id, manager=manager, revision=int(built["plan"]["plan_revision"]))
    finally:
        manager.store.unlock(lock)
    if not frozen.get("ok"):
        manifest["lifecycle"] = {
            "status": "BLOCKED",
            "reason": frozen.get("error"),
            "authority": "tasks/%s/plans" % task_id,
            "validation": frozen.get("validation"),
        }
        return {**frozen, "lifecycle": manifest["lifecycle"], "executes": False}
    revision = int(frozen["plan"]["plan_revision"])
    opened = open_authoritative_cursor(task_id, frozen["plan"], manager=manager)
    if not opened.get("ok"):
        manifest["lifecycle"] = {
            "status": "BLOCKED",
            "reason": opened.get("error"),
            "authority": "tasks/%s/lifecycle/cursor.json" % task_id,
        }
        return {**opened, "lifecycle": manifest["lifecycle"], "executes": False}
    manifest["plan_id"] = frozen["plan"]["plan_id"]
    manifest["frozen_plan_revision"] = revision
    manifest["standard_request"] = request
    workflow = frozen["plan"].get("workflow") if isinstance(frozen["plan"].get("workflow"), dict) else None
    if workflow is not None:
        manifest["workflow"] = workflow
        if isinstance(manifest.get("request_plan"), dict):
            manifest["request_plan"]["workflow"] = workflow
        order = phase_order({"workflow": workflow})
        if order:
            manifest["phases"] = order
    manifest["lifecycle"] = {
        "status": "INTEGRATED",
        "authority": "tasks/%s/lifecycle/cursor.json" % task_id,
        "task_id": task_id,
        "plan_id": frozen["plan"]["plan_id"],
        "frozen_plan_revision": revision,
        "executes_on_ledger": True,
    }
    return {
        "ok": True,
        "action": "PLAN_FROZEN",
        "executes": False,
        "task_id": task_id,
        "context_handle": manifest.get("context_id"),
        "frozen_plan_revision": revision,
        "lifecycle": manifest["lifecycle"],
    }


def admit_formal_plan(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Formal execution accepts only a frozen contract. Legacy is named and not started."""
    from .workflow_gate import classify_contract

    classified = classify_contract(plan if isinstance(plan, dict) else {})
    if classified["mode"] == "frozen":
        return {"ok": True, "mode": "frozen", "executes": False, "submitted": False, "scientific_side_effect": False}
    if classified["mode"] == "legacy":
        return {
            "ok": False,
            "error": "legacy_unplanned",
            "mode": "legacy",
            "compatibility": "this task has no frozen workflow; the previous phase list was not started",
            "executes": False,
            "submitted": False,
            "scientific_side_effect": False,
        }
    return {
        "ok": False,
        "error": "frozen_plan_required",
        "mode": "blocked",
        "reason": classified.get("reason") or "workflow contract is not frozen",
        "executes": False,
        "submitted": False,
        "scientific_side_effect": False,
    }


def enter_formal_workflow(manifest: dict[str, Any], *, manager=None) -> dict[str, Any]:
    """Bind the existing task, freeze one revision, and refuse to execute anything else.

    A failed freeze returns before a scientific side effect. An existing frozen
    revision with the same identity is reused. A changed identity replans that task.
    """
    bound = bind_unified_lifecycle(manifest, manager=manager, ensure_task=True)
    if not bound.get("ok"):
        bound["executes"] = False
        bound["submitted"] = False
        bound["scientific_side_effect"] = False
        return bound
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    plan["task_id"] = bound["task_id"]
    plan["plan_revision"] = bound["frozen_plan_revision"]
    workflow = dict(manifest.get("workflow") or plan.get("workflow") or {})
    workflow["frozen"] = True
    workflow["plan_revision"] = bound["frozen_plan_revision"]
    plan["workflow"] = workflow
    manifest["request_plan"] = plan
    decision = admit_formal_plan(plan)
    if not decision.get("ok"):
        return {**decision, "task_id": bound["task_id"], "frozen_plan_revision": bound.get("frozen_plan_revision")}
    recovered = resume_formal_task(str(bound["task_id"]), manager=manager)
    return {
        **bound,
        "formal_plan": plan,
        "mode": "frozen",
        "scientific_side_effect": False,
        "executes": False,
        "submitted": False,
        "created_task": False,
        "recovery": recovered,
        "authority": "task_ledger",
    }


def task_completion_from_journal(task_id: str, journal: dict[str, Any], *, manager=None) -> dict[str, Any]:
    """Reconcile a finished remote journal once. The report does not rewrite science attempts."""
    merged = reconcile_remote_journal(task_id, journal, manager=manager)
    if not merged.get("ok"):
        return {**merged, "science_complete": False, "followed": False, "report_ok": False}
    science = [
        row for row in list_attempts(merged["task_id"], manager=manager)
        if row.get("step_id") != "report"
    ]
    report_status = merged.get("report_status")

    def _resolved(row: dict[str, Any]) -> bool:
        completion = row.get("completion")
        if completion:
            return completion in {"SUCCEEDED", "FAILED", "SKIPPED"}
        return row.get("status") in {"SUCCEEDED", "FAILED", "SKIPPED"}

    return {
        "ok": True,
        "action": "INSPECT",
        "executes": False,
        "created_task": False,
        "followed": False,
        "task_id": merged["task_id"],
        "science_complete": bool(science) and all(_resolved(row) for row in science),
        "report_ok": report_status not in {None, "FAILED", "DEFERRED"},
        "report_status": report_status,
        "reconciliation": merged,
        "attempts": science,
    }


def cursor_conflict(task_id: str, *, manager=None) -> bool:
    manager = _manager(manager)
    root = _root(manager, _task_id(task_id)) / "lifecycle"
    from .context_store import StoreError

    try:
        authority = _read(manager, root / EXECUTION_CURSOR_FILE)
        mirror = _read(manager, root / EXECUTION_CURSOR_MIRROR)
    except StoreError:
        return True
    if not authority or not mirror:
        return False
    return authority.get("items") != mirror.get("items")


def _cursor(manager, task_id: str) -> dict[str, Any]:
    path = _root(manager, task_id) / "lifecycle" / EXECUTION_CURSOR_FILE
    body = _read(manager, path)
    if body:
        return body
    return {"schema_version": SCHEMA_VERSION, "task_id": task_id, "items": []}


def _put_cursor(manager, task_id: str, body: dict[str, Any], *, fail: bool = False) -> dict[str, Any]:
    if fail:
        return {"ok": False, "error": "cursor_write_failed"}
    root = _root(manager, task_id) / "lifecycle"
    _write(manager, root / EXECUTION_CURSOR_FILE, body)
    mirror = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "plan_revision": body.get("plan_revision"),
        "items": body.get("items"),
        "derived_from": EXECUTION_CURSOR_FILE,
    }
    _write(manager, root / EXECUTION_CURSOR_MIRROR, mirror)
    return {"ok": True}


def _attempt_path(manager, task_id: str, attempt_id: str) -> Path:
    return _root(manager, task_id) / "lifecycle" / "attempts" / f"{attempt_id}.json"


def _same_unit(left: str | None, right: str | None) -> bool:
    def norm(value: str | None) -> str | None:
        return None if value in (None, "", "run") else value

    return norm(left) == norm(right)


def _open_attempt(attempts: list[dict[str, Any]], step_id: str, unit_id: str | None) -> dict[str, Any] | None:
    matches = [
        item for item in attempts
        if item.get("step_id") == step_id and _same_unit(item.get("unit_id"), unit_id) and item.get("status") in _OPEN | {"UNKNOWN"}
    ]
    return matches[-1] if matches else None


def _succeeded(attempts: list[dict[str, Any]], evidence: list[dict[str, Any]], step_id: str, unit_id: str | None, identity: str) -> dict[str, Any] | None:
    for item in attempts:
        if item.get("step_id") != step_id or item.get("unit_id") != unit_id or item.get("status") != "SUCCEEDED":
            continue
        if item.get("input_identity") != identity:
            continue
        proof = [row for row in evidence if row.get("attempt_id") == item.get("attempt_id")]
        if proof:
            return item
    return None


_IN_FLIGHT = frozenset({
    "RUNNING", "PENDING", "CONFIGURING", "COMPLETING",
    "SUSPENDED", "STOPPED", "REQUEUED", "RESIZING",
})
_FAILURE_STATES = (
    "FAILED", "CANCELLED", "CANCELED", "TIMEOUT", "NODE_FAIL",
    "OUT_OF_MEMORY", "PREEMPTED", "BOOT_FAIL", "DEADLINE",
)


def _coerce_exit(value: Any) -> int | None:
    """Read a process or Slurm exit code. ``0:0`` is exit 0. A blank value is missing."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    head = text.split(":", 1)[0].strip()
    if not head or not head.lstrip("-").isdigit():
        return None
    return int(head)


def _state_kind(state: str) -> str:
    """RUNNING, FAILED, or empty. An empty scheduler state is not a failure."""
    label = str(state or "").strip().upper()
    if not label:
        return ""
    if label in _IN_FLIGHT or label.startswith("RUNNING") or label.startswith("PENDING"):
        return "RUNNING"
    for name in _FAILURE_STATES:
        if label == name or label.startswith(name):
            return "FAILED"
    return ""


def resolve_submission_record(
    attempt: dict[str, Any] | None,
    journal: dict[str, Any] | None = None,
    *,
    execution_job_id: str | None = None,
    job_file: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Find a job id already recorded for this attempt.

    A missing ``job.json`` is not success and is not a reason to submit again.
    The attempt, the remote journal, and the execution record are checked first.
    """
    attempt = attempt if isinstance(attempt, dict) else {}
    sources: list[tuple[str, str, dict[str, Any] | None]] = []
    side = attempt.get("side_effect") if isinstance(attempt.get("side_effect"), dict) else {}
    if str(side.get("job_id") or "").strip():
        sources.append(("attempt", str(side["job_id"]).strip(), None))
    if str(attempt.get("job_id") or "").strip():
        sources.append(("attempt", str(attempt["job_id"]).strip(), None))
    key = str(attempt.get("operation_key") or "")
    step_id = attempt.get("step_id")
    unit_id = attempt.get("unit_id")
    matched_row: dict[str, Any] | None = None
    if isinstance(journal, dict):
        for row in journal.get("attempts") or []:
            if not isinstance(row, dict):
                continue
            same_key = bool(key) and row.get("operation_key") == key
            same_step = row.get("step_id") == step_id and (row.get("unit_id") or None) in {unit_id, unit_id or "run", "run" if unit_id in (None, "") else unit_id}
            if same_key or (same_step and not key):
                matched_row = row
                if str(row.get("job_id") or "").strip():
                    sources.append(("journal", str(row["job_id"]).strip(), row))
                break
    if str(execution_job_id or "").strip():
        sources.append(("execution_record", str(execution_job_id).strip(), None))
    if isinstance(job_file, dict) and str(job_file.get("job_id") or "").strip():
        sources.append(("job_json", str(job_file["job_id"]).strip(), job_file))
    if not sources:
        return {
            "found": False,
            "job_id": None,
            "source": None,
            "row": matched_row,
            "submit": False,
            "job_json_present": False,
        }
    origin, job_id, row = sources[0]
    return {
        "found": True,
        "job_id": job_id,
        "source": origin,
        "row": row or matched_row,
        "submit": False,
        "job_json_present": any(item[0] == "job_json" for item in sources),
    }


def _journal_query(row: dict[str, Any]) -> dict[str, Any]:
    """Map one journal attempt onto the same observation as a scheduler query."""
    status = str(row.get("status") or "")
    exit_code = row.get("exit_code")
    if status in {"RUNNING", "PREPARED"}:
        state = "RUNNING"
    elif status == "FAILED":
        state = "FAILED"
    elif status == "SUCCEEDED":
        state = "COMPLETED"
    else:
        return {"query_ok": False, "found": False, "job_id": row.get("job_id"), "state": "UNKNOWN"}
    return {
        "query_ok": True,
        "found": True,
        "job_id": row.get("job_id"),
        "state": state,
        "exit_code": exit_code,
    }


def _output_views_for_attempt(manager, task_id: str, attempt: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row for row in list_artifacts(task_id, manager=manager)
        if isinstance(row, dict) and row.get("attempt_id") == attempt.get("attempt_id")
    ]


def revalidate_attempt_outputs(task_id: str, attempt: dict[str, Any], plan: dict[str, Any], *, manager=None) -> dict[str, Any]:
    """Check files already recorded for this attempt. Does not execute the step again."""
    from .workflow_gate import accept_step_output, apply_completion, required_output_specs

    manager = _manager(manager)
    safe = _task_id(task_id)
    execution = str(attempt.get("execution_status") or "")
    if execution != "SUCCEEDED":
        return attempt
    specs = {str(item.get("artifact_id")): item for item in required_output_specs(plan, str(attempt.get("step_id") or ""))}
    views: list[dict[str, Any]] = []
    for row in _output_views_for_attempt(manager, safe, attempt):
        artifact_id = str(row.get("artifact_id") or "")
        spec = specs.get(artifact_id) or {
            "artifact_id": artifact_id,
            "type": row.get("type") or "bed",
            "producer": attempt.get("step_id"),
        }
        provenance = {
            "task_id": safe,
            "plan_revision": attempt.get("plan_revision"),
            "step_id": attempt.get("step_id"),
            "unit_id": attempt.get("unit_id") or "run",
            "attempt_id": attempt.get("attempt_id"),
            "operation_key": attempt.get("operation_key"),
        }
        try:
            view = accept_step_output(spec, row.get("path") or row.get("physical_location"), provenance)
        except OSError as exc:
            view = {"artifact_id": artifact_id, "status": "UNKNOWN", "reason": str(exc)}
        view["path"] = row.get("path") or row.get("physical_location")
        view["physical_location"] = view.get("path")
        _write(manager, _artifact_file(manager, safe, artifact_id, attempt.get("unit_id")), view)
        views.append(view)
    settled = apply_completion(attempt, plan, execution, views)
    settled["attempt_id"] = attempt.get("attempt_id")
    _write(manager, _attempt_path(manager, safe, str(attempt.get("attempt_id"))), settled)
    return settled


def _record_unaccepted_output(manager, task_id: str, plan: dict[str, Any], attempt: dict[str, Any], unit_id: str | None, path: str, reason: str, artifact_id: str | None = None) -> dict[str, Any]:
    named = next(
        (
            item for item in ((plan.get("workflow") or {}).get("artifacts") or [])
            if isinstance(item, dict) and item.get("artifact_id") == artifact_id
        ),
        None,
    )
    spec = named or _output_spec(plan, str(attempt.get("step_id") or "")) or {}
    view = {
        "artifact_id": artifact_id or spec.get("artifact_id") or "output",
        "sub_operation": spec.get("sub_operation") or "",
        "status": "INVALID",
        "reason": reason,
        "path": path,
        "physical_location": path,
        "task_id": task_id,
        "plan_revision": attempt.get("plan_revision"),
        "step_id": attempt.get("step_id"),
        "unit_id": unit_id or "run",
        "attempt_id": attempt.get("attempt_id"),
        "operation_key": attempt.get("operation_key"),
        "validation_status": "not_accepted",
    }
    _write(manager, _artifact_file(manager, task_id, str(view["artifact_id"]), unit_id), view)
    return view


def _record_condition(spec: dict[str, Any], outcome: dict[str, Any]) -> tuple[bool, str]:
    artifact_id = str(spec.get("artifact_id") or "")
    if artifact_id == "setup.environment":
        return outcome.get("environment_ready") is True, "setup completion requires the environment record, not exit 0"
    if artifact_id == "prep.record":
        return outcome.get("prep_recorded") is True, "prep completion requires the frozen route record, not exit 0"
    return outcome.get("condition_met") is True, "record output condition was not met"


def _accept_record_output(spec: dict[str, Any], attempt: dict[str, Any], unit_id: str | None, outcome: dict[str, Any], task_id: str) -> dict[str, Any]:
    """A record output is READY only when its declared condition is met."""
    artifact_id = str(spec.get("artifact_id") or "")
    provenance = {
        "task_id": task_id,
        "plan_revision": attempt.get("plan_revision"),
        "step_id": attempt.get("step_id"),
        "unit_id": unit_id or "run",
        "attempt_id": attempt.get("attempt_id"),
        "operation_key": attempt.get("operation_key"),
    }
    for field, value in provenance.items():
        if value in (None, ""):
            return {"artifact_id": artifact_id, "status": "INVALID", "reason": "provenance must name the task, plan revision, step, unit, attempt, and operation"}
    met, reason = _record_condition(spec, outcome)
    view = {
        "artifact_id": artifact_id,
        "status": "READY" if met else "MISSING",
        "reason": "completion condition recorded" if met else reason,
        **provenance,
    }
    return view


def _finish_attempt(manager, task_id: str, plan: dict[str, Any], attempt: dict[str, Any], unit_id: str | None, outcome: dict[str, Any], query: dict[str, Any] | None = None) -> str:
    """Store the process result, then decide whether the scientific step is complete."""
    from .workflow_gate import apply_completion, required_output_specs

    execution = judge_outcome(outcome, query if query and query.get("found") else None)
    if outcome.get("unverified"):
        execution = "UNKNOWN"
    if str(attempt.get("execution_status") or "") in {"SUCCEEDED", "FAILED", "SKIPPED"}:
        execution = str(attempt["execution_status"])
    views: list[dict[str, Any]] = []
    paths: dict[str, str] = {}
    if isinstance(outcome.get("artifact_paths"), dict):
        paths.update({str(key): str(value) for key, value in outcome["artifact_paths"].items() if value})
    primary = _output_spec(plan, str(attempt.get("step_id") or ""))
    record_ids = {
        str(spec.get("artifact_id") or "")
        for spec in required_output_specs(plan, str(attempt.get("step_id") or ""))
        if str(spec.get("type") or spec.get("format") or "") == "record"
    }
    if outcome.get("artifact_path") and primary and str(primary.get("artifact_id")) not in paths and str(primary.get("artifact_id")) not in record_ids:
        paths[str(primary.get("artifact_id"))] = str(outcome["artifact_path"])
    if execution == "SUCCEEDED":
        for spec in required_output_specs(plan, str(attempt.get("step_id") or "")):
            if str(spec.get("artifact_id") or "") not in record_ids:
                continue
            view = _accept_record_output(spec, attempt, unit_id, outcome, task_id)
            _write(manager, _artifact_file(manager, task_id, str(spec.get("artifact_id")), unit_id), view)
            views.append(view)
        if outcome.get("artifact_status") == "READY" and not paths and str((primary or {}).get("artifact_id") or "") not in record_ids:
            if primary:
                views.append({
                    "artifact_id": primary.get("artifact_id"),
                    "status": "MISSING",
                    "reason": "a ready flag is not an artifact",
                })
        for artifact_id, path in paths.items():
            spec = next(
                (item for item in (plan.get("workflow") or {}).get("artifacts") or [] if item.get("artifact_id") == artifact_id),
                {"artifact_id": artifact_id, "type": (primary or {}).get("type") or "bed", "producer": attempt.get("step_id")},
            )
            try:
                view = publish_step_artifact(manager, task_id, plan, attempt, unit_id, path, spec=spec)
            except OSError as exc:
                view = {"artifact_id": artifact_id, "status": "MISSING", "reason": f"output registration failed: {exc}"}
            views.append(view)
    elif paths:
        for artifact_id, path in paths.items():
            views.append(_record_unaccepted_output(
                manager, task_id, plan, attempt, unit_id, path, "execution did not succeed", artifact_id=artifact_id,
            ))
    evidence = dict(attempt.get("sub_operation_results") or {})
    for view in views:
        operation = str(view.get("sub_operation") or "")
        if not operation:
            continue
        previous = evidence.get(operation) if isinstance(evidence.get(operation), dict) else {}
        if previous.get("status") == "READY" and view.get("status") != "READY" and view.get("artifact_id") != previous.get("artifact_id"):
            continue
        evidence[operation] = {
            "artifact_id": view.get("artifact_id"),
            "status": view.get("status"),
            "execution_status": execution,
            "attempt_id": attempt.get("attempt_id"),
            "operation_key": attempt.get("operation_key"),
        }
    if evidence:
        attempt["sub_operation_results"] = evidence
    attempt["execution_status"] = execution
    settled = apply_completion(attempt, plan, execution, views)
    attempt.clear()
    attempt.update(settled)
    attempt["exit_code"] = outcome.get("exit_code")
    return str(attempt.get("status") or execution)


def judge_outcome(outcome: dict[str, Any] | None, query: dict[str, Any] | None = None) -> str:
    """Do not treat a bare ``ok`` flag or a product file as success."""
    outcome = outcome or {}
    query = query or {}
    if outcome.get("skipped"):
        return "SKIPPED"
    if query.get("query_ok") is False or outcome.get("unverified"):
        return "UNKNOWN"
    exit_code = outcome.get("exit_code")
    if exit_code is None and query.get("exit_code") is not None:
        exit_code = query.get("exit_code")
    state = str(query.get("state") or outcome.get("job_state") or "")
    kind = _state_kind(state)
    if kind == "RUNNING":
        return "RUNNING"
    if kind == "FAILED":
        return "FAILED"
    code = _coerce_exit(exit_code)
    if code is None:
        return "UNKNOWN"
    if code != 0:
        return "FAILED"
    if outcome.get("business_ok") is False or outcome.get("products_verified") is False:
        return "FAILED"
    if outcome.get("products_verified") is True or outcome.get("products_verified") is None and outcome.get("business_ok") is not False:
        if outcome.get("products_verified") is None and not outcome.get("verified"):
            return "UNKNOWN"
        return "SUCCEEDED"
    return "UNKNOWN"


def _record_evidence(manager, task_id: str, attempt: dict[str, Any], status: str, outcome: dict[str, Any]) -> dict[str, Any]:
    evidence_id = _new_id("evidence-")
    body = {
        "schema_version": SCHEMA_VERSION,
        "evidence_id": evidence_id,
        "task_id": task_id,
        "plan_id": attempt.get("plan_id"),
        "plan_revision": attempt.get("plan_revision"),
        "step_id": attempt.get("step_id"),
        "unit_id": attempt.get("unit_id"),
        "attempt_id": attempt.get("attempt_id"),
        "job_id": (attempt.get("side_effect") or {}).get("job_id"),
        "status": status,
        "exit_code": outcome.get("exit_code"),
        "input_identity": attempt.get("input_identity"),
        "kind": "report" if attempt.get("step_id") == "report" else "execution",
        "detail": outcome.get("detail") or status,
        "recorded_at": utc_now(),
    }
    _write(manager, _root(manager, task_id) / "lifecycle" / "evidence" / f"{evidence_id}.json", body)
    return body


def _operation_key(attempt: dict[str, Any]) -> str:
    return ":".join([
        str(attempt.get("task_id") or ""),
        str(attempt.get("plan_revision") or ""),
        str(attempt.get("step_id") or ""),
        str(attempt.get("unit_id") or ""),
        str(attempt.get("attempt_id") or ""),
        str(attempt.get("input_identity") or ""),
    ])


def _dispatch_path(manager, task_id: str, attempt_id: str) -> Path:
    return _root(manager, task_id) / "lifecycle" / "dispatch" / f"{attempt_id}.json"


def _dispatch_body(task_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "plan_revision": attempt.get("plan_revision"),
        "step_id": attempt.get("step_id"),
        "unit_id": attempt.get("unit_id"),
        "attempt_id": attempt.get("attempt_id"),
        "operation_key": attempt.get("operation_key"),
        "consumed": False,
    }


def _dispatch_matches(intent: dict[str, Any], attempt: dict[str, Any]) -> bool:
    return (
        intent.get("attempt_id") == attempt.get("attempt_id")
        and intent.get("operation_key") == attempt.get("operation_key")
        and intent.get("step_id") == attempt.get("step_id")
        and intent.get("unit_id") == attempt.get("unit_id")
    )


def issue_dispatch_intent(manager, task_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
    """Persist one unconsumed dispatch intent. A failed write does not authorize a start."""
    path = _dispatch_path(manager, task_id, str(attempt.get("attempt_id") or ""))
    lock = manager.store.lock()
    try:
        try:
            existing = _read(manager, path)
        except Exception as exc:
            return {"ok": False, "error": "dispatch_persist_failed", "detail": str(exc), "submit": False}
        if existing:
            if not _dispatch_matches(existing, attempt):
                return {"ok": False, "error": "dispatch_mismatch", "submit": False}
            return {"ok": True, "intent": existing, "created": False, "submit": False}
        body = _dispatch_body(task_id, attempt)
        try:
            _write(manager, path, body)
        except Exception as exc:
            return {"ok": False, "error": "dispatch_persist_failed", "detail": str(exc), "submit": False}
        return {"ok": True, "intent": body, "created": True, "submit": False}
    finally:
        manager.store.unlock(lock)


def consume_dispatch_intent(manager, task_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
    """Atomically consume one intent. A second caller does not receive it."""
    path = _dispatch_path(manager, task_id, str(attempt.get("attempt_id") or ""))
    lock = manager.store.lock()
    try:
        try:
            current = _read(manager, path)
        except Exception as exc:
            return {"ok": False, "error": "dispatch_persist_failed", "detail": str(exc), "consumed": False, "submit": False}
        if not current:
            return {"ok": False, "error": "dispatch_missing", "consumed": False, "submit": False}
        if not _dispatch_matches(current, attempt):
            return {"ok": False, "error": "dispatch_mismatch", "consumed": False, "submit": False}
        if current.get("consumed") is True:
            return {"ok": True, "consumed": False, "already": True, "submit": False}
        current["consumed"] = True
        current["consumed_at"] = utc_now()
        try:
            _write(manager, path, current)
        except Exception as exc:
            return {"ok": False, "error": "dispatch_persist_failed", "detail": str(exc), "consumed": False, "submit": False}
        return {"ok": True, "consumed": True, "already": False, "submit": False}
    finally:
        manager.store.unlock(lock)


def execute_task_plan(
    task_id: str,
    *,
    external: Callable[[dict[str, Any]], dict[str, Any]],
    scheduler: Any,
    manager=None,
    crash: str | None = None,
    crash_step: str | None = None,
    fail_cursor: bool = False,
    resume: bool = True,
) -> dict[str, Any]:
    """Run a frozen plan. ``crash`` returns after that durable point."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    if cursor_conflict(safe, manager=manager):
        return {
            "ok": False,
            "error": "cursor_conflict",
            "detail": _CURSOR_CONFLICT_DETAIL,
            "task_id": safe,
            "created_task": False,
        }
    loaded = load_plan(safe, manager=manager)
    if not loaded.get("ok"):
        return loaded
    plan = loaded["plan"]
    if not plan.get("frozen"):
        return {"ok": False, "error": "plan_not_frozen", "task_id": safe, "plan_revision": plan.get("plan_revision")}
    from .workflow_gate import workflow_decision

    decision = workflow_decision(plan)
    if decision.get("mode") != "frozen":
        return {
            "ok": False,
            "error": "workflow_decision_required",
            "executes": False,
            "task_id": safe,
            "plan_revision": plan.get("plan_revision"),
            "external_calls": 0,
        }
    current = _fingerprint_request(plan)
    if plan.get("fingerprint") != current and plan.get("fingerprint_override") != "allow":
        # The frozen body is the authority. A live request is not re-read here.
        pass
    identity = str(plan.get("input_identity") or "")
    attempts = list_attempts(safe, manager=manager)
    evidence = list_evidence(safe, manager=manager)
    cursor = _cursor(manager, safe)
    cursor["plan_revision"] = plan.get("plan_revision")
    cursor["task_id"] = safe
    items = {(item.get("step_id"), item.get("unit_id")): item for item in cursor.get("items") or []}
    work = _work_items(plan)
    calls = 0
    submits_before = int(getattr(scheduler, "submits", 0) or 0)

    def hit(label: str, step_id: str) -> bool:
        return crash == label and (not crash_step or crash_step == step_id)

    for step, unit_id in work:
        key = (step["step_id"], unit_id)
        current_item = items.get(key) or {"step_id": step["step_id"], "unit_id": unit_id, "status": "PENDING"}
        conflicted = journal_conflict_block(safe, plan, step["step_id"], manager=manager)
        if conflicted:
            return {**conflicted, "external_calls": calls}
        same_plan = current_item.get("plan_revision") == plan.get("plan_revision") and current_item.get("input_identity") == identity
        if same_plan and current_item.get("status") in {"SUCCEEDED", "SKIPPED"}:
            continue
        if not _deps_done(step, unit_id, items, plan):
            return {"ok": False, "error": "dependency_blocked", "task_id": safe, "step_id": step["step_id"]}
        done = _succeeded(attempts, evidence, step["step_id"], unit_id, identity) if resume else None
        if done:
            current_item["status"] = "SUCCEEDED"
            current_item["attempt_id"] = done["attempt_id"]
            current_item["plan_revision"] = plan.get("plan_revision")
            current_item["input_identity"] = identity
            items[key] = current_item
            continue
        latest = _latest_attempt(attempts, step["step_id"], unit_id, identity)
        if latest and latest.get("status") == "FAILED" and _open_attempt(attempts, step["step_id"], unit_id) is None:
            current_item["status"] = "FAILED"
            current_item["attempt_id"] = latest["attempt_id"]
            current_item["plan_revision"] = plan.get("plan_revision")
            current_item["input_identity"] = identity
            items[key] = current_item
            if plan.get("unit_failure_policy") == "isolate_independent_units" and step["step_id"] in _UNIT_LOCAL:
                _skip_unit_rest(plan, unit_id, step["step_id"], items, manager, safe, identity)
                cursor["items"] = list(items.values())
                _put_cursor(manager, safe, cursor)
                continue
            _skip_following(plan, step["step_id"], items, manager, safe, identity)
            cursor["items"] = list(items.values())
            _put_cursor(manager, safe, cursor)
            return {"ok": False, "error": "step_failed", "task_id": safe, "step_id": step["step_id"], "created_task": False}
        def _park_unit(attempt_row: dict[str, Any], step_id: str, held_unit: str | None, status_name: str) -> bool:
            if plan.get("unit_failure_policy") != "isolate_independent_units":
                return False
            if step_id not in _UNIT_LOCAL or not held_unit:
                return False
            current_item["status"] = status_name
            current_item["attempt_id"] = attempt_row.get("attempt_id")
            current_item["plan_revision"] = plan.get("plan_revision")
            current_item["input_identity"] = identity
            items[key] = current_item
            reason = f"skipped because {held_unit} {step_id} is {status_name}"
            _skip_unit_rest(plan, held_unit, step_id, items, manager, safe, identity, reason=reason)
            cursor["items"] = list(items.values())
            _put_cursor(manager, safe, cursor)
            return True

        if latest and latest.get("status") in {"UNKNOWN", "BLOCKED"}:
            if latest.get("status") == "BLOCKED" and latest.get("execution_status") == "SUCCEEDED":
                latest = revalidate_attempt_outputs(safe, latest, plan, manager=manager)
                attempts = list_attempts(safe, manager=manager)
                if latest.get("status") == "SUCCEEDED":
                    current_item["status"] = "SUCCEEDED"
                    current_item["attempt_id"] = latest["attempt_id"]
                    current_item["plan_revision"] = plan.get("plan_revision")
                    current_item["input_identity"] = identity
                    items[key] = current_item
                    continue
            if _park_unit(latest, step["step_id"], unit_id, str(latest.get("status"))):
                continue
            return {"ok": False, "error": latest.get("status"), "task_id": safe, "attempt": latest, "created_task": False, "submit": False, "external_calls": 0}
        if hit("before_prepare", step["step_id"]) and current_item.get("status") == "PENDING":
            return {"ok": False, "crashed": crash, "task_id": safe, "step_id": step["step_id"], "created_task": False}
        attempt = _open_attempt(attempts, step["step_id"], unit_id)
        if attempt and attempt.get("status") == "UNKNOWN":
            if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                continue
            return {
                "ok": False,
                "error": "UNKNOWN",
                "task_id": safe,
                "attempt": attempt,
                "created_task": False,
                "submit": False,
                "executes": False,
                "scientific_side_effect": False,
                "external_calls": calls,
            }
        if attempt is None:
            attempt = _new_attempt(plan, step, unit_id, identity)
            attempts.append(attempt)
        confirmed_before = bool(
            attempt.get("submission_confirmed")
            or (isinstance(attempt.get("side_effect"), dict) and attempt["side_effect"].get("job_id"))
        )
        if not confirmed_before:
            gated = input_artifact_decision(plan, step["step_id"], unit_id, manager=manager, task_id=safe)
            if gated.get("action") != "RUN":
                attempt["operation_key"] = _operation_key(attempt)
                attempt["status"] = "UNKNOWN" if gated.get("action") == "UNKNOWN" else gated.get("action")
                attempt["reason"] = gated.get("reason") or ""
                _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                current_item["status"] = attempt["status"]
                current_item["attempt_id"] = attempt["attempt_id"]
                current_item["plan_revision"] = plan.get("plan_revision")
                current_item["input_identity"] = identity
                items[key] = current_item
                cursor["items"] = list(items.values())
                _put_cursor(manager, safe, cursor)
                if gated.get("action") == "SKIPPED":
                    continue
                return {
                    "ok": False,
                    "error": attempt["status"],
                    "task_id": safe,
                    "attempt": attempt,
                    "step_id": step["step_id"],
                    "unit_id": unit_id,
                    "created_task": False,
                    "submit": False,
                    "external_calls": calls,
                }
        attempt["status"] = "PREPARED"
        attempt["operation_key"] = _operation_key(attempt)
        if not confirmed_before:
            attempt["submission_confirmed"] = False
        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
        if hit("after_prepare", step["step_id"]):
            return {"ok": False, "crashed": crash, "task_id": safe, "attempt_id": attempt["attempt_id"], "created_task": False}
        if not confirmed_before:
            issued = issue_dispatch_intent(manager, safe, attempt)
            if not issued.get("ok"):
                return {
                    "ok": False,
                    "error": issued.get("error") or "dispatch_persist_failed",
                    "task_id": safe,
                    "attempt_id": attempt["attempt_id"],
                    "created_task": False,
                    "submit": False,
                }
            if hit("after_dispatch", step["step_id"]):
                return {
                    "ok": False,
                    "crashed": crash,
                    "task_id": safe,
                    "attempt_id": attempt["attempt_id"],
                    "created_task": False,
                    "submit": False,
                }
        attempt["status"] = "RUNNING"
        if not confirmed_before:
            attempt["submission_confirmed"] = False
        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
        query = _query_operation(scheduler, attempt["operation_key"])
        outcome: dict[str, Any]
        if query.get("query_ok") is False:
            attempt["status"] = "UNKNOWN"
            _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
            if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                continue
            return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False}
        if query.get("found"):
            outcome = {
                "exit_code": query.get("exit_code"),
                "job_id": query.get("job_id"),
                "job_state": query.get("state"),
                "products_verified": query.get("products_verified", True),
                "business_ok": query.get("business_ok", True),
                "verified": True,
                "adopted": True,
                "artifact_path": query.get("artifact_path"),
                "artifact_paths": query.get("artifact_paths"),
            }
            attempt["side_effect"] = {"job_id": query.get("job_id"), "operation_key": attempt["operation_key"], "source": "scheduler"}
            attempt["submission_confirmed"] = True
        else:
            journal = _read(manager, _root(manager, safe) / "lifecycle" / "remote_journal.json")
            resolved = resolve_submission_record(
                attempt,
                journal if isinstance(journal, dict) else None,
            )
            if confirmed_before or resolved.get("found"):
                if resolved.get("job_id"):
                    attempt["side_effect"] = {
                        "job_id": resolved.get("job_id"),
                        "operation_key": attempt["operation_key"],
                        "source": resolved.get("source") or "journal",
                    }
                    attempt["submission_confirmed"] = True
                row = resolved.get("row") if isinstance(resolved.get("row"), dict) else None
                if row is None:
                    attempt["status"] = "UNKNOWN"
                    attempt["error"] = "submission could not be confirmed"
                    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                    if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                        continue
                    return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False, "submit": False}
                query = _journal_query(row)
                outcome = {
                    "exit_code": query.get("exit_code"),
                    "job_id": resolved.get("job_id"),
                    "job_state": query.get("state"),
                    "products_verified": _coerce_exit(query.get("exit_code")) == 0,
                    "business_ok": _coerce_exit(query.get("exit_code")) == 0,
                    "verified": query.get("exit_code") is not None,
                    "adopted": True,
                    "artifact_path": query.get("artifact_path"),
                    "artifact_paths": query.get("artifact_paths"),
                }
            else:
                outcome = None
            if outcome is None:
                taken = consume_dispatch_intent(manager, safe, attempt)
                if not taken.get("ok"):
                    return {
                        "ok": False,
                        "error": taken.get("error") or "dispatch_persist_failed",
                        "task_id": safe,
                        "attempt_id": attempt["attempt_id"],
                        "created_task": False,
                        "submit": False,
                    }
                if not taken.get("consumed"):
                    attempt["status"] = "UNKNOWN"
                    attempt["error"] = "dispatch intent was already consumed"
                    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                    if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                        continue
                    return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False, "submit": False}
                if hit("after_running", step["step_id"]):
                    return {"ok": False, "crashed": crash, "task_id": safe, "attempt_id": attempt["attempt_id"], "status": "RUNNING", "created_task": False, "submit": False}
                try:
                    outcome = external({
                        "task_id": safe,
                        "step": step,
                        "unit_id": unit_id,
                        "attempt_id": attempt["attempt_id"],
                        "operation_key": attempt["operation_key"],
                        "path_id": (plan.get("decision") or {}).get("selected_path"),
                    })
                    calls += 1
                except Exception as exc:
                    query = _query_operation(scheduler, attempt["operation_key"])
                    if query.get("query_ok") is False:
                        attempt["status"] = "UNKNOWN"
                        attempt["error"] = str(exc)
                        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                        if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                            continue
                        return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False}
                    if query.get("found"):
                        outcome = {
                            "exit_code": query.get("exit_code"),
                            "job_id": query.get("job_id"),
                            "products_verified": query.get("products_verified", True),
                            "verified": True,
                            "adopted": True,
                            "artifact_path": query.get("artifact_path"),
                            "artifact_paths": query.get("artifact_paths"),
                        }
                        attempt["side_effect"] = {"job_id": query.get("job_id"), "source": "scheduler"}
                        attempt["submission_confirmed"] = True
                    elif outcome_unverified(exc):
                        attempt["status"] = "UNKNOWN"
                        attempt["error"] = str(exc)
                        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                        if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                            continue
                        return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False}
                    else:
                        attempt["status"] = "PREPARED"
                        attempt["error"] = str(exc)
                        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                        return {"ok": False, "crashed": "during_external", "task_id": safe, "attempt_id": attempt["attempt_id"], "error": str(exc), "created_task": False}
                if outcome.get("job_id") or outcome.get("submitted"):
                    attempt["side_effect"] = {
                        "job_id": outcome.get("job_id"),
                        "operation_key": attempt["operation_key"],
                        "job_json": outcome.get("job_json"),
                        "source": outcome.get("source") or "external",
                    }
                    attempt["submission_confirmed"] = bool(outcome.get("job_id"))
                    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
                    if hit("after_side_effect", step["step_id"]):
                        return {"ok": False, "crashed": crash, "task_id": safe, "attempt_id": attempt["attempt_id"], "job_id": outcome.get("job_id"), "created_task": False}
        status = _finish_attempt(manager, safe, plan, attempt, unit_id, outcome, query if query.get("found") else None)
        evidence_body = None
        if attempt.get("execution_status") in _TERMINAL:
            evidence_body = _record_evidence(manager, safe, attempt, str(attempt.get("execution_status") or status), outcome)
            attempt["evidence_id"] = evidence_body["evidence_id"]
        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
        if hit("before_cursor", step["step_id"]):
            return {"ok": False, "crashed": crash, "task_id": safe, "attempt_id": attempt["attempt_id"], "status": status, "created_task": False}
        if status == "RUNNING":
            return {"ok": False, "error": "RUNNING", "in_progress": True, "task_id": safe, "attempt": attempt, "created_task": False, "submit": False}
        if status == "UNKNOWN":
            if _park_unit(attempt, step["step_id"], unit_id, "UNKNOWN"):
                continue
            return {"ok": False, "error": "UNKNOWN", "task_id": safe, "attempt": attempt, "created_task": False, "submit": False}
        if status == "BLOCKED":
            if _park_unit(attempt, step["step_id"], unit_id, "BLOCKED"):
                continue
            return {
                "ok": False,
                "error": "BLOCKED",
                "reason": attempt.get("completion_reason") or "required output is not ready",
                "task_id": safe,
                "attempt": attempt,
                "step_id": step["step_id"],
                "unit_id": unit_id,
                "created_task": False,
                "submit": False,
                "external_calls": calls,
            }
        current_item["status"] = status
        current_item["attempt_id"] = attempt["attempt_id"]
        current_item["reason"] = outcome.get("reason") or outcome.get("detail")
        current_item["plan_revision"] = plan.get("plan_revision")
        current_item["input_identity"] = identity
        items[key] = current_item
        cursor["items"] = list(items.values())
        written = _put_cursor(manager, safe, cursor, fail=fail_cursor)
        if not written.get("ok"):
            return {"ok": False, "error": "cursor_write_failed", "task_id": safe, "attempt_id": attempt["attempt_id"], "status": status, "created_task": False}
        if status == "FAILED":
            if plan.get("unit_failure_policy") == "isolate_independent_units" and step["step_id"] in _UNIT_LOCAL:
                _skip_unit_rest(plan, unit_id, step["step_id"], items, manager, safe, identity)
                cursor["items"] = list(items.values())
                _put_cursor(manager, safe, cursor)
                continue
            _skip_following(plan, step["step_id"], items, manager, safe, identity)
            cursor["items"] = list(items.values())
            _put_cursor(manager, safe, cursor)
            return {"ok": False, "error": "step_failed", "task_id": safe, "step_id": step["step_id"], "unit_id": unit_id, "attempt_id": attempt["attempt_id"], "created_task": False}
    cursor["items"] = list(items.values())
    _put_cursor(manager, safe, cursor)
    report = [item for item in list_evidence(safe, manager=manager) if item.get("kind") == "report"]
    return {
        "ok": all(item.get("status") in {"SUCCEEDED", "SKIPPED"} for item in cursor["items"]),
        "task_id": safe,
        "plan_id": plan.get("plan_id"),
        "plan_revision": plan.get("plan_revision"),
        "created_task": False,
        "external_calls": calls,
        "scheduler_submits": int(getattr(scheduler, "submits", 0) or 0) - submits_before,
        "cursor": cursor,
        "report_evidence": report[-1] if report else None,
    }


def outcome_unverified(exc: Exception) -> bool:
    return bool(getattr(exc, "unverified", False))


def _fingerprint_request(plan: dict[str, Any]) -> dict[str, Any]:
    return dict(plan.get("fingerprint") or {})


def _work_items(plan: dict[str, Any]) -> list[tuple[dict[str, Any], str | None]]:
    units = [unit["unit_id"] for unit in plan.get("units") or []]
    rows: list[tuple[dict[str, Any], str | None]] = []
    for step in plan.get("steps") or []:
        if step.get("parallel_across_units"):
            for unit_id in units:
                rows.append((step, unit_id))
        else:
            rows.append((step, None))
    return rows


def _deps_done(step: dict[str, Any], unit_id: str | None, items: dict, plan: dict[str, Any]) -> bool:
    isolate = plan.get("unit_failure_policy") == "isolate_independent_units"
    for parent in step.get("depends_on") or []:
        parent_step = next(item for item in plan["steps"] if item["step_id"] == parent)
        allowed = {"SUCCEEDED", "SKIPPED"}
        if isolate and unit_id is None and parent_step.get("parallel_across_units"):
            allowed = {"SUCCEEDED", "SKIPPED", "FAILED"}
        if parent_step.get("parallel_across_units"):
            targets = [unit["unit_id"] for unit in plan.get("units") or []]
            if unit_id:
                targets = [unit_id]
            for target in targets:
                status = (items.get((parent, target)) or {}).get("status")
                if status not in allowed:
                    return False
        else:
            status = (items.get((parent, None)) or {}).get("status")
            if status not in {"SUCCEEDED", "SKIPPED"}:
                return False
    return True


def _latest_attempt(attempts: list[dict[str, Any]], step_id: str, unit_id: str | None, identity: str) -> dict[str, Any] | None:
    matches = [
        item for item in attempts
        if item.get("step_id") == step_id and item.get("unit_id") == unit_id and item.get("input_identity") == identity
    ]
    return matches[-1] if matches else None


def _new_attempt(plan: dict[str, Any], step: dict[str, Any], unit_id: str | None, identity: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "attempt_id": _new_id("attempt-"),
        "task_id": plan["task_id"],
        "plan_id": plan.get("plan_id"),
        "plan_revision": plan.get("plan_revision"),
        "step_id": step["step_id"],
        "unit_id": unit_id,
        "input_identity": identity,
        "status": "PENDING",
        "path_id": (plan.get("decision") or {}).get("selected_path"),
        "submission_confirmed": False,
        "created_at": utc_now(),
    }


def _query_operation(scheduler: Any, operation_key: str) -> dict[str, Any]:
    finder = getattr(scheduler, "find_operation", None)
    if not callable(finder):
        return {"query_ok": True, "found": False}
    try:
        found = finder(operation_key)
    except Exception:
        return {"query_ok": False, "found": False}
    if not isinstance(found, dict):
        return {"query_ok": True, "found": False}
    if found.get("query_ok") is False:
        return {"query_ok": False, "found": False}
    if not found.get("job_id"):
        return {"query_ok": True, "found": False}
    return {"query_ok": True, "found": True, **found}


def _skip_following(plan, step_id, items, manager, safe, identity) -> None:
    seen = False
    for step, unit_id in _work_items(plan):
        if step["step_id"] == step_id:
            seen = True
            continue
        if not seen:
            continue
        _mark_skip(items, step["step_id"], unit_id, f"skipped because {step_id} failed", plan, manager, safe, identity)


def _skip_unit_rest(plan, unit_id, step_id, items, manager, safe, identity, reason: str | None = None) -> None:
    seen = False
    text = reason or f"skipped because {unit_id} {step_id} failed"
    for step, target in _work_items(plan):
        if step["step_id"] == step_id and target == unit_id:
            seen = True
            continue
        if seen and target == unit_id:
            _mark_skip(items, step["step_id"], target, text, plan, manager, safe, identity)


def _mark_skip(items, step_id, unit_id, reason, plan, manager, safe, identity) -> None:
    key = (step_id, unit_id)
    if (items.get(key) or {}).get("status") in {"SUCCEEDED", "SKIPPED", "FAILED"}:
        return
    attempt = _new_attempt(plan, {"step_id": step_id}, unit_id, identity)
    attempt["status"] = "SKIPPED"
    attempt["reason"] = reason
    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
    items[key] = {
        "step_id": step_id,
        "unit_id": unit_id,
        "status": "SKIPPED",
        "attempt_id": attempt["attempt_id"],
        "reason": reason,
        "plan_revision": plan.get("plan_revision"),
        "input_identity": identity,
    }


def assert_fingerprint(task_id: str, request: dict[str, Any], *, manager=None) -> dict[str, Any]:
    loaded = load_plan(task_id, manager=manager)
    if not loaded.get("ok"):
        return loaded
    plan = loaded["plan"]
    if not plan.get("frozen"):
        return {"ok": False, "error": "plan_not_frozen", "task_id": plan.get("task_id")}
    current = _fingerprint(request)
    if current != plan.get("fingerprint"):
        return {"ok": False, "error": "fingerprint_changed", "task_id": plan.get("task_id"), "plan_revision": plan.get("plan_revision")}
    return {"ok": True, "task_id": plan.get("task_id"), "plan_revision": plan.get("plan_revision")}


def _dependency_block(plan: dict[str, Any], phase: str, task_id: str, manager) -> dict[str, Any] | None:
    step = next((item for item in (plan.get("steps") or []) if item.get("step_id") == phase), None)
    if not step:
        return None
    attempts = list_attempts(task_id, manager=manager)
    revision = plan.get("plan_revision")
    for dep in step.get("depends_on") or []:
        rows = [
            item for item in attempts
            if item.get("step_id") == dep and item.get("plan_revision") == revision
        ]
        if not rows or rows[-1].get("status") not in {"SUCCEEDED", "SKIPPED"}:
            return {
                "stop": True,
                "error": "dependency_blocked",
                "task_id": task_id,
                "step_id": phase,
                "depends_on": dep,
            }
    return None


def _sync_cursor_status(manager, task_id: str, plan: dict[str, Any], phase: str, unit_id: str | None, status: str, attempt_id: str | None) -> dict[str, Any]:
    if cursor_conflict(task_id, manager=manager):
        return {
            "ok": False,
            "error": "cursor_conflict",
            "detail": _CURSOR_CONFLICT_DETAIL,
            "task_id": task_id,
        }
    cursor = _cursor(manager, task_id)
    revision = plan.get("plan_revision")
    items = [dict(item) for item in (cursor.get("items") or [])]
    found = False
    for item in items:
        if item.get("step_id") == phase and item.get("unit_id") == unit_id and item.get("plan_revision") == revision:
            item["status"] = status
            item["attempt_id"] = attempt_id
            found = True
    if not found:
        items.append({
            "step_id": phase,
            "unit_id": unit_id,
            "status": status,
            "plan_revision": revision,
            "attempt_id": attempt_id,
            "input_identity": plan.get("input_identity"),
        })
    cursor["items"] = items
    cursor["plan_revision"] = revision
    cursor["plan_id"] = plan.get("plan_id")
    cursor["task_id"] = task_id
    cursor["version"] = int(cursor.get("version") or 0) + 1
    return _put_cursor(manager, task_id, cursor)


def phases_for_execution(manifest: dict[str, Any], *, manager=None) -> list[str]:
    """Top-level steps of the frozen revision. MPBS stays inside evaluate."""
    task_id = str(manifest.get("task_id") or "").strip()
    if not task_id or manifest.get("frozen_plan_revision") in (None, ""):
        return []
    loaded = load_plan(task_id, manager=manager, revision=manifest.get("frozen_plan_revision"))
    plan = loaded.get("plan") if loaded.get("ok") else None
    if not isinstance(plan, dict) or not plan.get("frozen"):
        return []
    if int(plan.get("plan_revision") or 0) != int(manifest.get("frozen_plan_revision") or 0):
        return []
    from .workflow_gate import workflow_decision

    decision = workflow_decision(plan)
    if decision.get("mode") == "frozen":
        return list(decision.get("phases") or [])
    locked = phase_order(plan)
    if locked:
        return locked
    return [
        str(step["step_id"])
        for step in plan.get("steps") or []
        if step.get("top_level") and step.get("step_id") != "evaluate.mpbs"
    ]


def ensure_frozen_plan(task_id: str, step_id: str, *, manager=None) -> dict[str, Any]:
    """Freeze the bound task's plan. Does not create a task or start execution."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    loaded = load_plan(safe, manager=manager)
    plan = loaded.get("plan") if loaded.get("ok") else None
    if isinstance(plan, dict) and plan.get("frozen"):
        known = {step.get("step_id") for step in plan.get("steps") or [] if step.get("top_level")}
        if step_id not in known:
            return {"ok": False, "error": "step_not_in_frozen_plan", "task_id": safe, "lifecycle": "BLOCKED", "created_task": False}
        return {"ok": True, "task_id": safe, "plan": plan, "created_task": False}
    if isinstance(plan, dict):
        if not (plan.get("validation") or {}).get("ok"):
            return {
                "ok": False,
                "error": "frozen_plan_required",
                "task_id": safe,
                "validation": plan.get("validation"),
                "lifecycle": "BLOCKED",
                "executes": False,
                "created_task": False,
            }
        frozen = freeze_plan(safe, manager=manager, revision=int(plan["plan_revision"]))
        if not frozen.get("ok"):
            return {**frozen, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
        return {"ok": True, "task_id": safe, "plan": frozen["plan"], "created_task": False}
    task = _read(manager, _root(manager, safe) / "task.json") or {}
    config = task.get("scientific_configuration") if isinstance(task.get("scientific_configuration"), dict) else {}
    if not config:
        return {"ok": False, "error": "frozen_plan_required", "task_id": safe, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
    inputs = config.get("user_inputs") if isinstance(config.get("user_inputs"), dict) else config
    request = standard_request(config, inputs)
    request["single_stage"] = step_id
    request["stages"] = [step_id]
    built = build_task_plan(safe, request, manager=manager, capabilities=_entry_capabilities(request))
    if not built.get("ok"):
        return {**built, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
    if not (built["plan"].get("validation") or {}).get("ok"):
        return {
            "ok": False,
            "error": "frozen_plan_required",
            "task_id": safe,
            "validation": built["plan"].get("validation"),
            "lifecycle": "BLOCKED",
            "executes": False,
            "created_task": False,
        }
    frozen = freeze_plan(safe, manager=manager, revision=int(built["plan"]["plan_revision"]))
    if not frozen.get("ok"):
        return {**frozen, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
    return {"ok": True, "task_id": safe, "plan": frozen["plan"], "created_task": False}


def claim_public_attempt(task_id: str, step_id: str, *, manager=None) -> dict[str, Any]:
    """Persist one attempt before a public tool body. An open attempt is not submitted again."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    loaded = load_plan(safe, manager=manager)
    plan = loaded.get("plan") if loaded.get("ok") else None
    if not isinstance(plan, dict) or not plan.get("frozen"):
        return {"ok": False, "error": "frozen_plan_required", "task_id": safe, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
    rows = [item for item in list_attempts(safe, manager=manager) if item.get("step_id") == step_id]
    if rows and rows[-1].get("status") in set(_OPEN) | {"UNKNOWN", "BLOCKED"}:
        status = str(rows[-1].get("status"))
        held = "UNKNOWN" if status == "UNKNOWN" else ("BLOCKED" if status == "BLOCKED" else "attempt_open")
        return {
            "ok": False,
            "error": held,
            "lifecycle": "UNKNOWN" if status == "UNKNOWN" else "BLOCKED",
            "executes": False,
            "submit": False,
            "task_id": safe,
            "attempt": rows[-1],
            "created_task": False,
        }
    gated = input_artifact_decision(plan, step_id, None, manager=manager, task_id=safe)
    if gated.get("action") != "RUN":
        return {
            "ok": False,
            "error": gated.get("action"),
            "lifecycle": gated.get("action"),
            "executes": False,
            "submit": False,
            "reason": gated.get("reason"),
            "task_id": safe,
            "created_task": False,
        }
    attempt = _new_attempt(plan, {"step_id": step_id}, None, str(plan.get("input_identity") or ""))
    attempt["operation_key"] = _operation_key(attempt)
    attempt["status"] = "PREPARED"
    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
    issued = issue_dispatch_intent(manager, safe, attempt)
    if not issued.get("ok"):
        return {**issued, "task_id": safe, "attempt": attempt, "lifecycle": "BLOCKED", "executes": False, "created_task": False}
    taken = consume_dispatch_intent(manager, safe, attempt)
    if not taken.get("ok") or not taken.get("consumed"):
        attempt["status"] = "UNKNOWN"
        attempt["error"] = taken.get("error") or "dispatch intent was already consumed"
        _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
        return {"ok": False, "error": "UNKNOWN", "lifecycle": "UNKNOWN", "executes": False, "submit": False, "task_id": safe, "attempt": attempt, "created_task": False}
    attempt["status"] = "RUNNING"
    attempt["submission_confirmed"] = False
    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
    return {"ok": True, "task_id": safe, "attempt": attempt, "lifecycle": "RUNNING", "created_task": False, "executes": False}


def drive_frozen_phase(manifest: dict[str, Any], phase: str, unit_id: str | None, *, run: Callable[[], dict[str, Any]], probe: Callable[[dict[str, Any]], dict[str, Any]] | None = None, manager=None) -> dict[str, Any]:
    """One autopilot phase under a frozen plan. Missing plans are not invented."""
    manager = _manager(manager)
    task_id = str(manifest.get("task_id") or "").strip()
    if not task_id:
        return {"stop": True, "error": "task_required"}
    loaded = load_plan(task_id, manager=manager, revision=manifest.get("frozen_plan_revision"))
    if not loaded.get("ok"):
        return {"stop": True, "error": loaded.get("error")}
    plan = loaded["plan"]
    if not plan.get("frozen") or int(plan.get("plan_revision") or 0) != int(manifest.get("frozen_plan_revision") or 0):
        return {"stop": True, "error": "plan_revision_mismatch"}
    from .workflow_gate import workflow_decision

    decision = workflow_decision(plan)
    if decision.get("mode") != "frozen":
        return {"stop": True, "error": "workflow_decision_required", "executes": False, "submit": False, "task_id": task_id}
    if cursor_conflict(task_id, manager=manager):
        return {
            "stop": True,
            "error": "cursor_conflict",
            "detail": _CURSOR_CONFLICT_DETAIL,
            "task_id": task_id,
        }
    known = {step["step_id"] for step in plan.get("steps") or [] if step.get("top_level")}
    target_unit = unit_id if phase in _UNIT_LOCAL else None
    attempts = list_attempts(task_id, manager=manager)
    prior = [
        item for item in attempts
        if item.get("step_id") == phase and item.get("unit_id") == target_unit
    ]
    if prior and prior[-1].get("status") == "SUCCEEDED":
        return {"stop": False, "result": {"ok": True, "adopted": True, "attempt_id": prior[-1]["attempt_id"], "task_id": task_id, "exit_code": prior[-1].get("exit_code")}}
    conflicted = journal_conflict_block(task_id, plan, phase, manager=manager)
    if conflicted:
        return {"stop": True, "submit": False, "executes": False, "scientific_side_effect": False, "error": "journal_ledger_conflict", "task_id": task_id, "step_id": phase}
    if prior and prior[-1].get("status") == "UNKNOWN":
        return {"stop": True, "error": "UNKNOWN", "attempt": prior[-1]}
    blocked = _dependency_block(plan, phase, task_id, manager)
    if blocked is not None and not (prior and prior[-1].get("status") in {"SUCCEEDED", "SKIPPED"}):
        return blocked
    already_confirmed = bool(prior and (
        prior[-1].get("submission_confirmed")
        or (isinstance(prior[-1].get("side_effect"), dict) and prior[-1]["side_effect"].get("job_id"))
    ))
    if phase in known and not already_confirmed:
        if prior and prior[-1].get("status") == "SKIPPED":
            return {"stop": False, "submit": False, "task_id": task_id, "result": {"ok": True, "skipped": True, "attempt_id": prior[-1].get("attempt_id"), "task_id": task_id}}
        if prior and prior[-1].get("status") == "BLOCKED":
            return {"stop": True, "error": "BLOCKED", "submit": False, "task_id": task_id}
        gated = input_artifact_decision(plan, phase, target_unit, manager=manager, task_id=task_id)
        if gated.get("action") == "SKIPPED":
            attempt = _new_attempt(plan, {"step_id": phase}, target_unit, str(plan.get("input_identity") or ""))
            attempt["status"] = "SKIPPED"
            attempt["reason"] = gated.get("reason") or "optional step input is not ready"
            _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
            _sync_cursor_status(manager, task_id, plan, phase, target_unit, "SKIPPED", attempt.get("attempt_id"))
            return {"stop": False, "result": {"ok": True, "skipped": True, "reason": attempt["reason"], "attempt_id": attempt["attempt_id"], "task_id": task_id, "submit": False}}
        if gated.get("action") in {"BLOCKED", "UNKNOWN"}:
            return {"stop": True, "error": gated.get("action"), "submit": False, "task_id": task_id, "step_id": phase, "reason": gated.get("reason")}
    if phase not in known:
        if prior and prior[-1].get("status") == "SKIPPED":
            return {"stop": False, "result": {"ok": True, "skipped": True, "reason": prior[-1].get("reason"), "attempt_id": prior[-1]["attempt_id"], "task_id": task_id}}
        attempt = _new_attempt(plan, {"step_id": phase}, target_unit, str(plan.get("input_identity") or ""))
        attempt["status"] = "SKIPPED"
        attempt["reason"] = f"{phase} is not in frozen plan revision {plan.get('plan_revision')}"
        _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
        _sync_cursor_status(manager, task_id, plan, phase, target_unit, "SKIPPED", attempt.get("attempt_id"))
        return {"stop": False, "result": {"ok": True, "skipped": True, "reason": attempt["reason"], "attempt_id": attempt["attempt_id"], "task_id": task_id, "plan_revision": plan.get("plan_revision")}}
    attempts = list_attempts(task_id, manager=manager)
    attempt = _open_attempt(attempts, phase, target_unit)
    if attempt and attempt.get("status") == "UNKNOWN":
        return {"stop": True, "error": "UNKNOWN", "attempt": attempt, "submit": False}
    if attempt is None:
        attempt = _new_attempt(plan, {"step_id": phase}, target_unit, str(plan.get("input_identity") or ""))
    prior_status = str(attempt.get("status") or "PENDING")
    prior_confirmed = bool(
        attempt.get("submission_confirmed")
        or (isinstance(attempt.get("side_effect"), dict) and attempt["side_effect"].get("job_id"))
    )
    attempt["operation_key"] = _operation_key(attempt)
    attempt["status"] = "PREPARED"
    if not prior_confirmed:
        attempt["submission_confirmed"] = False
    _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
    attempt["status"] = "RUNNING"
    if not prior_confirmed:
        attempt["submission_confirmed"] = False
    _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
    looked = probe({**attempt, "prior_status": prior_status, "prior_confirmed": prior_confirmed}) if probe else {"query_ok": True, "found": False}
    if looked.get("query_ok") is False or (prior_confirmed and not looked.get("found")):
        attempt["status"] = "UNKNOWN"
        attempt["error"] = str(looked.get("reason") or "submission could not be confirmed")
        _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
        _sync_cursor_status(manager, task_id, plan, phase, target_unit, "UNKNOWN", attempt.get("attempt_id"))
        return {"stop": True, "error": "UNKNOWN", "attempt": attempt, "submit": False}
    if looked.get("found"):
        outcome = {"exit_code": looked.get("exit_code"), "job_id": looked.get("job_id"), "verified": True, "products_verified": looked.get("products_verified", True), "adopted": True}
    else:
        issued = issue_dispatch_intent(manager, task_id, attempt)
        if not issued.get("ok"):
            return {"stop": True, "error": issued.get("error") or "dispatch_persist_failed", "submit": False, "attempt": attempt, "task_id": task_id}
        taken = consume_dispatch_intent(manager, task_id, attempt)
        if not taken.get("ok") or not taken.get("consumed"):
            attempt["status"] = "UNKNOWN"
            attempt["error"] = taken.get("error") or "dispatch intent was already consumed"
            _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
            _sync_cursor_status(manager, task_id, plan, phase, target_unit, "UNKNOWN", attempt.get("attempt_id"))
            return {"stop": True, "error": "UNKNOWN", "attempt": attempt, "submit": False, "task_id": task_id}
        from .execution_entry import science_lease

        with science_lease(manager, task_id, str(attempt["attempt_id"])) as blocked:
            if blocked:
                return {"stop": True, "error": blocked, "attempt": attempt, "lifecycle": "UNKNOWN" if blocked == "UNKNOWN" else "BLOCKED"}
            outcome = run()
        if not isinstance(outcome, dict):
            outcome = {"ok": False, "exit_code": None}
        if outcome.get("job_id"):
            attempt["side_effect"] = {"job_id": outcome.get("job_id"), "source": "phase"}
            attempt["submission_confirmed"] = True
            _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
    status = _finish_attempt(manager, task_id, plan, attempt, target_unit, outcome, looked if looked.get("found") else None)
    if attempt.get("execution_status") in _TERMINAL:
        evidence = _record_evidence(manager, task_id, attempt, str(attempt.get("execution_status")), outcome)
        attempt["evidence_id"] = evidence["evidence_id"]
    _write(manager, _attempt_path(manager, task_id, attempt["attempt_id"]), attempt)
    if status == "RUNNING":
        _sync_cursor_status(manager, task_id, plan, phase, target_unit, status, attempt.get("attempt_id"))
        return {"stop": True, "error": "RUNNING", "in_progress": True, "attempt": attempt, "result": outcome, "submit": False}
    if status == "UNKNOWN":
        _sync_cursor_status(manager, task_id, plan, phase, target_unit, status, attempt.get("attempt_id"))
        return {"stop": True, "error": "UNKNOWN", "attempt": attempt, "result": outcome, "submit": False}
    if status == "BLOCKED":
        outcome = {
            **outcome,
            "ok": False,
            "exit_code": outcome.get("exit_code"),
            "completion": "BLOCKED",
            "attempt_id": attempt["attempt_id"],
            "task_id": task_id,
            "plan_revision": plan.get("plan_revision"),
        }
        _sync_cursor_status(manager, task_id, plan, phase, target_unit, status, attempt.get("attempt_id"))
        return {"stop": True, "error": "BLOCKED", "attempt": attempt, "result": outcome, "submit": False, "executes": False}
    if status == "FAILED":
        outcome = {**outcome, "ok": False, "exit_code": outcome.get("exit_code")}
    elif status == "SUCCEEDED":
        outcome = {**outcome, "ok": True}
    synced = _sync_cursor_status(manager, task_id, plan, phase, target_unit, status, attempt.get("attempt_id"))
    if not synced.get("ok"):
        return {
            "stop": True,
            "error": synced.get("error") or "cursor_conflict",
            "detail": synced.get("detail") or _CURSOR_CONFLICT_DETAIL,
            "task_id": task_id,
            "attempt": attempt,
        }
    outcome["attempt_id"] = attempt["attempt_id"]
    outcome["task_id"] = task_id
    outcome["plan_revision"] = plan.get("plan_revision")
    return {"stop": False, "result": outcome}


def retry_step(task_id: str, step_id: str, unit_id: str | None, *, manager=None) -> dict[str, Any]:
    """Open a new attempt after a terminal failure. The step id does not change."""
    manager = _manager(manager)
    safe = _task_id(task_id)
    attempts = [item for item in list_attempts(safe, manager=manager) if item.get("step_id") == step_id and item.get("unit_id") == unit_id]
    if any(item.get("status") in _OPEN or item.get("status") == "UNKNOWN" for item in attempts):
        return {"ok": False, "error": "attempt_open", "task_id": safe}
    if not attempts or attempts[-1].get("status") != "FAILED":
        return {"ok": False, "error": "retry_not_allowed", "task_id": safe}
    loaded = load_plan(safe, manager=manager, revision=attempts[-1].get("plan_revision"))
    if not loaded.get("ok"):
        return loaded
    attempt = _new_attempt(loaded["plan"], {"step_id": step_id}, unit_id, str(attempts[-1].get("input_identity") or ""))
    attempt["status"] = "PREPARED"
    attempt["retry_of"] = attempts[-1]["attempt_id"]
    _write(manager, _attempt_path(manager, safe, attempt["attempt_id"]), attempt)
    return {"ok": True, "task_id": safe, "attempt": attempt, "step_id": step_id}


def recovery_matrix() -> list[dict[str, str]]:
    """Recovery for stages that share the frozen-plan attempt ledger.

    A manifest without ``frozen_plan_revision`` is refused. It does not adopt
    a caller ``job.json`` on its own.
    """
    shared = "frozen plan attempt ledger on the original task_id"
    rows = []
    for stage in (
        "setup", "preprocess", "benchmark", "prep_chain", "caller", "motif",
        "evaluate", "evaluate.mpbs", "genetic", "figures", "report",
        "external_evaluate", "downstream",
    ):
        rows.append({
            "stage": stage,
            "task": "task_id on the attempt and the plan revision",
            "plan": "plan_revision frozen before execute_task_plan",
            "step": stage,
            "unit": "unit_id on unit-local steps; shared steps use an empty unit",
            "attempt": "attempt_id persisted as PREPARED then RUNNING before the external call",
            "executor": "selected path local or slurm; both write the same attempt fields",
            "side_effects": "scheduler operation_key and optional job_id",
            "pre_state": "PREPARED and RUNNING files",
            "post_state": "attempt status plus evidence, then cursor.json",
            "evidence": "evidence_id; exit code required for SUCCEEDED",
            "exit_status": "missing exit code stays UNKNOWN",
            "crash_window": "after external success and before cursor replace",
            "recovery": shared,
            "retry_safety": "UNKNOWN is not retried; FAILED retry opens a new attempt",
            "remaining_risk": "a manifest without a frozen revision is refused",
        })
    return rows
