"""Submit catalog benchmarks via bundled pipeline runners (parity with GitLab)."""

from __future__ import annotations

import json
import shlex
from typing import Any

from .config import DEFAULT_SLURM_CPUS, DEFAULT_SLURM_MEM, DEFAULT_SLURM_TIME, Config
from .executor import Executor
from .pipeline_paths import BUNDLED_MARKERS, resolve_pipeline_repo
from .pipeline_runner_argv import (
    command_options,
    option_choices,
    quote_forwarded_args,
    reject_unknown_choice,
    repeatable_options,
    runner_commands,
)

# Registry caller → run_<slug>_benchmark.py (shared with evaluate_mpbs).
CALLER_RUNNER_SLUG: dict[str, str] = {
    "HINT": "hint",
    "Wellington": "wellington",
    "DNase2TF": "dnase2tf",
    "Neph": "neph",
    "TOBIAS": "tobias",
    "PIQ": "piq",
    "CENTIPEDE": "centipede",
    "msCentipede": "mscentipede",
    "BinDNase": "bindnase",
    "MILLIPEDE": "millipede",
    "FLR": "flr",
    "Footprint-tools": "footprint_tools",
    "ACCESS-ATAC": "access_atac",
    "ChromBPNet": "chrombpnet",
    "scPrinter": "scprinter",
    "TraceBIND": "tracebind",
    "peaks-FIMO": "peaks_fimo",
}

PROFILE_ALIASES = {"main": "main", "scbenchmark": "scbenchmark", "bmmc": "scbenchmark", "naked": "naked"}


def runner_slug_for_caller(caller: str) -> str | None:
    from .method_identity import canonical_method_id

    key = canonical_method_id(caller) or caller
    return CALLER_RUNNER_SLUG.get(key)


_INDEPENDENT_BACKENDS = frozenset({
    "independent", "mcp", "mcp_composite", "composite", "drivers", "",
})
_PIPELINE_BACKENDS = frozenset({"pipeline", "pipeline_runner"})


def _explicit_pipeline_runner(cfg: Config, caller: str) -> tuple[bool, str | None]:
    """Compatibility path. Reached only when the pipeline backend was requested."""
    slug = runner_slug_for_caller(caller)
    if not slug:
        return False, f"no pipeline runner mapping for caller={caller!r}"
    repo = resolve_pipeline_repo(cfg)
    if not repo:
        return False, (
            "Which work directory should be used? "
            "The pipeline tree is methods/pipeline under that directory. "
            "Pass an absolute paths.pipeline_repo to use an external checkout."
        )
    return True, None


def should_use_pipeline_runner(
    cfg: Config,
    *,
    caller: str,
    use_pipeline: bool | None,
    run_gwas: bool,
) -> tuple[bool, str | None]:
    """Return (use_pipeline, reason_if_not).

    The default is the independent registry backend. ``use_pipeline=True`` or
    ``benchmark_runner_backend=pipeline`` selects the checkout runner. A failed
    independent plan does not fall through to that runner.
    """
    # run_gwas does not select a backend. The explicit pipeline runner keeps
    # its own post-motif LDSC when that path was requested.
    del run_gwas
    backend = str(getattr(cfg, "benchmark_runner_backend", "") or "").strip().lower()
    if use_pipeline is True or (use_pipeline is None and backend in _PIPELINE_BACKENDS):
        return _explicit_pipeline_runner(cfg, caller)
    if use_pipeline is False or backend in _INDEPENDENT_BACKENDS:
        label = "use_pipeline=False" if use_pipeline is False else (
            f"benchmark_runner_backend={backend or 'independent'}"
        )
        return False, label
    return False, f"unknown benchmark_runner_backend={backend!r}"


def pipeline_checkout_block(reason: str | None, use_pipeline: bool | None) -> bool:
    """True when a failed pipeline path must not continue as an MCP composite job."""
    if use_pipeline is False or not reason:
        return False
    return reason.startswith("refusing staged") or reason.startswith("live checkout")


def pipeline_sample_name(dataset: str, spec: dict[str, Any] | None) -> str:
    if spec and spec.get("pipeline_sample"):
        return str(spec["pipeline_sample"])
    return dataset


