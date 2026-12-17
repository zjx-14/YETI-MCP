"""Manifest units for one autopilot run.

A unit declares inputs and config. It does not declare phases, status, or timing.
Every unit is executed by the same phase list. Overrides are applied to a copy,
so one unit cannot change another unit's config.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from .prep_chain import infer_input_kind

_PATH_KEYS = (
    "bam",
    "peaks",
    "fragments",
    "fastq_r1",
    "fastq_r2",
    "bedpe",
    "chip_bed",
    "footprint_bed",
    "calling_track",
    "barcodes",
    "barcode_map",
    "ann_table",
    "sumstats",
    "pip_bed",
    "footprint_dir",
    "naked_bam",
)
_SCALAR_KEYS = (
    "assay",
    "genome",
    "caller",
    "cell_line",
    "chroms",
    "peaks_source",
    "scope_mode",
    "method_config",
    "tf_list",
    "pre_shifted",
    "bias_source",
    "naked_bam",
    "genome_mode",
    "dataset",
    "out_name",
    "scatac_mode",
    "cell_types",
    "downsample_pct",
    "downsample_seed",
)
_PLAN_KEYS = {"assay", "genome", "caller", "dataset"}
_TOP_KEYS = {"caller", "dataset", "out_name"}
_ALLOWED = set(_SCALAR_KEYS) | {
    "unit_id",
    "inputs",
    "output_dir",
    "presentation",
    "resource_estimate",
}
_FORBIDDEN = {
    "phases",
    "stages",
    "status",
    "started_at",
    "finished_at",
    "elapsed_s",
    "elapsed_source",
    "job_id",
    "run_dir",
    "phase_results",
    "errors",
    "measured_resources",
    "result_paths",
    "figure_delivery",
    "figure_plan",
    "input_mode",
    "data_source",
}
_CALLER_PHASES = {"caller", "prep_chain", "downstream"}
_BENCHMARK_PHASES = {"benchmark", "preprocess"}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_cell_types(value: Any) -> tuple[list[str] | None, str | None]:
    """Return the declared cell types.

    ``None`` means the value was absent or blank. A blank value is not ``all``.
    ``all`` is kept only when it is the sole entry.
    """
    if value is None:
        return None, None
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if not isinstance(item, str):
                return None, "cell_types entries must be strings"
            text = item.strip()
            if text:
                parts.append(text)
    else:
        return None, "cell_types must be a string or a list of strings"
    if not parts:
        return None, None
    if any(part == "all" for part in parts) and parts != ["all"]:
        return None, "cell_types 'all' cannot be combined with named cell types"
    names: list[str] = []
    for part in parts:
        if part not in names:
            names.append(part)
    return names, None


def single_cell_type_dir(run_dir: str, cell_types: str | None) -> str | None:
    """Output directory for one named cell type.

    ``all`` and a list of several types stay at the run root. The slug rule
    matches ``drivers/scatac_pseudobulk/aggregate_fragments.py``.
    """
    names, error = normalize_cell_types(cell_types)
    if error or not names or len(names) != 1 or names[0] == "all":
        return None
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", names[0]).strip("_") or "celltype"
    return f"{run_dir}/{slug}"


def _scatac_mode(spec: dict[str, Any], manifest: dict[str, Any]) -> str:
    mode = spec.get("scatac_mode")
    if mode is None:
        mode = _parent_scalar(manifest, "scatac_mode")
    return str(mode or "").strip().lower().replace("_", "-")


def _explicit_all_cell_types(manifest: dict[str, Any]) -> bool:
    """True only when the manifest recorded an all-types confirmation."""
    user = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    if user.get("cell_types") is not None:
        return False
    if user.get("confirm_cell_types") is True:
        return True
    frozen = manifest.get("frozen_config") if isinstance(manifest.get("frozen_config"), dict) else {}
    if frozen.get("cell_types") is not None:
        return False
    confirms = frozen.get("tool_confirms") if isinstance(frozen.get("tool_confirms"), dict) else {}
    return confirms.get("confirm_cell_types") is True


def _finish_cell_types(
    spec: dict[str, Any],
    manifest: dict[str, Any],
    phases: list[str],
) -> str | None:
    """Normalize a declared list, or refuse by-celltype with no list."""
    if "cell_types" in spec:
        names, error = normalize_cell_types(spec.get("cell_types"))
        if error:
            return f"unit {spec['unit_id']}: {error}"
        overrides = spec.get("overrides")
        if names is None:
            spec.pop("cell_types", None)
            if isinstance(overrides, dict):
                overrides.pop("cell_types", None)
        else:
            spec["cell_types"] = list(names)
            if isinstance(overrides, dict) and "cell_types" in overrides:
                overrides["cell_types"] = list(names)
    if "cell_types" not in spec and "prep_chain" in phases and _scatac_mode(spec, manifest) == "by-celltype":
        if _explicit_all_cell_types(manifest):
            spec["cell_types"] = ["all"]
            return None
        return (
            f"unit {spec['unit_id']} is missing cell_types; "
            "by-celltype will not run every cell type"
        )
    return None


def _parent_paths(manifest: dict[str, Any]) -> dict[str, str]:
    frozen = manifest.get("frozen_config") if isinstance(manifest.get("frozen_config"), dict) else {}
    raw = frozen.get("paths") if isinstance(frozen.get("paths"), dict) else None
    if raw is None:
        user = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
        raw = user.get("paths") if isinstance(user.get("paths"), dict) else {}
    return {str(key): str(value) for key, value in raw.items() if _text(value)}


def _parent_scalar(manifest: dict[str, Any], key: str) -> Any:
    if key in _TOP_KEYS and _text(manifest.get(key)):
        return manifest.get(key)
    frozen = manifest.get("frozen_config") if isinstance(manifest.get("frozen_config"), dict) else {}
    if key in frozen and frozen.get(key) is not None:
        return frozen.get(key)
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    if key in plan and plan.get(key) is not None:
        return plan.get(key)
    user = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    if key in user and user.get(key) is not None:
        return user.get(key)
    return None


def _phase_names(manifest: dict[str, Any]) -> list[str]:
    raw = manifest.get("phases")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _check_inputs(spec: dict[str, Any], phases: list[str]) -> str | None:
    paths = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
    unit_id = spec.get("unit_id")
    if any(name in _CALLER_PHASES for name in phases):
        if not any(_text(paths.get(key)) for key in ("bam", "fragments", "fastq_r1", "bedpe")):
            return (
                f"unit {unit_id} is missing an input path "
                "(bam, fragments, fastq_r1, or bedpe)"
            )
    if any(name in _BENCHMARK_PHASES for name in phases) and not _text(spec.get("dataset")):
        return f"unit {unit_id} is missing dataset"
    if "external_evaluate" in phases and not (
        _text(paths.get("footprint_bed")) or _text(paths.get("bam"))
    ):
        return f"unit {unit_id} is missing footprint_bed or bam"
    if not _text(spec.get("out_name")):
        return f"unit {unit_id} is missing out_name"
    return None


def _normalize_explicit(manifest: dict[str, Any], raw: dict[str, Any], index: int) -> tuple[dict[str, Any] | None, str | None]:
    unit_id = _text(raw.get("unit_id"))
    label = unit_id or f"#{index + 1}"
    unknown = sorted(set(raw) - _ALLOWED)
    forbidden = sorted(set(raw) & _FORBIDDEN)
    if forbidden:
        return None, f"unit {label} cannot define execution field {forbidden[0]}"
    if unknown:
        return None, f"unit {label} has unsupported field {unknown[0]}"
    if not unit_id:
        return None, f"unit #{index + 1} is missing unit_id"
    if "inputs" in raw and not isinstance(raw.get("inputs"), dict):
        return None, f"unit {unit_id} inputs must be an object"
    inputs = copy.deepcopy(_parent_paths(manifest))
    for key, value in (raw.get("inputs") or {}).items():
        name = str(key).strip()
        if name not in _PATH_KEYS:
            return None, f"unit {unit_id} has unsupported input {name}"
        text = _text(value)
        if not text:
            return None, f"unit {unit_id} input {name} is empty"
        inputs[name] = text
    out_name = _text(raw.get("out_name")) or _text(_parent_scalar(manifest, "out_name"))
    output_dir = _text(raw.get("output_dir"))
    if output_dir and ("/" in output_dir or output_dir in {".", ".."}):
        return None, (
            f"unit {unit_id} output_dir is not passed to prepare_run; "
            "set a distinct out_name"
        )
    if output_dir and out_name and output_dir != out_name:
        return None, f"unit {unit_id} output_dir does not match out_name"
    if output_dir and not out_name:
        out_name = output_dir
    spec: dict[str, Any] = {
        "unit_id": unit_id,
        "out_name": out_name,
        "inputs": inputs,
        "overrides": {},
    }
    for key in _SCALAR_KEYS:
        if key == "out_name":
            if "out_name" in raw or output_dir:
                spec["overrides"]["out_name"] = out_name
            continue
        if key in raw and raw.get(key) is not None:
            spec[key] = copy.deepcopy(raw.get(key))
            spec["overrides"][key] = copy.deepcopy(raw.get(key))
        else:
            parent = _parent_scalar(manifest, key)
            if parent is not None:
                spec[key] = copy.deepcopy(parent)
    if isinstance(raw.get("presentation"), dict):
        spec["presentation"] = copy.deepcopy(raw["presentation"])
    if isinstance(raw.get("resource_estimate"), dict):
        spec["resource_estimate"] = copy.deepcopy(raw["resource_estimate"])
    error = _finish_cell_types(spec, manifest, _phase_names(manifest))
    if error:
        return None, error
    return spec, None


def default_unit_spec(manifest: dict[str, Any]) -> dict[str, Any]:
    """One unit built from the top-level manifest. No overrides."""
    out_name = _text(manifest.get("out_name")) or "run"
    spec: dict[str, Any] = {
        "unit_id": _text(manifest.get("out_name")) or "unit",
        "out_name": out_name,
        "inputs": _parent_paths(manifest),
        "overrides": {},
    }
    for key in _SCALAR_KEYS:
        if key == "out_name":
            continue
        parent = _parent_scalar(manifest, key)
        if parent is not None:
            spec[key] = copy.deepcopy(parent)
    presentation = manifest.get("presentation")
    if isinstance(presentation, dict):
        spec["presentation"] = copy.deepcopy(presentation)
    return spec


def resolve_execution_units(manifest: dict[str, Any] | None) -> tuple[list[dict[str, Any]], str | None]:
    """Return concrete unit specs, or an error. Does not start a phase."""
    manifest = manifest or {}
    if "units" not in manifest or manifest.get("units") is None:
        spec = default_unit_spec(manifest)
        error = _finish_cell_types(spec, manifest, _phase_names(manifest))
        if error:
            return [], error
        return [spec], None
    raw_units = manifest.get("units")
    if not isinstance(raw_units, list) or not raw_units:
        return [], "units must be a non-empty list"
    phases = _phase_names(manifest)
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    out_names: set[str] = set()
    for index, raw in enumerate(raw_units):
        if not isinstance(raw, dict):
            return [], f"unit #{index + 1} must be an object"
        spec, error = _normalize_explicit(manifest, raw, index)
        if error:
            return [], error
        assert spec is not None
        unit_id = str(spec["unit_id"])
        if unit_id in seen:
            return [], f"duplicate unit_id {unit_id}"
        seen.add(unit_id)
        error = _check_inputs(spec, phases)
        if error:
            return [], error
        out_name = str(spec.get("out_name") or "")
        if out_name in out_names:
            return [], f"duplicate out_name {out_name}"
        out_names.add(out_name)
        specs.append(spec)
    return specs, None


def materialize_unit(manifest: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Copy the manifest and apply one unit. The source manifest is not edited."""
    active = copy.deepcopy(manifest or {})
    active.pop("workflow_state", None)
    paths = {str(key): str(value) for key, value in (spec.get("inputs") or {}).items() if _text(value)}
    frozen = active.get("frozen_config") if isinstance(active.get("frozen_config"), dict) else {}
    frozen = dict(frozen)
    frozen["paths"] = dict(paths)
    if "naked_bam" in paths:
        frozen["naked_bam"] = paths["naked_bam"]
    frozen["input_kind"] = infer_input_kind(
        bam=paths.get("bam"),
        fragments=paths.get("fragments"),
        fastq_r1=paths.get("fastq_r1"),
    )
    user = active.get("user_inputs") if isinstance(active.get("user_inputs"), dict) else {}
    user = dict(user)
    user["paths"] = dict(paths)
    plan = active.get("request_plan") if isinstance(active.get("request_plan"), dict) else {}
    plan = dict(plan)
    for key in _SCALAR_KEYS:
        if key not in spec or spec.get(key) is None:
            continue
        value = copy.deepcopy(spec.get(key))
        if key in _TOP_KEYS or key == "out_name":
            active[key] = value
        if key in _PLAN_KEYS:
            plan[key] = value
        if key != "dataset":
            frozen[key] = value
            user[key] = value
    if isinstance(plan.get("user_inputs"), dict):
        embedded = dict(plan["user_inputs"])
        embedded["paths"] = dict(paths)
        for key in _SCALAR_KEYS:
            if key in spec and spec.get(key) is not None and key != "dataset":
                embedded[key] = copy.deepcopy(spec.get(key))
        plan["user_inputs"] = embedded
    if "presentation" in spec and isinstance(spec.get("presentation"), dict):
        active["presentation"] = copy.deepcopy(spec["presentation"])
    active["frozen_config"] = frozen
    active["user_inputs"] = user
    active["request_plan"] = plan
    active["unit_id"] = spec.get("unit_id")
    active["out_name"] = spec.get("out_name")
    return active
