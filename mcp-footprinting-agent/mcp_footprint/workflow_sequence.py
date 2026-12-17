"""Order several rendered stages into one job. This module does not import the MCP server."""

from __future__ import annotations

import re
import shlex

from .runs import JobSpec


def slurm_seconds(value: str) -> int:
    """Parse the subset of SLURM time syntax used by registry/config specs."""
    days, clock = (value.split("-", 1) if "-" in value else ("0", value))
    parts = [int(x) for x in clock.split(":")]
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours, minutes, seconds = 0, parts[0], parts[1]
    else:
        hours, minutes, seconds = parts[0], 0, 0
    return int(days) * 86400 + hours * 3600 + minutes * 60 + seconds


def slurm_time(seconds: int) -> str:
    """Format seconds without losing SLURM durations longer than one day."""
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    clock = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{days}-{clock}" if days else clock


def memory_bytes(value: str) -> int:
    """Comparable byte count for the simple K/M/G/T memory values in the registry."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\s*", str(value), re.I)
    if not match:
        return 0
    scale = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    return int(float(match.group(1)) * scale[match.group(2).upper()])


def sequential_workflow(name: str, stages: list[tuple[str, JobSpec]]) -> JobSpec:
    """Combine independently rendered stages into one failure-aware job.

    Submitting separate jobs in a Python loop does not order their execution:
    SLURM and the detached backend may start all of them at once. One composite
    command gives both backends the same contract: a stage starts only after the
    previous stage exited zero, and the workflow's exit code is the failing
    stage's exit code.
    """
    if not stages:
        raise ValueError("a sequential workflow needs at least one stage")

    commands: list[str] = []
    warnings: list[str] = []
    images: list[dict[str, str | None]] = []
    files: dict[str, str] = {}
    for label, spec in stages:
        commands.append(f"echo {shlex.quote(f'[benchmark] stage={label} start')}")
        commands.append(f"( {spec.inner_cmd} )")
        if label == "annotation" and spec.output_dir:
            gate = (
                "python3 -c \"import json,sys; from pathlib import Path; "
                "p=Path(sys.argv[1])/'annotation'/'annotation_manifest.json'; "
                "body=json.loads(p.read_text()) if p.is_file() else {}; "
                "status=str(body.get('status') or ''); "
                "ok={'ok','partial','not_applicable','reused'}; "
                "sys.exit(0 if status in ok else 3)\""
            )
            commands.append(f"{gate} {shlex.quote(spec.output_dir)}")
        warnings.extend(f"{label}: {warning}" for warning in spec.warnings)
        files.update(spec.files)
        for image in spec.images:
            if image.get("ref") and not any(i.get("ref") == image.get("ref") for i in images):
                images.append(dict(image))

    gpu_spec = next((spec for _label, spec in stages if spec.gres), None)
    max_mem = max((spec.mem for _label, spec in stages), key=memory_bytes)
    total_time = sum(slurm_seconds(spec.time) for _label, spec in stages)
    first, last = stages[0][1], stages[-1][1]
    return JobSpec(
        stage="benchmark", caller=first.caller, job_name=f"fp_bench_{name.lower()}",
        inner_cmd=" && \\\n".join(commands),
        partition=(gpu_spec.partition if gpu_spec else first.partition),
        cpus=max(spec.cpus for _label, spec in stages), mem=max_mem,
        time=slurm_time(total_time), gres=(gpu_spec.gres if gpu_spec else None),
        warnings=warnings, output_dir=last.output_dir,
        image_ref=first.image_ref, image_pull=first.image_pull,
        images=images, files=files,
    )