def patch_global_output_root(text: str, output_root: str) -> str:
    """Copy a live ``config.global.toml`` and change only ``[global] output_root``."""
    root = output_root if output_root.endswith("/") else output_root + "/"
    if "\n" in root or '"' in root:
        raise ValueError("output_root contains a character that cannot be written as a TOML string")
    lines = text.splitlines()
    in_global = False
    found = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_global = stripped == "[global]"
        if (
            in_global
            and not stripped.startswith("#")
            and stripped.split("=", 1)[0].strip() == "output_root"
        ):
            out.append(f'output_root = "{root}"')
            found = True
            continue
        out.append(line)
    if not found:
        raise ValueError("[global] output_root is missing from the live config.global.toml")
    body = "\n".join(out)
    if text.endswith("\n") or not body.endswith("\n"):
        body += "\n"
    return body


def inspect_live_checkout(
    cfg: Config,
    ex: Executor,
    *,
    pipeline_repo: str | None = None,
) -> dict[str, Any]:
    """Read the pipeline checkout.

    The fixed location is ``{work_dir}/methods/pipeline``. An absolute
    ``pipeline_repo`` uses that external tree instead.
    """
    from .workspace_roots import REL_METHODS_PIPELINE, fixed_or_external

    named = str(pipeline_repo or "").strip()
    if named:
        placed = fixed_or_external("", REL_METHODS_PIPELINE, external=named)
        if not placed.get("ok"):
            return placed
        source = "external"
        repo = str(placed["path"])
    else:
        source = str(getattr(cfg, "pipeline_repo_source", "yaml") or "yaml")
        repo = resolve_pipeline_repo(cfg).rstrip("/")
        if not repo:
            placed = fixed_or_external(str(cfg.runs_root or ""), REL_METHODS_PIPELINE)
            if not placed.get("ok"):
                return placed
            source = str(placed.get("source") or "workdir")
            repo = str(placed["path"])
    base = {
        "pipeline_repo": repo,
        "pipeline_repo_source": source,
    }
    missing = [rel for rel in BUNDLED_MARKERS if not ex.path_exists(f"{repo}/{rel}")]
    if missing:
        return {
            "ok": False,
            "error": f"live checkout invalid: missing {', '.join(missing)}",
            **base,
        }
    quoted = shlex.quote(repo)
    git = ex.run(
        f"git -C {quoted} rev-parse HEAD && git -C {quoted} log -1 --oneline",
        effect=False,
    )
    lines = [ln.strip() for ln in (git.stdout or "").splitlines() if ln.strip()]
    if not git.ok or not lines:
        return {
            "ok": False,
            "error": "live checkout invalid: git rev-parse failed",
            "detail": (git.stderr or git.stdout or "").strip(),
            **base,
        }
    return {
        "ok": True,
        "pipeline_commit": lines[0],
        "pipeline_commit_subject": lines[1] if len(lines) > 1 else "",
        **base,
    }


def render_output_root_patch_command(src: str, dest: str, output_root: str) -> str:
    """Remote command: copy the live TOML and change only ``[global] output_root``."""
    root = output_root if output_root.endswith("/") else output_root + "/"
    return (
        "python3 - <<'PY'\n"
        "import pathlib\n"
        f"src = pathlib.Path({src!r})\n"
        f"dest = pathlib.Path({dest!r})\n"
        f"root = {root!r}\n"
        "text = src.read_text(encoding='utf-8')\n"
        "lines = text.splitlines()\n"
        "in_global = False\n"
        "found = False\n"
        "out = []\n"
        "for line in lines:\n"
        "    stripped = line.strip()\n"
        "    if stripped.startswith('[') and stripped.endswith(']'):\n"
        "        in_global = stripped == '[global]'\n"
        "    if in_global and not stripped.startswith('#') and stripped.split('=', 1)[0].strip() == 'output_root':\n"
        "        out.append('output_root = \"%s\"' % root)\n"
        "        found = True\n"
        "        continue\n"
        "    out.append(line)\n"
        "if not found:\n"
        "    raise SystemExit('[global] output_root is missing')\n"
        "dest.parent.mkdir(parents=True, exist_ok=True)\n"
        "body = '\\n'.join(out) + '\\n'\n"
        "dest.write_text(body, encoding='utf-8')\n"
        "print(dest)\n"
        "PY"
    )


