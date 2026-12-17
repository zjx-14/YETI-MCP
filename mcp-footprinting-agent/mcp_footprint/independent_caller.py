"""Plan shipped footprint callers on the independent registry backend.

The planner renders ``registry/tools.yaml`` through the existing job builder.
It does not import a pipeline package, call ``runners/run_*``, or treat a
missing image as a reason to use the pipeline checkout.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import Config

SHIPPED_CALLERS: tuple[str, ...] = (
    "HINT",
    "TOBIAS",
    "Wellington",
    "DNase2TF",
    "Neph",
    "Footprint-tools",
    "ChromBPNet",
    "ACCESS-ATAC",
    "scPrinter",
    "PIQ",
    "CENTIPEDE",
    "BinDNase",
    "MILLIPEDE",
    "msCentipede",
    "FLR",
    "TRAIL",
    "TraceBIND",
)

_FORBIDDEN = (
    "runners/run_",
    "pipeline/.deps",
    "/benchmark_pipeline",
    "config.global.toml",
    "config.samples.d",
)

_SCRIPT_RE = re.compile(r"\{drivers\}/(\S+)")
_SOURCE_DRIVERS = Path(__file__).resolve().parents[1] / "drivers"


def source_drivers_dir() -> Path:
    return _SOURCE_DRIVERS


def _command_text(entry: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for command in entry.get("commands") or []:
        if isinstance(command, dict):
            texts.append(str(command.get("run") or ""))
        else:
            texts.append(str(command))
    return texts


def script_rels(entry: dict[str, Any]) -> list[str]:
    rels: list[str] = []
    for text in _command_text(entry):
        for match in _SCRIPT_RE.findall(text):
            rel = match.strip("'\"")
            if rel.endswith((".sh", ".py", ".R")) and rel not in rels:
                rels.append(rel)
    return rels


def image_names(cfg: Config, entry: dict[str, Any]) -> list[str]:
    names: list[str] = []
    container = entry.get("container") or {}
    sif = str((container.get("apptainer") or {}).get("sif") or "").strip()
    if sif:
        names.append(sif)
    helpers = getattr(cfg, "helper_images", None) or {}
    for command in entry.get("commands") or []:
        if not isinstance(command, dict):
            continue
        image = str(command.get("image") or "").strip()
        if not image or image == "self":
            continue
        helper = helpers.get(image) or {}
        helper_sif = str((helper.get("apptainer") or {}).get("sif") or "").strip()
        if helper_sif and helper_sif not in names:
            names.append(helper_sif)
    return names


def _present(path: Path) -> bool:
    return path.is_file()


def _spec_field(spec: Any, name: str, default: Any = None) -> Any:
    if isinstance(spec, dict):
        return spec.get(name, default)
    return getattr(spec, name, default)


_MISSING_INPUT = re.compile(r"Missing required input '([^']+)'")


def missing_input_keys(entry: dict[str, Any], spec: Any, params: dict[str, Any] | None) -> list[str]:
    """Required inputs that are empty. A warning alone does not make the plan fail."""
    required = [str(key) for key in ((entry.get("inputs") or {}).get("required") or [])]
    found: list[str] = []
    if params is not None:
        for key in required:
            if key in params and not str(params.get(key) or "").strip():
                found.append(key)
    for warning in _spec_field(spec, "warnings", []) or []:
        match = _MISSING_INPUT.search(str(warning))
        if not match:
            continue
        key = match.group(1)
        if params is not None and str(params.get(key) or "").strip():
            continue
        if key not in found:
            found.append(key)
    return found


def _shipped_vendor_rels(entry: dict[str, Any]) -> list[str]:
    """Vendor directories shipped beside a driver. Presence is an execution-host fact."""
    rels: list[str] = []
    for rel in script_rels(entry):
        vendor = Path(rel).parent / "vendor"
        if (_SOURCE_DRIVERS / vendor).is_dir() and str(vendor) not in rels:
            rels.append(str(vendor))
    return rels


def image_host_paths(cfg: Config, entry: dict[str, Any]) -> list[tuple[str, str]]:
    """(image name, path the execution host would have to show). Does not stat the path."""
    containers = str(getattr(getattr(cfg, "execution", None), "containers_dir", "") or "").strip()
    rows: list[tuple[str, str]] = []
    for name in image_names(cfg, entry):
        if Path(name).is_absolute():
            rows.append((name, name))
        elif containers:
            rows.append((name, str(Path(containers) / name)))
        else:
            rows.append((name, name))
    return rows


def execution_targets(
    cfg: Config,
    entry: dict[str, Any],
    spec: Any,
    params: dict[str, Any] | None,
    *,
    scan_command: bool = False,
) -> list[tuple[str, str]]:
    """Paths the execution host must answer for. Container mount points are excluded."""
    from .readiness import _is_container_destination

    rows: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(label: str, path: str) -> None:
        text = str(path or "").strip()
        if not text or text in seen or _is_container_destination(cfg, text):
            return
        seen.add(text)
        rows.append((label, text))

    if params:
        required = [str(key) for key in ((entry.get("inputs") or {}).get("required") or [])]
        for key in required:
            value = str(params.get(key) or "").strip()
            if value.startswith("/") or value.startswith("."):
                add(key, value)
    drivers = str(getattr(cfg, "drivers_dir", "") or "").strip()
    if drivers:
        add("drivers_dir", drivers)
        for rel in script_rels(entry):
            add(f"script:{rel}", str(Path(drivers) / rel))
        for rel in _shipped_vendor_rels(entry):
            add(f"vendor:{rel}", str(Path(drivers) / rel))
    outdir = str(_spec_field(spec, "output_dir", "") or "").strip()
    if outdir:
        add("output_parent", str(Path(outdir).parent))
    for name, path in image_host_paths(cfg, entry):
        add(f"image:{name}", path)
    if scan_command:
        command = str(_spec_field(spec, "inner_cmd", "") or "")
        for raw in re.findall(r"/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+", command):
            if ":" in raw:
                continue
            match = raw
            if match.startswith("/app/"):
                continue
            if match.endswith(".") and not re.search(r"\.[A-Za-z0-9]{2,12}$", match):
                match = match.rstrip(".")
            if not match:
                continue
            add(f"path:{match}", match)
    return rows


def observe_execution_host(executor: Any, paths: list[str]) -> dict[str, str] | None:
    """Ask the execution host. A missing probe is unknown, not a local filesystem hit."""
    probe = getattr(executor, "probe_paths", None)
    if not callable(probe):
        return None
    ordered = list(dict.fromkeys(str(path) for path in paths if str(path or "").strip()))
    try:
        raw = probe(ordered)
    except Exception:
        return {path: "transport_error" for path in ordered}
    if not isinstance(raw, dict):
        return {path: "unprobed" for path in ordered}
    states: dict[str, str] = {}
    for path in ordered:
        status = raw.get(path)
        if status is None:
            states[path] = "unprobed"
        elif isinstance(status, str):
            states[path] = status or "unprobed"
        else:
            states[path] = str(getattr(status, "state", "") or "unprobed")
    return states


def host_states_from_probe(
    mode: str,
    probed: dict[str, str] | None,
    local_files: dict[str, bool] | None = None,
) -> dict[str, str] | None:
    """Use the execution-host probe. A local exists map is not evidence in any mode."""
    del mode, local_files
    if probed is None:
        return None
    return dict(probed)


def assess_on_executor(
    cfg: Config,
    caller: str,
    entry: dict[str, Any],
    spec: Any,
    executor: Any,
    *,
    genome_confirmed: bool | None,
    params: dict[str, Any] | None = None,
    scan_command: bool = False,
) -> dict[str, Any]:
    """Assess one caller from executor facts. Local snapshots are not consulted."""
    mode = str(getattr(getattr(cfg, "execution", None), "mode", "") or "local")
    runtime = str(getattr(getattr(cfg, "execution", None), "container_runtime", "") or "")
    targets = execution_targets(cfg, entry, spec, params, scan_command=scan_command)
    observed = host_states_from_probe(
        mode, observe_execution_host(executor, [path for _, path in targets]),
    )
    if observed is None:
        host_states = None
        image_states = None
        output_ready = None
    else:
        host_states = {}
        image_states = {}
        parent_states: list[str] = []
        for label, path in targets:
            state = observed.get(path, "unprobed")
            if label.startswith("image:"):
                image_states[label.split(":", 1)[1]] = state
            elif label == "output_parent":
                parent_states.append(state)
                host_states[path] = state
            else:
                host_states[path] = state
        output_ready = bool(parent_states) and all(state == "present" for state in parent_states)
    drivers_state = "unprobed"
    if host_states is not None:
        drivers_host = str(getattr(cfg, "drivers_dir", "") or "").strip()
        if drivers_host:
            drivers_state = host_states.get(drivers_host, "unprobed")
    image_path_map: dict[str, str] = {}
    for name, path in image_host_paths(cfg, entry):
        if name:
            image_path_map[name] = path
    from .execution_probe import probe_execution_environment

    probe = probe_execution_environment(
        cfg,
        executor,
        image_host_paths=image_path_map,
        drivers_host_state=drivers_state,
    )
    bind_override = getattr(executor, "container_bind_visible", None)
    if bind_override is True:
        container_bind_visible: bool | None = True
    elif bind_override is False:
        container_bind_visible = False
    else:
        container_bind_visible = probe.get("container_bind_visible")
    result = assess_independent_caller(
        cfg, caller, entry, spec,
        genome_confirmed=genome_confirmed,
        params=params,
        host_states=host_states,
        image_states=image_states,
        execution_mode=mode,
        container_runtime=runtime,
        container_bind_visible=container_bind_visible,
        output_ready=output_ready,
        scan_command=scan_command,
    )
    result["execution_probe"] = probe
    return result


def submission_block(assessment: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse a launch when the plan cannot run. Never switches the caller or backend."""
    if assessment.get("plan_ready") and assessment.get("execution_ready"):
        return None
    if assessment.get("plan_ready"):
        error = (
            assessment.get("execution_error")
            or assessment.get("error")
            or "execution is not ready"
        )
    else:
        error = assessment.get("error") or "plan is not ready"
    return {
        "ok": False,
        "submitted": False,
        "executed": False,
        "execution_completed": False,
        "plan_ready": bool(assessment.get("plan_ready")),
        "execution_ready": False,
        "error": error,
        "missing": list(assessment.get("missing") or []),
        "missing_inputs": list(assessment.get("missing_inputs") or []),
        "backend": "independent",
    }


