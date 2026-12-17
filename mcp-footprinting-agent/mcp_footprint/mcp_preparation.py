"""Independent preparation plans executed through the T5.1 profile.

Stage order comes from ``plan_prep_chain``. Driver flags are the defaults of
the existing MCP driver scripts. Caller, motif, and evaluation stages are
recorded and not given commands.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .bam_layout_plan import normalize_bam_layout
from .config import REPO_ROOT
from .derived_resources import (
    DerivedError,
    IndexExecution,
    bind_generation_plan,
    conflicting_existing_paths,
    describe_dataset,
    generate_derived_index,
    inspect_derived_index,
)
from .mcp_datasets import (
    DatasetError,
    PreparedInput,
    execution_file_store,
    load_dataset_manifest,
    require_dataset,
    validate_user_input,
)
from .mcp_execution import McpDryRun, McpExecutionError, dry_run_mcp_execution, resolve_mcp_execution
from .prep_chain import plan_prep_chain

_DATASET_MANIFEST = REPO_ROOT / "config" / "mcp_datasets.yaml"
_PREP_ENTRY = REPO_ROOT / "runtime" / "mcp_prep_entry.sh"

_DEFERRED = frozenset({"prepare_run", "caller", "motif", "motif_import", "evaluate"})
_GENOME_SIZE = {"hg38": "hs", "hg19": "hs", "mm10": "mm", "mm39": "mm"}

# Values copied from the existing driver scripts, not new scientific choices.
DRIVER_DEFAULTS = {
    "deaminase_mapq_min": "30",
    "pseudocutsite_min_coverage": "10",
    # bam_layout_plan.py: the validated pseudocutsite BAM is single-end.
    "pseudocutsite_paired_end": "0",
    "peaks_qvalue": "0.05",
    "scatac_min_cells": "50",
    "scatac_paired_end": "1",
    "bedpe_min_cells": "50",
}


def _resolve_fragment_mode(prepared: PreparedInput, mode: str | None) -> tuple[str | None, str]:
    """Choose a fragment mode only when the existing tools already name it."""
    if prepared.input_kind not in ("fragments", "bedpe"):
        return mode, ""
    requested = (mode or "").strip().lower().replace("_", "-")
    if requested == "by-celltype":
        raise PrepError(
            "mode=by-celltype is not available on the independent preparation path. "
            "run_scatac_pseudobulk accepts barcode_map; this tool does not.",
            field="mode",
        )
    if requested and requested not in ("library", "merge-all"):
        raise PrepError(
            f"Unknown scATAC mode {mode!r}. Supported here: library, merge-all.",
            field="mode",
        )
    if requested == "library" and "barcodes" not in prepared.files:
        raise PrepError(
            "mode=library requires a barcode whitelist. "
            "The planner does not fall through to merge-all.",
            field="mode",
        )
    if requested:
        return requested, "Caller selected this mode explicitly."
    if "barcodes" in prepared.files:
        return "library", (
            "Benchmark scATAC preparation uses mode=library "
            "(docs/prep_chain_benchmark_parity.md; prep_chain.py). "
            "run_scatac_pseudobulk suggests library when barcodes are present "
            "and refuses to default to merge-all. The flag is passed explicitly."
        )
    raise PrepError(
        "scATAC mode is not selected. The benchmark path is library and requires "
        "barcodes. Pass mode='library' with barcodes, or mode='merge-all' explicitly. "
        "merge-all is not selected automatically.",
        field="mode",
    )


def _resolve_pseudocutsite_layout(bam_layout: str | None) -> str:
    if bam_layout is None or not str(bam_layout).strip():
        return "single"
    layout = normalize_bam_layout(bam_layout)
    if layout not in ("single", "paired"):
        raise PrepError(
            "bam_layout must be single or paired. The validated pseudocutsite "
            "layout is single.",
            field="bam_layout",
        )
    return layout


class PrepError(ValueError):
    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass
class AddressLayout:
    id: str
    mode: str
    ssh_host: str
    execution_root: str
    input_dir: str
    output_dir: str
    partition: str
    cpus: int
    mem: str
    time: str
    container_runtime: str = "none"
    container_image: str = ""
    container_digest: str | None = None
    tools: dict[str, dict[str, str]] = field(default_factory=dict)
    chrom_sizes: str = ""
    bwa_index: str = ""
    blacklist: str = ""


@dataclass
class PreparationPlan:
    prepared: PreparedInput
    downsample_pct: int
    downsample_seed: int
    mode: str | None
    mode_reason: str
    bam_layout: str
    steps: list[dict[str, Any]]
    warnings: list[str]

    def step(self, name: str) -> dict[str, Any]:
        for item in self.steps:
            if item["mcp_stage"] == name:
                return item
        raise PrepError(f"Preparation plan has no stage {name!r}.", field="stage")


def plan_preparation(
    prepared: PreparedInput,
    *,
    caller: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    mode: str | None = None,
    bam_layout: str | None = None,
) -> PreparationPlan:
    if not prepared.genome:
        raise PrepError(
            "Genome assembly is not specified. Provide genome before preparation.",
            field="genome",
        )
    mode, mode_reason = _resolve_fragment_mode(prepared, mode)
    layout = _resolve_pseudocutsite_layout(bam_layout)
    chain = plan_prep_chain(
        assay=prepared.assay,
        caller=caller,
        input_kind=prepared.input_kind,
        downsample_pct=downsample_pct,
        downsample_seed=downsample_seed,
    )
    if chain.get("ok") is False:
        raise PrepError(str(chain.get("error") or "This input was not routed."), field="assay")
    peaks_supplied = "peaks" in prepared.files
    bam_token = Path(prepared.files["bam"]).name if "bam" in prepared.files else ""
    steps: list[dict[str, Any]] = []
    for raw in chain["steps"]:
        stage = str(raw["mcp_stage"])
        if stage in _DEFERRED:
            steps.append({**raw, "status": "deferred", "reason": "Caller and downstream stages stay on T5.3."})
            continue
        if stage == "pseudocutsite" and not peaks_supplied:
            steps.append({
                **raw,
                "status": "blocked",
                "reason": (
                    "run_pseudocutsite.sh requires --peaks. Peaks were not supplied. "
                    "MACS2 is not moved ahead of this stage."
                ),
            })
            continue
        if stage in ("peaks", "peaks_optional") and not peaks_supplied and not bam_token:
            steps.append({
                **raw,
                "status": "blocked",
                "reason": (
                    "Peak calling after a multi-sample pseudobulk has no single BAM. "
                    "Pass mode=library or supply peaks. --call-peaks stays 0."
                ),
            })
            continue
        if stage in ("peaks", "peaks_optional") and peaks_supplied:
            steps.append({
                **raw,
                "status": "supplied",
                "reason": "Using the supplied peak file. MACS2 is not run.",
                "output": prepared.files["peaks"],
            })
            continue
        args = _stage_args(
            stage, prepared, downsample_pct, downsample_seed, mode, bam_token, layout,
        )
        if stage == "deaminase_prep":
            bam_token = "@output/deaminase_prep/filtered.bam"
        elif stage == "pseudocutsite":
            bam_name = (
                "pseudo_cutsite.paired.bam" if layout == "paired" else "pseudo_cutsite.bam"
            )
            bam_token = f"@output/pseudocutsite/{bam_name}"
        elif stage == "downsample":
            bam_token = "@output/downsample/downsampled.bam"
        elif stage == "scatac_pseudobulk" and mode == "library":
            bam_token = "@output/scatac_pseudobulk/pseudo_bulk.paired.bam"
        elif stage == "bedpe_pseudobulk" and mode == "library":
            bam_token = "@output/bedpe_pseudobulk/pseudo_bulk.paired.bam"
        steps.append({**raw, "status": "ready", "args": args})
    return PreparationPlan(
        prepared=prepared,
        downsample_pct=downsample_pct,
        downsample_seed=downsample_seed,
        mode=mode,
        mode_reason=mode_reason,
        bam_layout=layout,
        steps=steps,
        warnings=list(chain["warnings"]),
    )


def dry_run_preparation(
    plan: PreparationPlan,
    addresses: list[AddressLayout],
    *,
    address_id: str | None = None,
    stage: str | None = None,
) -> list[McpDryRun]:
    if not addresses:
        raise PrepError("At least one execution address is required.", field="addresses")
    selected_address = next((item for item in addresses if item.id == (address_id or addresses[0].id)), None)
    if selected_address is None:
        raise PrepError(f"Address {address_id!r} is not in this preparation request.", field="address")
    selected = [item for item in plan.steps if item["status"] == "ready" and (stage is None or item["mcp_stage"] == stage)]
    blocked = [item for item in plan.steps if item["status"] == "blocked" and (stage is None or item["mcp_stage"] == stage)]
    if blocked:
        raise PrepError(blocked[0]["reason"], field=blocked[0]["mcp_stage"])
    if stage is not None and not selected:
        raise PrepError(f"Stage {stage!r} has no independent preparation command.", field="stage")
    runs: list[McpDryRun] = []
    chosen = selected_address.id
    for item in selected:
        _require_stage_resources(item["mcp_stage"], selected_address)
        document = _execution_document(plan, item, addresses, chosen)
        try:
            profile = resolve_mcp_execution(document)
            runs.append(dry_run_mcp_execution(profile, address_id=chosen))
        except McpExecutionError as exc:
            raise PrepError(str(exc), field=item["mcp_stage"]) from exc
    return runs


def _stage_args(
    stage: str,
    prepared: PreparedInput,
    pct: int,
    seed: int,
    mode: str | None,
    bam_token: str,
    layout: str,
) -> list[str]:
    files = prepared.files
    rel = {role: Path(path).name for role, path in files.items()}
    if stage == "deaminase_prep":
        return [
            "--stage", "deaminase_prep",
            "--fastq-r1", rel["fastq_r1"],
            "--fastq-r2", rel["fastq_r2"],
            "--mapq-min", DRIVER_DEFAULTS["deaminase_mapq_min"],
        ]
    if stage == "pseudocutsite":
        if not bam_token:
            raise PrepError("pseudocutsite has no BAM from the previous stage.", field="bam")
        return [
            "--stage", "pseudocutsite",
            "--bam", bam_token,
            "--peaks", rel["peaks"],
            "--min-coverage", DRIVER_DEFAULTS["pseudocutsite_min_coverage"],
            "--paired-end", "1" if layout == "paired" else "0",
        ]
    if stage == "downsample":
        if not bam_token:
            raise PrepError("downsample has no BAM.", field="bam")
        return [
            "--stage", "downsample",
            "--bam", bam_token,
            "--pct", str(pct),
            "--seed", str(seed),
        ]
    if stage in ("peaks", "peaks_optional"):
        gsize = _GENOME_SIZE.get(prepared.genome)
        if gsize is None:
            raise PrepError(
                f"No MACS2 genome-size is declared for {prepared.genome}. "
                "Provide hg19, hg38, mm10, or mm39.",
                field="genome",
            )
        if not bam_token:
            raise PrepError("peak calling has no BAM.", field="bam")
        return [
            "--stage", "peaks",
            "--bam", bam_token,
            "--assay", prepared.assay,
            "--genome-size", gsize,
            "--qvalue", DRIVER_DEFAULTS["peaks_qvalue"],
        ]
    if stage == "scatac_pseudobulk":
        args = [
            "--stage", "scatac_pseudobulk",
            "--fragments", rel["fragments"],
            "--mode", str(mode),
            "--min-cells", DRIVER_DEFAULTS["scatac_min_cells"],
            "--paired-end", DRIVER_DEFAULTS["scatac_paired_end"],
            "--assay", prepared.assay,
            "--call-peaks", "0",
        ]
        if "barcodes" in rel:
            args.extend(["--barcodes", rel["barcodes"]])
        return args
    if stage == "bedpe_pseudobulk":
        args = [
            "--stage", "bedpe_pseudobulk",
            "--bedpe", rel["bedpe"],
            "--mode", str(mode),
            "--min-cells", DRIVER_DEFAULTS["bedpe_min_cells"],
            "--assay", prepared.assay,
            "--call-peaks", "0",
        ]
        return args
    raise PrepError(f"No independent command is defined for stage {stage}.", field="stage")


def _execution_document(
    plan: PreparationPlan,
    step: dict[str, Any],
    addresses: list[AddressLayout],
    selected: str,
) -> dict[str, Any]:
    tools = _tools_for(step["mcp_stage"])
    return {
        "mcp_execution": {
            "selected_address": selected,
            "task": {
                "name": "mcp-prep",
                "entrypoint": "bin/mcp_prep_entry.sh",
                "args": list(step["args"]),
                "env": {"MCP_SAMPLE": plan.prepared.sample},
                "required_tools": tools,
            },
            "addresses": {
                item.id: _address_body(item, plan.prepared.sample, tools)
                for item in addresses
            },
        }
    }


def _require_stage_resources(stage: str, address: AddressLayout) -> None:
    if stage == "deaminase_prep" and not address.bwa_index:
        raise PrepError(
            f"Address {address.id} has no bwa_index for deaminase_prep. "
            "Install the BWA index on this address. Other addresses are not modified.",
            field=address.id,
        )
    if stage in ("scatac_pseudobulk", "bedpe_pseudobulk") and not address.chrom_sizes:
        raise PrepError(
            f"Address {address.id} has no chrom_sizes for {stage}.",
            field=address.id,
        )


def _tools_for(stage: str) -> list[str]:
    if stage == "deaminase_prep":
        return ["fastp", "bwa", "samtools"]
    if stage in ("scatac_pseudobulk", "bedpe_pseudobulk"):
        return ["bedtools", "samtools"]
    if stage in ("peaks", "peaks_optional"):
        return ["macs2", "samtools"]
    return ["samtools"]


def _address_body(address: AddressLayout, sample: str, tools: list[str]) -> dict[str, Any]:
    del sample
    declared = {}
    for name in tools:
        if name not in address.tools:
            raise PrepError(
                f"Address {address.id} does not declare tool {name}. "
                "Other addresses are unchanged.",
                field=address.id,
            )
        declared[name] = address.tools[name]
    env = {}
    if address.chrom_sizes:
        env["MCP_CHROM_SIZES"] = address.chrom_sizes
    if address.bwa_index:
        env["MCP_BWA_INDEX"] = address.bwa_index
    if address.blacklist:
        env["MCP_BLACKLIST"] = address.blacklist
    body: dict[str, Any] = {
        "mode": address.mode,
        "ssh_host": address.ssh_host,
        "execution_root": address.execution_root,
        "config_file": f"{address.execution_root}/config/mcp_execution.yaml",
        "input_dir": address.input_dir,
        "output_dir": address.output_dir,
        "partition": address.partition,
        "cpus": address.cpus,
        "mem": address.mem,
        "time": address.time,
        "container_runtime": address.container_runtime,
        "tools": declared,
    }
    if address.container_runtime != "none":
        body["container_image"] = address.container_image
        if address.container_digest:
            body["container_digest"] = address.container_digest
    if env:
        body["env"] = env
    return body


def _address_backend(raw: dict[str, Any]) -> tuple[str, str]:
    """Omitted mode stays local. SSH is used only when mode is explicitly ssh."""
    host = str(raw.get("ssh_host") or "").strip()
    stated = raw.get("mode")
    if stated is None or not str(stated).strip():
        if host:
            raise PrepError(
                "Address mode is omitted but ssh_host is set. "
                "Set mode to ssh or local. An omitted mode stays local and does not open SSH.",
                field="mode",
            )
        return "local", ""
    mode = str(stated).strip().lower()
    if mode not in ("local", "ssh"):
        raise PrepError(
            f"Address mode must be local or ssh, got {mode!r}.",
            field="mode",
        )
    if mode == "ssh" and not host:
        raise PrepError(
            "SSH address has no ssh_host. Refusing to contact a default host.",
            field="ssh_host",
        )
    if mode == "local" and host:
        raise PrepError(
            "ssh_host must be empty when mode is local.",
            field="ssh_host",
        )
    return mode, host


def address_from_mapping(raw: dict[str, Any]) -> AddressLayout:
    if not isinstance(raw, dict):
        raise PrepError("Each address must be an object.", field="addresses")
    tools = raw.get("tools") or {}
    if not isinstance(tools, dict):
        raise PrepError("address.tools must be an object.", field="tools")
    mode, ssh_host = _address_backend(raw)
    return AddressLayout(
        id=str(raw.get("id") or ""),
        mode=mode,
        ssh_host=ssh_host,
        execution_root=str(raw.get("execution_root") or ""),
        input_dir=str(raw.get("input_dir") or ""),
        output_dir=str(raw.get("output_dir") or ""),
        partition=str(raw.get("partition") or ""),
        cpus=int(raw.get("cpus") or 0),
        mem=str(raw.get("mem") or ""),
        time=str(raw.get("time") or ""),
        container_runtime=str(raw.get("container_runtime") or "none"),
        container_image=str(raw.get("container_image") or ""),
        container_digest=raw.get("container_digest") or None,
        tools={str(name): dict(spec) for name, spec in tools.items()},
        chrom_sizes=str(raw.get("chrom_sizes") or ""),
        bwa_index=str(raw.get("bwa_index") or ""),
        blacklist=str(raw.get("blacklist") or ""),
    )


def dataset_availability(dataset_id: str) -> dict[str, Any]:
    """Classify manifest files. Does not download, generate, or stat a remote host."""
    dataset = require_dataset(load_dataset_manifest(_DATASET_MANIFEST), dataset_id)
    return describe_dataset(dataset)


def generate_dataset_index(
    *,
    dataset_id: str,
    role: str,
    address: dict[str, Any],
    runner: Any = None,
    benchmark_input: str = "",
    install_input: str = "",
    clock: Any = None,
) -> dict[str, Any]:
    """Generate one derived index on one address.

    Dry-run and prepare_run do not call this. A validated index does not make
    the rest of the dataset ready. The output path is the selected address
    input directory plus the manifest filename. Benchmark-cache and install
    paths are not substituted; if more than one of those files already exists
    at a different path, generation stops.
    """
    base = {
        "ok": False,
        "action": "generate_dataset_index",
        "downloaded": False,
        "generated": False,
        "submitted": False,
        "executed": False,
        "dataset_ready": False,
        "dataset_id": dataset_id,
        "role": role,
        "status": "failed",
    }
    try:
        dataset = require_dataset(load_dataset_manifest(_DATASET_MANIFEST), dataset_id)
        selected = address_from_mapping(address)
    except (DatasetError, PrepError, ValueError) as exc:
        base["status"] = "unsupported"
        base["error"] = str(exc)
        return base
    item = next((candidate for candidate in dataset.files if candidate.role == role), None)
    if item is None or item.acquisition != "generate":
        base["status"] = "unsupported"
        base["error"] = f"{dataset.id} role {role!r} is not a derived index."
        return base
    plans = bind_generation_plan(
        dataset,
        address_id=selected.id,
        input_dir=selected.input_dir,
        tools=selected.tools,
    )
    plan = next((candidate for candidate in plans if candidate["role"] == role), None)
    if plan is None or plan.get("status") != "planned":
        base["status"] = "unsupported"
        base["error"] = (plan or {}).get("reason") or f"No generation plan for {role}."
        base["generation"] = plans
        return base
    conflict = conflicting_existing_paths({
        "address_input": str(plan["input_path"]),
        "benchmark_input": benchmark_input,
        "install_input": install_input,
    })
    if conflict:
        base["status"] = "conflict"
        base["error"] = (
            "More than one existing file matches this resource. "
            "No path was selected."
        )
        base["paths"] = conflict
        return base
    parent = next(candidate for candidate in dataset.files if candidate.role == item.derived_from)
    tool_name = str(plan["tool"])
    tool_path = str((selected.tools.get(tool_name) or {}).get("path") or "")
    try:
        execution = _index_execution(selected)
    except DerivedError as exc:
        base["status"] = "unsupported"
        base["error"] = str(exc)
        return base
    base["sample"] = dataset.sample
    base["assay"] = dataset.assay
    base["genome"] = dataset.genome
    base["input_path"] = plan["input_path"]
    base["output_path"] = plan["output_path"]
    base["primary_role"] = parent.role
    try:
        created = generate_derived_index(
            generator=item.generator,
            input_path=plan["input_path"],
            output_path=plan["output_path"],
            dataset_id=dataset.id,
            sample=dataset.sample,
            genome=dataset.genome,
            tool_path=tool_path,
            runner=runner,
            clock=clock,
            execution=execution,
        )
    except DerivedError as exc:
        base["status"] = _generation_status(exc)
        base["error"] = str(exc)
        base["runtime_state"] = inspect_derived_index(
            plan["input_path"], plan["output_path"], index_format=item.index_format,
        )
        return base
    reused = bool(created.get("reused"))
    return {
        **base,
        "ok": True,
        "status": "validated" if reused else "generated",
        "generated": not reused,
        "executed": not reused,
        "validated": True,
        "dataset_ready": False,
        "reused": reused,
        "provenance_path": created.get("provenance_path", ""),
        "runtime_state": inspect_derived_index(
            plan["input_path"], plan["output_path"], index_format=item.index_format,
        ),
    }


def _index_execution(address: AddressLayout) -> IndexExecution:
    runtime = (address.container_runtime or "none").strip().lower()
    if runtime in ("", "none", "host"):
        return IndexExecution(runtime="host")
    if runtime not in ("docker", "apptainer"):
        raise DerivedError(
            f"Unsupported execution runtime {address.container_runtime!r}.",
            field="runtime",
        )
    if not address.container_image:
        raise DerivedError(
            "Container execution requires an already configured image. No image was pulled.",
            field="image",
        )
    return IndexExecution(
        runtime=runtime,
        image=address.container_image,
        digest=str(address.container_digest or ""),
    )


def _generation_status(exc: DerivedError) -> str:
    text = str(exc)
    if exc.field in {"runtime", "image", "generator", "output"} or "CSI" in text:
        return "unsupported"
    if "does not exist" in text:
        return "missing_input"
    if "provenance" in text or "changed" in text:
        return "stale_provenance"
    return "failed"


def independent_preparation_report(
    *,
    selected_address: str,
    addresses: list[dict[str, Any]],
    sample: str = "",
    assay: str = "",
    genome: str = "",
    dataset_id: str | None = None,
    bam: str | None = None,
    bam_index: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    fragments_index: str | None = None,
    barcodes: str | None = None,
    fastq_r1: str | None = None,
    fastq_r2: str | None = None,
    bedpe: str | None = None,
    mode: str | None = None,
    bam_layout: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    caller: str | None = None,
) -> dict[str, Any]:
    """Dry-run only. Does not download, create directories, exec drivers, or submit."""
    base = {
        "ok": False,
        "action": "dry_run",
        "downloaded": False,
        "generated": False,
        "submitted": False,
        "executed": False,
        "selected_address": selected_address,
    }
    try:
        layouts = [address_from_mapping(item) for item in addresses]
        if dataset_id:
            return _dataset_dry_run(base, dataset_id, layouts, selected_address)
        selected_for_inputs = next((item for item in layouts if item.id == selected_address), None)
        if selected_for_inputs is None:
            base["error"] = f"Address {selected_address!r} is not in this preparation request."
            return base
        file_store = execution_file_store(selected_for_inputs.mode, selected_for_inputs.ssh_host)
        prepared = validate_user_input(
            sample=sample,
            assay=assay,
            genome=genome or None,
            bam=bam,
            bam_index=bam_index,
            peaks=peaks,
            fragments=fragments,
            fragments_index=fragments_index,
            barcodes=barcodes,
            fastq_r1=fastq_r1,
            fastq_r2=fastq_r2,
            bedpe=bedpe,
            store=file_store,
        )
        plan = plan_preparation(
            prepared,
            caller=caller,
            downsample_pct=downsample_pct,
            downsample_seed=downsample_seed,
            mode=mode,
            bam_layout=bam_layout,
        )
        runs = dry_run_preparation(plan, layouts, address_id=selected_address)
    except (PrepError, DatasetError, McpExecutionError, ValueError) as exc:
        base["error"] = str(exc)
        return base
    stages = []
    for step, run in zip(
        [item for item in plan.steps if item["status"] == "ready"],
        runs,
    ):
        command = _print_driver_command(run, step["args"])
        stages.append({
            "stage": step["mcp_stage"],
            "order": step["order"],
            "status": "ready",
            "args": step["args"],
            "driver_command": command,
            "input_dir": run.resolved_paths and dict(run.resolved_paths).get("input_dir"),
            "output_dir": dict(run.resolved_paths).get("output_dir"),
            "sbatch_script": run.sbatch_script,
        })
    for step in plan.steps:
        if step["status"] == "ready":
            continue
        stages.append({
            "stage": step["mcp_stage"],
            "order": step["order"],
            "status": step["status"],
            "reason": step.get("reason", ""),
        })
    stages.sort(key=lambda item: item["order"])
    selected = next(item for item in layouts if item.id == selected_address)
    return {
        **base,
        "ok": True,
        "input_source": "user",
        "sample": prepared.sample,
        "assay": prepared.assay,
        "genome": prepared.genome,
        "mode": plan.mode,
        "mode_reason": plan.mode_reason,
        "bam_layout": plan.bam_layout,
        "resources": _resource_status(selected, file_store),
        "output_directory": _output_directory(selected, file_store),
        "execution_host": file_store.host,
        "filesystem": "remote" if file_store.remote else "local",
        "stages": stages,
        "downloaded": False,
        "generated": False,
        "submitted": False,
        "executed": False,
        "other_address_ids": [item.id for item in layouts if item.id != selected_address],
    }


def _dataset_dry_run(
    base: dict[str, Any],
    dataset_id: str,
    layouts: list[AddressLayout],
    selected_address: str,
) -> dict[str, Any]:
    """Plan dataset acquisition on one address. Does not download or generate."""
    dataset = require_dataset(load_dataset_manifest(_DATASET_MANIFEST), dataset_id)
    availability = describe_dataset(dataset)
    selected = next((item for item in layouts if item.id == selected_address), None)
    if selected is None:
        base["error"] = f"Address {selected_address!r} is not in this preparation request."
        base["dataset"] = availability
        return base
    plans = bind_generation_plan(
        dataset,
        address_id=selected.id,
        input_dir=selected.input_dir,
        tools=selected.tools,
    )
    for plan in plans:
        if plan.get("status") != "planned":
            continue
        plan["runtime_state"] = inspect_derived_index(
            plan["input_path"],
            plan["output_path"],
            index_format=str(plan.get("index_format") or ""),
        )
    availability["generation"] = plans
    availability["sbatch_scripts"] = []
    base["dataset"] = availability
    base["input_source"] = f"dataset:{dataset.id}"
    base["other_address_ids"] = [item.id for item in layouts if item.id != selected.id]
    blocked = list(availability["blocked_roles"])
    blocked.extend(item["role"] for item in plans if item["status"] == "blocked")
    if blocked:
        reasons = [item.get("reason", "") for item in plans if item["status"] == "blocked"]
        detail = "; ".join(reason for reason in reasons if reason)
        base["error"] = (
            f"Dataset {dataset.id} is blocked: {', '.join(blocked)}."
            + (f" {detail}" if detail else "")
        )
        return base
    if not plans:
        base["error"] = (
            f"Dataset {dataset.id} has downloadable files, but dry-run does not "
            "download them or build a preparation command from remote files."
        )
        base["unsupported"] = ["dataset_download", "dataset_preparation"]
        return base
    base["ok"] = True
    base["note"] = (
        "Index generation is planned for the selected address only. "
        "Dry-run did not download, generate, validate, or submit."
    )
    return base


def _resource_status(address: AddressLayout, store: Any | None = None) -> list[dict[str, Any]]:
    rows = []
    remote = bool(store is not None and getattr(store, "remote", False) and address.mode == "ssh")
    for name, path in (
        ("bwa_index", address.bwa_index),
        ("chrom_sizes", address.chrom_sizes),
        ("blacklist", address.blacklist),
    ):
        row: dict[str, Any] = {
            "name": name,
            "path": path,
            "status": "configured" if path else "missing",
            "remote_existence_checked": False,
        }
        if remote and path:
            status = store.status(path) if hasattr(store, "status") else store.executor.probe_paths([path])[path]
            row["remote_existence_checked"] = True
            row["host"] = store.host
            row["state"] = status.state
            row["detail"] = status.detail
            row["status"] = status.state
        rows.append(row)
    return rows


def _output_directory(address: AddressLayout, store: Any) -> dict[str, Any]:
    """Report the address output directory without creating it."""
    path = str(address.output_dir or "").strip()
    if not path:
        return {"status": "unspecified", "path": None, "created": False}
    if address.mode != "ssh" or not getattr(store, "remote", False):
        return {"status": "configured", "path": path, "created": False, "checked_on": "local_config_only"}
    status = store.executor.probe_paths([path])[path]
    return {
        "status": status.state,
        "path": path,
        "host": store.host,
        "kind": status.kind,
        "detail": status.detail,
        "created": False,
    }


def _print_driver_command(run: McpDryRun, args: list[str]) -> str:
    env = os.environ.copy()
    env.update(dict(run.environment))
    completed = subprocess.run(
        ["bash", str(_PREP_ENTRY), "--print-only", *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if completed.returncode != 0:
        raise PrepError(completed.stderr.strip() or "preparation entrypoint failed", field="command")
    return completed.stdout.strip()