def ensure_pipeline_global_config(
    cfg: Config,
    ex: Executor,
    *,
    pipeline_repo: str | None = None,
    pipeline_runs_root: str | None = None,
) -> dict[str, Any]:
    """Write a checkout TOML outside the checkout, with output_root redirected.

    Outputs go to ``{work_dir}/runs/pipeline`` unless ``pipeline_runs_root`` is
    an absolute external directory. Other TOML keys are copied unchanged.
    """
    from .workspace_roots import REL_RUNS_PIPELINE, fixed_or_external

    info = inspect_live_checkout(cfg, ex, pipeline_repo=pipeline_repo)
    if not info.get("ok"):
        return info
    repo = str(info["pipeline_repo"]).rstrip("/")
    named_root = str(pipeline_runs_root or "").strip()
    if named_root:
        placed = fixed_or_external("", REL_RUNS_PIPELINE, external=named_root)
        if not placed.get("ok"):
            return {**info, **placed, "ok": False}
        out_root = str(placed["path"])
    else:
        out_root = str(cfg.pipeline_runs_root or "").strip().rstrip("/")
        if not out_root:
            placed = fixed_or_external(str(cfg.runs_root or ""), REL_RUNS_PIPELINE)
            if not placed.get("ok"):
                return {**info, **placed, "ok": False}
            out_root = str(placed["path"])
    if out_root == repo or out_root.startswith(repo + "/"):
        return {
            "ok": False,
            "error": "refusing to write the MCP config inside the pipeline checkout",
            **info,
        }
    src = f"{repo}/config.global.toml"
    from .config import pipeline_config_filename

    dest = f"{out_root}/{pipeline_config_filename()}"
    made = ex.mkdirs(out_root)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdir failed", **info}
    patched = ex.run(render_output_root_patch_command(src, dest, out_root))
    if not patched.ok:
        return {
            "ok": False,
            "error": patched.stderr or patched.stdout or "failed to copy live config.global.toml",
            **info,
        }
    ex.chmod_group(dest)
    return {"ok": True, "path": dest, **info}


def write_catalog_sample_toml(
    ex: Executor,
    samples_dir: str,
    *,
    sample_name: str,
    assay: str,
    bam: str,
    peaks: str,
    library_mode: str = "bulk",
) -> dict[str, Any]:
    ex.mkdirs(samples_dir)
    path = f"{samples_dir.rstrip('/')}/{sample_name}.toml"
    assay_token = assay.replace("-seq", "").replace("_", " ")
    if assay_token.lower() == "dnase-seq":
        assay_token = "DNase"
    elif assay_token.lower() == "atac-seq":
        assay_token = "ATAC"
    body = (
        f'# MCP-generated overlay for catalog run\n'
        f'name = "{sample_name}"\n'
        f'assay = "{assay_token}"\n'
        f'library_mode = "{library_mode}"\n'
        f'bam = "{bam}"\n'
        f'peaks = "{peaks}"\n'
    )
    w = ex.write_file(path, body)
    if not w.ok:
        return {"ok": False, "error": w.stderr or w.stdout}
    return {"ok": True, "path": path, "samples_dir": samples_dir}


def _string_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item) != ""]
    text = str(value)
    return [text] if text != "" else []