def assess_independent_caller(
    cfg: Config,
    caller: str,
    entry: dict[str, Any],
    spec: Any,
    *,
    genome_confirmed: bool | None = None,
    params: dict[str, Any] | None = None,
    host_states: dict[str, str] | None = None,
    image_states: dict[str, str] | None = None,
    execution_mode: str = "",
    container_runtime: str = "",
    container_bind_visible: bool | None = None,
    output_ready: bool | None = None,
    scan_command: bool = False,
) -> dict[str, Any]:
    """Separate a buildable plan from a caller that is allowed to run.

    ``plan_ready`` means the registry command resolves to driver scripts in this
    checkout and does not name the pipeline checkout. Missing scientific inputs
    stay listed; they do not by themselves make the plan unbuildable.

    ``execution_ready`` is true only when this call also has the required
    inputs, a confirmed genome when one is required, execution-host resources,
    the declared container, a verified container bind, and a usable output
    parent. Host facts come from the caller. A local ``Path.exists`` result is
    not a substitute, and a present host path does not prove a bind inside
    the container. Nothing here downloads an image or selects another caller.
    """
    command = str(_spec_field(spec, "inner_cmd", "") or "")
    forbidden = [marker for marker in _FORBIDDEN if marker in command]
    repo = str(getattr(cfg, "pipeline_repo", "") or "").strip()
    if repo and repo in command:
        forbidden.append(f"pipeline_repo:{repo}")
    drivers = Path(str(getattr(cfg, "drivers_dir", "") or "").strip() or _SOURCE_DRIVERS)
    scripts = script_rels(entry)
    missing_scripts = [
        rel for rel in scripts
        if not _present(_SOURCE_DRIVERS / rel) and not _present(drivers / rel)
    ]
    plan_ready = not forbidden and not missing_scripts
    if forbidden:
        error = (
            "independent command still references the pipeline checkout: "
            + ", ".join(forbidden)
        )
    elif missing_scripts:
        error = "independent caller script missing: " + ", ".join(missing_scripts)
    else:
        error = ""

    missing_inputs = missing_input_keys(entry, spec, params)
    targets = execution_targets(cfg, entry, spec, params, scan_command=scan_command)
    gaps: list[str] = [f"input:{key}" for key in missing_inputs]
    if genome_confirmed is False:
        gaps.append("genome confirmation")
    missing_images: list[str] = []
    if host_states is None or image_states is None:
        gaps.append("execution host was not probed")
    else:
        outdir = str(_spec_field(spec, "output_dir", "") or "").strip().rstrip("/")
        for label, path in targets:
            if label == "output_parent" or label.startswith("image:"):
                continue
            norm = str(path or "").rstrip("/")
            if label.startswith("path:") and outdir and (
                norm == outdir or norm.startswith(outdir + "/")
            ):
                continue
            state = host_states.get(path, "unprobed")
            if state != "present":
                gaps.append(f"{label} is {state} on the execution host: {path}")
        declared = image_names(cfg, entry)
        if not declared:
            gaps.append("no container image is declared for this caller")
        for name in declared:
            state = image_states.get(name, "unprobed")
            if state != "present":
                missing_images.append(name)
                gaps.append(f"container {name} is {state} on the execution host")
        runtime = (container_runtime or "").strip().lower()
        if runtime not in {"docker", "apptainer"}:
            gaps.append("container runtime is not docker or apptainer")
        elif container_bind_visible is not True:
            gaps.append(
                "container bind visibility was not verified on the execution environment"
            )
        if output_ready is not True:
            gaps.append("output directory is not ready on the execution host")
    execution_ready = plan_ready and not gaps
    outputs = entry.get("outputs") or {}
    return {
        "backend": "independent",
        "caller": caller,
        "pipeline_checkout_used": False,
        "forbidden_markers": forbidden,
        "missing_scripts": missing_scripts,
        "missing_images": missing_images,
        "missing_inputs": missing_inputs,
        "missing": gaps,
        "plan_ready": plan_ready,
        "execution_ready": execution_ready,
        "execution_completed": False,
        "execution_mode": execution_mode,
        "error": error,
        "execution_error": "" if not plan_ready else "; ".join(gaps),
        "inputs": entry.get("inputs") or {},
        "outputs": outputs,
        "assays": list(entry.get("assays") or []),
        "compute": entry.get("compute"),
        "default_mem": entry.get("default_mem"),
        "scientific_equivalence": "not_run",
    }