def build_pipeline_runner_command(
    cfg: Config,
    *,
    caller: str,
    sample_name: str | list[str] | tuple[str, ...] | None,
    samples_dir: str,
    global_config: str,
    profile: str | None = None,
    mode: str = "run",
    downsample_pct: int | None = None,
    seed: int | None = None,
    phase: str | None = None,
    hint_tool: str | None = None,
    cell_lines: list[str] | tuple[str, ...] | None = None,
    pipeline_args: list[str] | None = None,
    extra_args: list[str] | None = None,
) -> str:
    """Build ``python3 <checkout>/runners/run_*_benchmark.py <subcommand>``.

    The working directory is not the checkout. Callers run this from the
    isolated run directory so the pipeline tree stays read-only.
    """
    slug = runner_slug_for_caller(caller)
    if not slug:
        raise ValueError(f"unsupported caller for pipeline runner: {caller}")
    opts = command_options(slug, mode)
    if opts is None:
        known = runner_commands(slug) or {}
        names = ", ".join(sorted(known)) or "(none)"
        raise ValueError(
            f"runners/run_{slug}_benchmark.py has no {mode!r} command "
            f"(commands: {names})"
        )
    repo = resolve_pipeline_repo(cfg).rstrip("/")
    prof: str | None = None
    if profile is not None and str(profile).strip():
        key = str(profile).strip()
        prof = PROFILE_ALIASES.get(key.lower(), key)
    repeatable = repeatable_options(slug, mode)
    samples = _string_list(sample_name)
    if len(samples) > 1 and "--sample" not in opts:
        raise ValueError(f"{mode} does not accept --sample")
    if len(samples) > 1 and "--sample" not in repeatable:
        raise ValueError(f"{mode} does not repeat --sample")
    lines = _string_list(cell_lines)
    if lines and "--cell-line" not in opts:
        raise ValueError(f"{mode} does not accept --cell-line")
    if len(lines) > 1 and "--cell-line" not in repeatable:
        raise ValueError(f"{mode} does not repeat --cell-line")
    if phase is not None and "--phase" in opts:
        reject_unknown_choice(slug, mode, "--phase", str(phase))
    for cell_line in lines:
        reject_unknown_choice(slug, mode, "--cell-line", cell_line)
    runner = f"{repo}/runners/run_{slug}_benchmark.py"
    # tracebind_benchmark is the only exposed tool whose sbatch.py sets python3 -u.
    # scprinter_benchmark stays python3. The single-sample tool "scprinter" is
    # the one that reads tools.scprinter.python_unbuffered; this path does not call it.
    py = "python3 -u" if slug == "tracebind" else "python3"
    parts = [f"{py} {shlex.quote(runner)} {shlex.quote(mode)}"]

    def add(flag: str, value: object) -> None:
        if flag not in opts or value is None:
            return
        parts.append(f"{flag} {shlex.quote(str(value))}")

    add("--global-config", global_config)
    add("--samples-dir", samples_dir)
    for sample in samples:
        add("--sample", sample)
    add("--profile", prof)
    for cell_line in lines:
        add("--cell-line", cell_line)
    if mode == "run":
        add("--down-sampling-pct", downsample_pct)
        add("--seed", seed)
    if "--phase" in opts and mode == "run":
        add("--phase", phase)
    elif phase not in (None, "all"):
        raise ValueError(f"{mode} does not accept --phase")
    if hint_tool:
        if "--hint-tool" not in opts:
            raise ValueError(f"{mode} does not accept --hint-tool")
        add("--hint-tool", hint_tool)
    forwarded = quote_forwarded_args(
        pipeline_args, opts, repeatable=repeatable, slug=slug, mode=mode,
    )
    used = {p.split()[0] for p in parts[1:] if p.startswith("--")}
    for flag in forwarded:
        if flag.startswith("--") and flag in used and flag not in repeatable:
            raise ValueError(f"{flag} is already set by the benchmark arguments")
    parts.extend(forwarded)
    if extra_args:
        parts.extend(extra_args)
    return " ".join(parts)


def phase_for_evaluate_request(
    slug: str,
    mode: str,
    phase: str | None,
    *,
    run_evaluate: bool,
) -> str | None:
    """Map ``run_evaluate=false`` onto ``--phase caller`` only when Click allows it.

    An omitted phase stays omitted, so the runner keeps its own default.
    Runners whose ``--phase`` choices do not include ``caller`` are not given
    that token.
    """
    if mode != "run" or run_evaluate or phase not in (None, "all"):
        return phase
    spec = option_choices(slug, "run", "--phase")
    choices = spec[0] if spec else ()
    folded = {item.lower(): item for item in choices}
    if "caller" in folded:
        return folded["caller"]
    listed = ", ".join(choices) or "(none)"
    raise ValueError(
        f"{slug} run has no --phase choice 'caller' (choices: {listed}). "
        "run_evaluate=false is not forwarded as --phase caller."
    )


# sbatch.py exports SCPRINTER_BENCHMARK_PHASE only after it has accepted the
# phase into this set. "print" and "export" stay on the Click command and do
# not set the variable. "all" is the default and is not exported.
_SCPRINTER_ENV_PHASES = frozenset({"encode_cpu", "encode_gpu", "post"})

# sbatch.py uses k562_sbatch_mem for these benchmark tools when the sample
# name starts with K562. The override is applied before a scPrinter phase
# profile replaces memory.
_K562_MEM_SLUGS = frozenset({
    "neph", "tobias", "centipede", "piq", "chrombpnet", "scprinter", "footprint_tools",
})

# These benchmark tools are absent from the per-sample log tuple in sbatch.py,
# so their logs are {output_root}/{tool}/log rather than {output_root}/{tool}/{sample}/log.
_LOG_NOT_PER_SAMPLE = frozenset({"access_atac", "centipede", "footprint_tools"})


def _shell_assignment(value: str) -> str:
    if not value or any(ch in value for ch in "\n\"`$\\ \t"):
        raise ValueError("refusing to place this value in the job environment")
    return value


def runner_job_body(
    repo: str,
    runner_command: str,
    *,
    slug: str = "",
    phase: str | None = None,
    precache_workers: str | None = None,
) -> str:
    """Preamble ``sbatch.py`` puts in front of a benchmark runner.

    ``umask 002`` and the ``pipeline/.deps`` ``PYTHONPATH`` prefix apply to
    every benchmark tool. TraceBIND benchmark jobs also set
    ``PYTHONUNBUFFERED`` and run ``python3 -u``. A scPrinter benchmark phase of
    ``encode_cpu``, ``encode_gpu``, or ``post`` exports
    ``SCPRINTER_BENCHMARK_PHASE``; ``encode_cpu`` also exports
    ``SCPRINTER_PRECACHE_WORKERS``. TOBIAS benchmark jobs raise the open-file
    limit. There is no ``cd``.
    """
    root = str(repo).rstrip("/")
    if not root or any(ch in root for ch in "\n\"`$"):
        raise ValueError("pipeline repo path cannot be placed in the job environment")
    lines = ["umask 002"]
    if slug == "tracebind":
        lines.append("export PYTHONUNBUFFERED=1")
    if slug == "tobias":
        lines.append("ulimit -n 65536 2>/dev/null || true")
    ph = (phase or "").strip().lower()
    if slug == "scprinter" and ph in _SCPRINTER_ENV_PHASES:
        lines.append(f'export SCPRINTER_BENCHMARK_PHASE="{_shell_assignment(ph)}"')
        if ph == "encode_cpu":
            workers = (precache_workers or "16").strip()
            lines.append(
                f'export SCPRINTER_PRECACHE_WORKERS="{_shell_assignment(workers)}"'
            )
    deps = f"{root}/.deps"
    lines.append(f'export PYTHONPATH="{deps}${{PYTHONPATH:+:$PYTHONPATH}}"')
    lines.append(runner_command)
    return "\n".join(lines) + "\n"


def benchmark_resources_from_section(
    slug: str,
    sample_name: str,
    phase: str | None,
    values: dict[str, str],
) -> dict[str, str]:
    """Select the sbatch resource fields the benchmark layer can pass through.

    This follows the benchmark branch of ``_merged_sbatch_and_cpus`` and
    ``_apply_scprinter_benchmark_phase_sbatch``. It does not reimplement the
    global merge used for account, qos, or extra directives.
    """
    out: dict[str, str] = {}
    for src, dest in (
        ("sbatch_partition", "partition"),
        ("sbatch_cpus", "cpus"),
        ("sbatch_mem", "mem"),
        ("sbatch_time", "time"),
        ("sbatch_gres", "gres"),
    ):
        val = str(values.get(src) or "").strip().strip('"')
        if val:
            out[dest] = val
    if slug in _K562_MEM_SLUGS and str(sample_name or "").startswith("K562"):
        k562 = str(values.get("k562_sbatch_mem") or "").strip().strip('"')
        if k562:
            out["mem"] = k562
    if slug == "scprinter":
        out = _apply_scprinter_phase_resources(out, phase, values)
        workers = str(values.get("precache_workers") or "").strip().strip('"')
        if workers:
            out["precache_workers"] = workers
    return out


def _apply_scprinter_phase_resources(
    resources: dict[str, str],
    phase: str | None,
    values: dict[str, str],
) -> dict[str, str]:
    ph = (phase or "").strip().lower()
    if ph not in ("encode_cpu", "encode_gpu", "post"):
        return dict(resources)
    merged = dict(resources)
    if ph in ("encode_cpu", "post"):
        merged.pop("gres", None)
    prefix = {
        "encode_cpu": "encode_cpu_sbatch_",
        "encode_gpu": "",
        "post": "post_sbatch_",
    }[ph]
    if not prefix:
        return merged
    part = str(values.get(f"{prefix}partition") or "").strip().strip('"')
    if part:
        merged["partition"] = part
    tm = str(values.get(f"{prefix}time") or "").strip().strip('"')
    if tm:
        merged["time"] = tm
    mem = str(values.get(f"{prefix}mem") or "").strip().strip('"')
    if mem:
        merged["mem"] = mem
    cpus = str(values.get(f"{prefix}cpus") or "").strip().strip('"')
    if cpus:
        merged["cpus"] = cpus
    return merged


def original_slurm_log_paths(
    output_root: str,
    slug: str,
    sample_name: str,
    *,
    benchmark_subdir: str = "",
) -> dict[str, str]:
    """Log paths ``sbatch.py`` would pass to ``#SBATCH --output`` and ``--error``.

    ``Executor.submit`` cannot be given these paths today. Callers keep using
    ``{run_dir}/slurm.%j.out``.
    """
    root = str(output_root or "").rstrip("/")
    tool = f"{slug}_benchmark"
    sub = tool
    extra = str(benchmark_subdir or "").strip().strip("/")
    if slug in ("mscentipede", "flr") and extra:
        sub = f"{sub}/{extra}"
    leaf = str(sample_name)
    if slug in _LOG_NOT_PER_SAMPLE:
        directory = f"{root}/{sub}/log"
    else:
        directory = f"{root}/{sub}/{leaf}/log"
    stem = f"{tool}_{leaf}"
    return {
        "directory": directory,
        "stdout": f"{directory}/{stem}.%j.out",
        "stderr": f"{directory}/{stem}.%j.err",
    }


def runner_status_from_log(text: str) -> str | None:
    """Return the last ``Result:`` token written by a benchmark runner."""
    found: str | None = None
    for line in (text or "").splitlines():
        if "Result:" not in line:
            continue
        token = line.split("Result:", 1)[1].strip().split()
        if token:
            found = token[0].strip().rstrip(",")
    return found


def _exit_failed(exit_code: str | int | None) -> bool:
    if exit_code is None:
        return False
    text = str(exit_code).strip()
    if text in ("", "0", "0:0"):
        return False
    return True


def interpret_execution_state(
    *,
    slurm_state: str | None = None,
    exit_code: str | int | None = None,
    runner_status: str | None = None,
    job_accepted: bool = False,
) -> dict[str, Any]:
    """Classify a pipeline-runner job without treating exit 0 as full success.

    ``partial_skipped`` is a finished runner status that the original CLI can
    report with exit code 0. Exit 0 alone stays ``unknown``.
    """
    state = (slurm_state or "").strip()
    upper = state.upper()
    status = (runner_status or "").strip() or None
    if upper.startswith("CANCELLED"):
        name = "cancelled"
    elif _exit_failed(exit_code) or status == "failed":
        name = "failed"
    elif upper in ("RUNNING", "COMPLETING"):
        name = "running"
    elif job_accepted and upper in ("", "PENDING", "CONFIGURING"):
        name = "submitted"
    elif status == "partial_skipped":
        name = "completed_with_partial_skips"
    elif status == "ok" and not _exit_failed(exit_code):
        name = "completed_successfully"
    else:
        name = "unknown"
    return {
        "state": name,
        "slurm_state": state or None,
        "exit_code": None if exit_code is None else str(exit_code),
        "runner_status": status,
        "complete": name in ("completed_successfully", "completed_with_partial_skips"),
        "all_requested_work_completed": name == "completed_successfully",
    }


def expected_work_unit_glob(cfg: Config, slug: str, sample_name: str) -> str:
    root = str(cfg.pipeline_runs_root or "").rstrip("/")
    return f"{root}/{slug}_benchmark/{sample_name}/ds_*"


def _tool_section_from_live_config(
    ex: Executor, global_config: str, slug: str,
) -> dict[str, str]:
    """Read ``[tools.<slug>_benchmark]`` assignments from the copied live TOML."""
    header = f"[tools.{slug}_benchmark]"
    script = (
        "python3 - <<'PY'\n"
        "import pathlib\n"
        f"text = pathlib.Path({global_config!r}).read_text(encoding='utf-8')\n"
        f"header = {header!r}\n"
        "in_section = False\n"
        "for line in text.splitlines():\n"
        "    stripped = line.strip()\n"
        "    if stripped.startswith('[') and stripped.endswith(']'):\n"
        "        in_section = stripped == header\n"
        "        continue\n"
        "    if not in_section or stripped.startswith('#') or '=' not in line:\n"
        "        continue\n"
        "    key, val = line.split('=', 1)\n"
        "    print(key.strip() + '=' + val.strip().strip('\"'))\n"
        "PY"
    )
    res = ex.run(script)
    out: dict[str, str] = {}
    if not res.ok:
        return out
    for line in (res.stdout or "").splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() and val.strip():
            out[key.strip()] = val.strip()
    return out


def submit_pipeline_benchmark(
    cfg: Config,
    ex: Executor,
    *,
    caller: str,
    dataset: str,
    dataset_spec: dict[str, Any],
    bam: str,
    peaks: str,
    assay: str,
    profile: str | None,
    out_name: str,
    submit: bool,
    downsample_pct: int | None = None,
    seed: int | None = None,
    phase: str | None = None,
    mode: str = "run",
    hint_tool: str | None = None,
    pipeline_args: list[str] | None = None,
    partition: str | None = None,
    cpus: int | None = None,
    mem: str | None = None,
    time: str | None = None,
) -> dict[str, Any]:
    slug = runner_slug_for_caller(caller)
    if not slug:
        return {"ok": False, "error": f"no pipeline runner for {caller}"}

    cfg_res = ensure_pipeline_global_config(cfg, ex)
    if not cfg_res.get("ok"):
        return cfg_res
    global_config = str(cfg_res["path"])

    from .workspace_roots import run_unit_dir

    meta_dir = run_unit_dir(cfg.runs_root, f"{out_name}_pipeline")
    sample_name = pipeline_sample_name(dataset, dataset_spec)
    live_samples = f"{str(cfg_res['pipeline_repo']).rstrip('/')}/config.samples.d"
    live_sample = f"{live_samples}/{sample_name}.toml"
    if ex.path_exists(live_sample):
        samples_dir = live_samples
        samp = {"ok": True, "path": live_sample, "sample_source": "live"}
    else:
        samples_dir = f"{meta_dir}/pipeline_samples"
        samp = write_catalog_sample_toml(
            ex, samples_dir,
            sample_name=sample_name,
            assay=assay,
            bam=bam,
            peaks=peaks,
        )
        samp["sample_source"] = "overlay"
    if not samp.get("ok"):
        return {**samp, "meta_dir": meta_dir, **{k: cfg_res[k] for k in ("pipeline_repo", "pipeline_commit", "pipeline_commit_subject") if k in cfg_res}}

    try:
        inner = build_pipeline_runner_command(
            cfg,
            caller=caller,
            sample_name=sample_name,
            samples_dir=samples_dir,
            global_config=global_config,
            profile=profile,
            mode=mode,
            downsample_pct=downsample_pct,
            seed=seed,
            phase=phase,
            hint_tool=hint_tool,
            pipeline_args=pipeline_args,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "pipeline_repo": cfg_res.get("pipeline_repo"), "pipeline_commit": cfg_res.get("pipeline_commit")}

    res_body: dict[str, Any] = {
        "ok": True,
        "backend": "pipeline",
        "caller": caller,
        "dataset": dataset,
        "pipeline_sample": sample_name,
        "sample_source": samp.get("sample_source"),
        "pipeline_repo": cfg_res.get("pipeline_repo"),
        "pipeline_commit": cfg_res.get("pipeline_commit"),
        "pipeline_commit_subject": cfg_res.get("pipeline_commit_subject"),
        "pipeline_repo_source": cfg_res.get("pipeline_repo_source"),
        "global_config": global_config,
        "samples_dir": samples_dir,
        "meta_dir": meta_dir,
        "work_units_glob": expected_work_unit_glob(cfg, slug, sample_name),
        "command": inner,
        "working_directory": None,
        "working_directory_policy": "sbatch_inherited",
        "log_directory": meta_dir,
        "log_directory_policy": "executor_run_dir",
        "entrypoint": f"{str(cfg_res.get('pipeline_repo') or '').rstrip('/')}/runners/run_{slug}_benchmark.py",
        "parameters": {
            "downsample_pct": downsample_pct,
            "seed": seed,
            "phase": phase,
            "mode": mode,
            "profile": profile,
            "hint_tool": hint_tool,
            "pipeline_args": list(pipeline_args or []),
        },
        "note": (
            "Pipeline work units live under pipeline_runs_root (not meta_dir). "
            "Poll job_health(job_id) — progress in <unit>/run_metrics/. "
            "Metrics: <unit>/evaluate/metrics.json"
        ),
    }
    section = _tool_section_from_live_config(ex, global_config, slug)
    resources = benchmark_resources_from_section(slug, sample_name, phase, section)
    res_body["job_body"] = runner_job_body(
        str(cfg_res.get("pipeline_repo") or ""),
        inner,
        slug=slug,
        phase=phase,
        precache_workers=resources.get("precache_workers"),
    )
    res_body["original_slurm_logs"] = original_slurm_log_paths(
        str(cfg.pipeline_runs_root or ""),
        slug,
        sample_name,
        benchmark_subdir=section.get("benchmark_subdir") or "",
    )
    res_body["slurm_resources"] = {
        key: value for key, value in resources.items() if key != "precache_workers"
    }

    from .pipeline_readiness import assess_pipeline_execution, pipeline_submission_block
    from .request_plan import current_request_plan

    plan = current_request_plan() or {}
    genome_status = plan.get("genome_status")
    genome_confirmed = genome_status == "confirmed"
    readiness = assess_pipeline_execution(
        cfg,
        ex,
        caller=caller,
        use_pipeline=True,
        bam=bam,
        peaks=peaks,
        genome_confirmed=genome_confirmed,
        submit_intent=submit,
    )
    res_body["plan_ready"] = readiness.get("plan_ready")
    res_body["execution_ready"] = readiness.get("execution_ready")
    res_body["execution_completed"] = False
    res_body["missing"] = readiness.get("missing")
    res_body["execution_probe"] = readiness.get("execution_probe") or {}

    if not submit:
        res_body["preview"] = True
        res_body["execution_state"] = interpret_execution_state()
        return res_body

    block = pipeline_submission_block(readiness)
    if block:
        return {**res_body, **block}

    made = ex.mkdirs(meta_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout}
    from .job_scope import finalize_spec_payload, persist_job_scope
    from .request_plan import current_request_plan

    request_plan = current_request_plan() or {}
    job_stage = "caller" if phase == "caller" else "benchmark"
    merged, scope_record = finalize_spec_payload(
        res_body,
        source="pipeline_benchmark",
        request_plan=request_plan,
        job_stage=job_stage,
    )
    ex.write_file(f"{meta_dir}/pipeline_job.json", json.dumps(merged, indent=2) + "\n")
    persist_job_scope(ex, meta_dir, scope_record)
    genome_token = str(plan.get("genome") or "")
    chrom_inputs: dict[str, Any] | None = None
    if bam or peaks:
        from .genome_refs import explicit_genome_build, resolve_genome_build

        build = explicit_genome_build(genome_token) if genome_token else None
        fasta = ""
        sizes = ""
        if build:
            _resolved, fasta, sizes = resolve_genome_build(cfg, build)
        chrom_inputs = {
            "genome": build,
            "genome_confirmation": "confirmed" if genome_confirmed and build else "missing",
            "bam": bam,
            "peaks": peaks,
            "fasta": fasta,
            "chrom_sizes": sizes,
            "caller": caller,
            "require_reference": bool(build),
        }
        ex.write_file(
            f"{meta_dir}/spec.json",
            json.dumps({
                "stage": job_stage,
                "chromosome_inputs": chrom_inputs,
            }, indent=2) + "\n",
        )
    part = partition or resources.get("partition") or cfg.execution.slurm.partition
    from .chromosome_gate import refuse_submit

    remote_refused = refuse_submit(ex, meta_dir, execution=str(res_body.get("job_body") or ""))
    if remote_refused:
        return {**res_body, **remote_refused, "submitted": False, "executed": False}
    if getattr(getattr(ex, "cfg", None), "mode", "") == "ssh":
        ex._chromosome_gate_done = meta_dir
    from .execution_entry import scientific_submit_block

    blocked_lifecycle = scientific_submit_block()
    if blocked_lifecycle:
        return {
            **res_body,
            "ok": False,
            "submitted": False,
            "executed": False,
            "executes": False,
            "lifecycle": "UNKNOWN" if blocked_lifecycle == "UNKNOWN" else "BLOCKED",
            "error": blocked_lifecycle,
        }
    sub, job_id = ex.submit(
        run_dir=meta_dir,
        job_name=f"mcp_{slug}"[:32],
        inner_cmd=str(res_body["job_body"]),
        partition=part,
        cpus=int(cpus if cpus is not None else resources.get("cpus") or DEFAULT_SLURM_CPUS),
        mem=str(mem or resources.get("mem") or DEFAULT_SLURM_MEM),
        time=str(time or resources.get("time") or DEFAULT_SLURM_TIME),
        gres=resources.get("gres") or None,
    )
    if not sub.ok or not job_id:
        return {
            **res_body,
            "ok": False,
            "execution_state": interpret_execution_state(),
            "error": sub.stderr or sub.stdout or "submit failed",
        }
    ex.chmod_group(meta_dir)
    res_body["job_id"] = job_id
    res_body["execution_state"] = interpret_execution_state(
        job_accepted=True, slurm_state="PENDING",
    )
    res_body["scheduler"] = cfg.execution.scheduler
    res_body["run_dir"] = meta_dir
    res_body["next"] = (
        f"job_health(job_id={job_id!r}, run_dir={meta_dir!r}) — "
        f"when finished, inspect {res_body['work_units_glob']}"
    )
    return res_body
