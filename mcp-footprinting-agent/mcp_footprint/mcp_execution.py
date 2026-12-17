"""MCP-owned execution profile and dry-run Slurm job generation.

The profile resolves only the ``mcp_execution`` document supplied by the caller.
It does not read ``paths.pipeline_repo``, the Pipeline checkout, Pipeline TOML,
``pipeline/.deps``, or ``/benchmark_pipeline``.

``dry_run_mcp_execution`` builds the job body that ``Executor.submit`` writes
to ``job.sbatch`` before ``sbatch --parsable``. It does not call ``Executor``
and it does not invoke ``sbatch``. ``submit_mcp_execution`` is the execution
path: it passes that same body to an ``Executor`` the caller already holds.
T5.1 does not submit jobs by itself.

The ``#SBATCH`` layout in ``render_sbatch_script`` matches ``Executor.submit``.
``Executor.submit`` also prefixes ``sbatch`` with a live CPU-cap ``--hold``
check. That prefix depends on ``squeue`` and is applied only inside
``Executor.submit``, so the dry-run script does not include it.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

_PIPELINE_MARKERS = (
    "/benchmark_pipeline",
    ".deps",
    "runners/run_",
    "config.global.toml",
    "config.samples.d",
    "sbatch.py",
)

_FORBIDDEN_SPEC_KEYS = frozenset({
    "pipeline_repo",
    "pipeline_repo_staged",
    "pipeline_repo_source",
    "benchmark_runner_backend",
})

_PROFILE_KEYS = frozenset({"selected_address", "task", "addresses"})
_TASK_KEYS = frozenset({"name", "entrypoint", "args", "env", "required_tools"})
_ADDRESS_KEYS = frozenset({
    "mode",
    "ssh_host",
    "execution_root",
    "config_file",
    "input_dir",
    "output_dir",
    "partition",
    "cpus",
    "mem",
    "time",
    "gres",
    "account",
    "container_runtime",
    "container_image",
    "container_digest",
    "tools",
    "env",
})
_TOOL_KEYS = frozenset({"path", "version"})

_RESERVED_ENV = frozenset({
    "MCP_PROFILE",
    "MCP_ADDRESS_ID",
    "MCP_EXECUTION_ROOT",
    "MCP_RUNTIME_ENTRYPOINT",
    "MCP_EXECUTION_CONFIG",
    "MCP_INPUT_DIR",
    "MCP_OUTPUT_DIR",
    "MCP_RUN_DIR",
    "MCP_CONTAINER_RUNTIME",
    "MCP_CONTAINER_IMAGE",
})

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DOCKER_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}$")


class McpExecutionError(ValueError):
    """The MCP execution profile is incomplete or points at the Pipeline runtime."""

    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class McpToolDecl:
    name: str
    path: str
    version: str


@dataclass(frozen=True)
class McpTaskSpec:
    """Shared task contract. Address files must not override these values."""

    name: str
    entrypoint: str
    args: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    required_tools: tuple[str, ...]


@dataclass(frozen=True)
class McpAddress:
    """One independently executable address. Paths are local to this address."""

    id: str
    mode: str
    ssh_host: str
    execution_root: str
    config_file: str
    input_dir: str
    output_dir: str
    partition: str
    cpus: int
    mem: str
    time: str
    gres: str | None
    account: str | None
    container_runtime: str
    container_image: str
    container_digest: str | None
    tools: tuple[McpToolDecl, ...]
    env: tuple[tuple[str, str], ...]

    def tool(self, name: str) -> McpToolDecl | None:
        for item in self.tools:
            if item.name == name:
                return item
        return None


@dataclass(frozen=True)
class McpExecutionProfile:
    selected_address: str
    task: McpTaskSpec
    addresses: tuple[McpAddress, ...]

    def address(self, address_id: str) -> McpAddress:
        for item in self.addresses:
            if item.id == address_id:
                return item
        known = ", ".join(item.id for item in self.addresses) or "(none)"
        raise McpExecutionError(
            f"mcp_execution address {address_id!r} is not registered. "
            f"Registered addresses: {known}.",
            field="mcp_execution.selected_address",
        )


@dataclass(frozen=True)
class ReadinessReport:
    address_id: str
    ok: bool
    failures: tuple[str, ...]


@dataclass(frozen=True)
class CompatibilityReport:
    compatible: bool
    infrastructure_differences: tuple[str, ...]
    compatibility_conflicts: tuple[str, ...]


@dataclass(frozen=True)
class McpDryRun:
    """Exact script ``Executor.submit`` would send, plus the kwargs it would take."""

    address_id: str
    mode: str
    ssh_host: str
    job_name: str
    run_dir: str
    partition: str
    cpus: int
    mem: str
    time: str
    gres: str | None
    account: str | None
    environment: tuple[tuple[str, str], ...]
    resolved_paths: tuple[tuple[str, str], ...]
    inner_cmd: str
    sbatch_script: str

    def executor_submit_kwargs(self) -> dict[str, Any]:
        return {
            "run_dir": self.run_dir,
            "job_name": self.job_name,
            "inner_cmd": self.inner_cmd,
            "partition": self.partition,
            "cpus": self.cpus,
            "mem": self.mem,
            "time": self.time,
            "gres": self.gres,
        }


def load_mcp_execution_document(path: str | Path) -> dict[str, Any]:
    """Read an MCP execution YAML file. This does not call ``load_config``."""
    source = Path(path)
    if not source.is_file():
        raise McpExecutionError(
            f"MCP execution file does not exist: {source}. "
            "Pass the path of an mcp_execution YAML document.",
            field="mcp_execution",
        )
    loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise McpExecutionError(
            f"{source} must contain a YAML mapping with an mcp_execution key.",
            field="mcp_execution",
        )
    return loaded


def resolve_mcp_execution(document: Mapping[str, Any]) -> McpExecutionProfile:
    """Resolve ``document['mcp_execution']``. Other top-level keys are ignored."""
    if not isinstance(document, Mapping) or "mcp_execution" not in document:
        raise McpExecutionError(
            "mcp_execution is required. Supply an MCP-owned execution document. "
            "This resolver does not read a Pipeline checkout or its TOML files.",
            field="mcp_execution",
        )
    spec = document["mcp_execution"]
    if not isinstance(spec, Mapping):
        raise McpExecutionError(
            "mcp_execution must be a mapping.",
            field="mcp_execution",
        )
    _reject_forbidden(spec, "mcp_execution")
    _reject_unknown(spec, _PROFILE_KEYS, "mcp_execution")
    task = _parse_task(spec.get("task"), "mcp_execution.task")
    addresses = _parse_addresses(spec.get("addresses"), task)
    selected = _plain(spec.get("selected_address"), "mcp_execution.selected_address")
    profile = McpExecutionProfile(
        selected_address=selected,
        task=task,
        addresses=addresses,
    )
    profile.address(selected)
    return profile


def assess_address_readiness(address: McpAddress, task: McpTaskSpec) -> ReadinessReport:
    """Readiness of one address against the shared task. No other address is consulted."""
    failures: list[str] = []
    declared = {item.name for item in address.tools}
    for name in task.required_tools:
        tool = address.tool(name)
        if tool is None:
            failures.append(
                f"{address.id} does not declare required tool {name!r}. "
                "Declare tools.<name>.path and tools.<name>.version on this address."
            )
            continue
        if name not in declared:
            failures.append(f"{address.id} is missing tool {name!r}.")
    if address.container_runtime != "none" and not address.container_image:
        failures.append(
            f"{address.id} container_runtime is {address.container_runtime} "
            "but container_image is empty."
        )
    if address.mode == "ssh" and not address.ssh_host:
        failures.append(f"{address.id} mode is ssh but ssh_host is empty.")
    return ReadinessReport(
        address_id=address.id,
        ok=not failures,
        failures=tuple(failures),
    )


def compare_address_compatibility(profile: McpExecutionProfile) -> CompatibilityReport:
    """Compare declared toolchain compatibility. Resource differences are infrastructure."""
    infrastructure: list[str] = []
    conflicts: list[str] = []
    addresses = profile.addresses
    for index, left in enumerate(addresses):
        for right in addresses[index + 1:]:
            infrastructure.extend(_infrastructure_diffs(left, right))
            conflicts.extend(_compatibility_conflicts(left, right, profile.task))
    return CompatibilityReport(
        compatible=not conflicts,
        infrastructure_differences=tuple(infrastructure),
        compatibility_conflicts=tuple(conflicts),
    )


def render_sbatch_script(
    *,
    run_dir: str,
    job_name: str,
    inner_cmd: str,
    partition: str,
    cpus: int,
    mem: str,
    time: str,
    gres: str | None = None,
) -> str:
    """Reproduce the ``job.sbatch`` body written by ``Executor.submit``."""
    log_out = f"{run_dir}/slurm.%j.out"
    log_err = f"{run_dir}/slurm.%j.err"
    gres_line = f"#SBATCH --gres={gres}\n" if gres else ""
    return (
        "#!/bin/bash\n"
        f"#SBATCH --job-name={job_name}\n"
        f"#SBATCH --partition={partition}\n"
        f"#SBATCH --cpus-per-task={cpus}\n"
        f"#SBATCH --mem={mem}\n"
        f"#SBATCH --time={time}\n"
        f"{gres_line}"
        f"#SBATCH --output={log_out}\n"
        f"#SBATCH --error={log_err}\n"
        "set -euo pipefail\n"
        f"{inner_cmd}\n"
    )


def dry_run_mcp_execution(
    profile: McpExecutionProfile,
    *,
    address_id: str | None = None,
) -> McpDryRun:
    """Build the job body for one address. Does not submit and does not create files."""
    selected_id = address_id or profile.selected_address
    address = profile.address(selected_id)
    readiness = assess_address_readiness(address, profile.task)
    if not readiness.ok:
        detail = "; ".join(readiness.failures)
        raise McpExecutionError(
            f"Address {selected_id!r} is not ready for MCP execution: {detail}",
            field=f"mcp_execution.addresses.{selected_id}",
        )
    return _build_dry_run(profile.task, address, profile.addresses)


def submit_mcp_execution(profile: McpExecutionProfile, executor: Any, *, address_id: str | None = None):
    """Submit the dry-run body through an existing Executor. Does not build a second command."""
    plan = dry_run_mcp_execution(profile, address_id=address_id)
    from .chromosome_gate import refuse_submit

    kwargs = plan.executor_submit_kwargs()
    refused = refuse_submit(executor, kwargs["run_dir"], execution=kwargs["inner_cmd"])
    if refused:
        raise McpExecutionError(str(refused.get("error") or "chromosome compatibility refused"))
    from .execution_entry import scientific_submit_block

    blocked_lifecycle = scientific_submit_block()
    if blocked_lifecycle:
        raise McpExecutionError(blocked_lifecycle)
    return executor.submit(**kwargs)


def _build_dry_run(
    task: McpTaskSpec,
    address: McpAddress,
    all_addresses: tuple[McpAddress, ...],
) -> McpDryRun:
    run_dir = f"{address.output_dir}/mcp_runs/{task.name}"
    entrypoint = f"{address.execution_root}/{task.entrypoint}"
    environment = _environment(address, task, run_dir=run_dir, entrypoint=entrypoint)
    inner_cmd = _inner_cmd(address, task, environment, run_dir=run_dir, entrypoint=entrypoint)
    script = render_sbatch_script(
        run_dir=run_dir,
        job_name=task.name,
        inner_cmd=inner_cmd,
        partition=address.partition,
        cpus=address.cpus,
        mem=address.mem,
        time=address.time,
        gres=address.gres,
    )
    _reject_foreign_addresses(script, address, all_addresses)
    _reject_markers(script, "job body")
    resolved = (
        ("execution_root", address.execution_root),
        ("config_file", address.config_file),
        ("entrypoint", entrypoint),
        ("input_dir", address.input_dir),
        ("output_dir", address.output_dir),
        ("run_dir", run_dir),
        ("container_image", address.container_image),
    )
    return McpDryRun(
        address_id=address.id,
        mode=address.mode,
        ssh_host=address.ssh_host,
        job_name=task.name,
        run_dir=run_dir,
        partition=address.partition,
        cpus=address.cpus,
        mem=address.mem,
        time=address.time,
        gres=address.gres,
        account=address.account,
        environment=tuple(sorted(environment.items())),
        resolved_paths=resolved,
        inner_cmd=inner_cmd,
        sbatch_script=script,
    )


def _environment(
    address: McpAddress,
    task: McpTaskSpec,
    *,
    run_dir: str,
    entrypoint: str,
) -> dict[str, str]:
    managed = {
        "MCP_PROFILE": "independent",
        "MCP_ADDRESS_ID": address.id,
        "MCP_EXECUTION_ROOT": address.execution_root,
        "MCP_RUNTIME_ENTRYPOINT": entrypoint,
        "MCP_EXECUTION_CONFIG": address.config_file,
        "MCP_INPUT_DIR": address.input_dir,
        "MCP_OUTPUT_DIR": address.output_dir,
        "MCP_RUN_DIR": run_dir,
        "MCP_CONTAINER_RUNTIME": address.container_runtime,
    }
    if address.container_image:
        managed["MCP_CONTAINER_IMAGE"] = address.container_image
    env = dict(managed)
    for source, pairs in (("task.env", task.env), ("address.env", address.env)):
        for key, value in pairs:
            if key in managed or key in _RESERVED_ENV:
                raise McpExecutionError(
                    f"{source} cannot set {key}. The execution profile owns that variable.",
                    field=source,
                )
            if key in env:
                raise McpExecutionError(
                    f"{key} is set by both the shared task and address {address.id}. "
                    "Address settings must not override the shared task environment.",
                    field=f"mcp_execution.addresses.{address.id}.env",
                )
            env[key] = value
    return env


def _inner_cmd(
    address: McpAddress,
    task: McpTaskSpec,
    environment: Mapping[str, str],
    *,
    run_dir: str,
    entrypoint: str,
) -> str:
    exports = "\n".join(
        f"export {key}={shlex.quote(value)}"
        for key, value in sorted(environment.items())
    )
    quoted_args = " ".join(shlex.quote(arg) for arg in task.args)
    entry_q = shlex.quote(entrypoint)
    command = entry_q if not quoted_args else f"{entry_q} {quoted_args}"
    if address.container_runtime == "apptainer":
        command = _apptainer_command(address, environment, entrypoint, task.args)
    elif address.container_runtime == "docker":
        command = _docker_command(address, environment, entrypoint, task.args)
    return (
        "umask 002\n"
        f"{exports}\n"
        f"mkdir -p -- {shlex.quote(run_dir)}\n"
        f"{command}"
    )


def _apptainer_command(
    address: McpAddress,
    environment: Mapping[str, str],
    entrypoint: str,
    args: tuple[str, ...],
) -> str:
    parts = ["apptainer", "exec", "--cleanenv"]
    for bind in _binds(address):
        parts.extend(["--bind", bind])
    for key, value in sorted(environment.items()):
        parts.extend(["--env", f"{key}={value}"])
    parts.append(address.container_image)
    parts.append(entrypoint)
    parts.extend(args)
    return " ".join(shlex.quote(part) for part in parts)


def _docker_command(
    address: McpAddress,
    environment: Mapping[str, str],
    entrypoint: str,
    args: tuple[str, ...],
) -> str:
    parts = ["docker", "run", "--rm"]
    for host, mode in _bind_pairs(address):
        spec = f"{host}:{host}:ro" if mode == "ro" else f"{host}:{host}"
        parts.extend(["-v", spec])
    for key, value in sorted(environment.items()):
        parts.extend(["-e", f"{key}={value}"])
    parts.extend(["--entrypoint", entrypoint, address.container_image])
    parts.extend(args)
    return " ".join(shlex.quote(part) for part in parts)


def _bind_pairs(address: McpAddress) -> tuple[tuple[str, str], ...]:
    pairs = (
        (address.execution_root, "ro"),
        (address.input_dir, "ro"),
        (address.output_dir, "rw"),
    )
    return tuple(sorted(pairs, key=lambda item: (item[0], item[1])))


def _binds(address: McpAddress) -> tuple[str, ...]:
    rendered = []
    for host, mode in _bind_pairs(address):
        if mode == "ro":
            rendered.append(f"{host}:{host}:ro")
        else:
            rendered.append(f"{host}:{host}")
    return tuple(rendered)


def _parse_task(raw: Any, field: str) -> McpTaskSpec:
    if not isinstance(raw, Mapping):
        raise McpExecutionError(
            f"{field} is required and must be a mapping.",
            field=field,
        )
    _reject_unknown(raw, _TASK_KEYS, field)
    _reject_forbidden(raw, field)
    name = _plain(raw.get("name"), f"{field}.name")
    if not _NAME_RE.fullmatch(name):
        raise McpExecutionError(
            f"{field}.name must match {_NAME_RE.pattern}.",
            field=f"{field}.name",
        )
    entrypoint = _relative_entrypoint(raw.get("entrypoint"), f"{field}.entrypoint")
    args_raw = raw.get("args", [])
    if not isinstance(args_raw, list) or any(not isinstance(item, str) for item in args_raw):
        raise McpExecutionError(f"{field}.args must be a list of strings.", field=f"{field}.args")
    args = tuple(_plain(item, f"{field}.args") for item in args_raw)
    env = _parse_env(raw.get("env", {}), f"{field}.env")
    _reject_reserved_env(env, f"{field}.env")
    tools_raw = raw.get("required_tools", [])
    if not isinstance(tools_raw, list) or any(not isinstance(item, str) for item in tools_raw):
        raise McpExecutionError(
            f"{field}.required_tools must be a list of strings.",
            field=f"{field}.required_tools",
        )
    required = tuple(_plain(item, f"{field}.required_tools") for item in tools_raw)
    return McpTaskSpec(
        name=name,
        entrypoint=entrypoint,
        args=args,
        env=env,
        required_tools=required,
    )


def _parse_addresses(raw: Any, task: McpTaskSpec) -> tuple[McpAddress, ...]:
    if not isinstance(raw, Mapping) or not raw:
        raise McpExecutionError(
            "mcp_execution.addresses is required and must register at least one address.",
            field="mcp_execution.addresses",
        )
    _reject_forbidden(raw, "mcp_execution.addresses")
    parsed: list[McpAddress] = []
    for address_id in sorted(raw):
        field = f"mcp_execution.addresses.{address_id}"
        if not isinstance(address_id, str) or not _NAME_RE.fullmatch(address_id):
            raise McpExecutionError(
                f"{field} has an invalid address id.",
                field=field,
            )
        body = raw[address_id]
        if not isinstance(body, Mapping):
            raise McpExecutionError(f"{field} must be a mapping.", field=field)
        parsed.append(_parse_address(address_id, body, task))
    roots = [item.execution_root for item in parsed]
    for item in parsed:
        for other in parsed:
            if item.id == other.id:
                continue
            _reject_nested_paths(item, other)
            if item.execution_root in roots and item.execution_root == other.execution_root:
                raise McpExecutionError(
                    f"Addresses {item.id} and {other.id} share execution_root "
                    f"{item.execution_root}. Each address must execute from its own root.",
                    field=f"mcp_execution.addresses.{item.id}.execution_root",
                )
    return tuple(parsed)


def _parse_address(address_id: str, raw: Mapping[str, Any], task: McpTaskSpec) -> McpAddress:
    field = f"mcp_execution.addresses.{address_id}"
    _reject_unknown(raw, _ADDRESS_KEYS, field)
    _reject_forbidden(raw, field)
    mode = _plain(raw.get("mode"), f"{field}.mode")
    if mode not in ("ssh", "local"):
        raise McpExecutionError(
            f"{field}.mode must be 'ssh' or 'local'.",
            field=f"{field}.mode",
        )
    ssh_host = str(raw.get("ssh_host", "") or "")
    if mode == "ssh":
        ssh_host = _plain(ssh_host, f"{field}.ssh_host")
    elif ssh_host:
        raise McpExecutionError(
            f"{field}.ssh_host must be empty when mode is local.",
            field=f"{field}.ssh_host",
        )
    execution_root = _absolute_path(raw.get("execution_root"), f"{field}.execution_root")
    config_file = _absolute_path(raw.get("config_file"), f"{field}.config_file")
    if not _is_inside(config_file, execution_root):
        raise McpExecutionError(
            f"{field}.config_file must be inside execution_root {execution_root}.",
            field=f"{field}.config_file",
        )
    input_dir = _absolute_path(raw.get("input_dir"), f"{field}.input_dir")
    output_dir = _absolute_path(raw.get("output_dir"), f"{field}.output_dir")
    if _is_inside(output_dir, execution_root) or output_dir == execution_root:
        raise McpExecutionError(
            f"{field}.output_dir must be outside execution_root.",
            field=f"{field}.output_dir",
        )
    if _is_inside(output_dir, input_dir) or output_dir == input_dir or _is_inside(input_dir, output_dir):
        raise McpExecutionError(
            f"{field}.input_dir and output_dir must be separate directories.",
            field=f"{field}.output_dir",
        )
    partition = _plain(raw.get("partition"), f"{field}.partition")
    cpus = raw.get("cpus")
    if isinstance(cpus, bool) or not isinstance(cpus, int) or cpus < 1:
        raise McpExecutionError(f"{field}.cpus must be a positive integer.", field=f"{field}.cpus")
    mem = _plain(raw.get("mem"), f"{field}.mem")
    time_limit = _plain(raw.get("time"), f"{field}.time")
    gres_raw = raw.get("gres", None)
    gres = None if gres_raw in (None, "") else _plain(gres_raw, f"{field}.gres")
    account_raw = raw.get("account", None)
    account = None if account_raw in (None, "") else _plain(account_raw, f"{field}.account")
    runtime = _plain(raw.get("container_runtime"), f"{field}.container_runtime")
    if runtime not in ("none", "apptainer", "docker"):
        raise McpExecutionError(
            f"{field}.container_runtime must be none, apptainer, or docker.",
            field=f"{field}.container_runtime",
        )
    image = str(raw.get("container_image", "") or "")
    if runtime == "none":
        if image:
            raise McpExecutionError(
                f"{field}.container_image must be empty when container_runtime is none.",
                field=f"{field}.container_image",
            )
    elif runtime == "apptainer":
        image = _absolute_path(image, f"{field}.container_image")
    else:
        image = _docker_image(image, f"{field}.container_image")
    digest_raw = raw.get("container_digest", None)
    digest = None if digest_raw in (None, "") else _plain(digest_raw, f"{field}.container_digest")
    tools = _parse_tools(raw.get("tools", {}), f"{field}.tools")
    env = _parse_env(raw.get("env", {}), f"{field}.env")
    _reject_reserved_env(env, f"{field}.env")
    for key, _value in env:
        if key in dict(task.env):
            raise McpExecutionError(
                f"{field}.env cannot override shared task environment key {key}.",
                field=f"{field}.env",
            )
    return McpAddress(
        id=address_id,
        mode=mode,
        ssh_host=ssh_host,
        execution_root=execution_root,
        config_file=config_file,
        input_dir=input_dir,
        output_dir=output_dir,
        partition=partition,
        cpus=cpus,
        mem=mem,
        time=time_limit,
        gres=gres,
        account=account,
        container_runtime=runtime,
        container_image=image,
        container_digest=digest,
        tools=tools,
        env=env,
    )


def _parse_tools(raw: Any, field: str) -> tuple[McpToolDecl, ...]:
    if raw in (None, {}):
        return ()
    if not isinstance(raw, Mapping):
        raise McpExecutionError(f"{field} must be a mapping.", field=field)
    tools: list[McpToolDecl] = []
    for name in sorted(raw):
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise McpExecutionError(f"{field}.{name} has an invalid tool name.", field=field)
        body = raw[name]
        if not isinstance(body, Mapping):
            raise McpExecutionError(f"{field}.{name} must be a mapping.", field=f"{field}.{name}")
        _reject_unknown(body, _TOOL_KEYS, f"{field}.{name}")
        path = _absolute_path(body.get("path"), f"{field}.{name}.path")
        version = _plain(body.get("version"), f"{field}.{name}.version")
        tools.append(McpToolDecl(name=name, path=path, version=version))
    return tuple(tools)


def _reject_reserved_env(pairs: tuple[tuple[str, str], ...], field: str) -> None:
    for key, _value in pairs:
        if key in _RESERVED_ENV:
            raise McpExecutionError(
                f"{field} cannot set {key}. The execution profile owns that variable.",
                field=field,
            )


def _parse_env(raw: Any, field: str) -> tuple[tuple[str, str], ...]:
    if raw in (None, {}):
        return ()
    if not isinstance(raw, Mapping):
        raise McpExecutionError(f"{field} must be a mapping of strings.", field=field)
    pairs: list[tuple[str, str]] = []
    for key in sorted(raw):
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise McpExecutionError(f"{field} key {key!r} is not a shell variable name.", field=field)
        value = raw[key]
        if not isinstance(value, str):
            raise McpExecutionError(f"{field}.{key} must be a string.", field=f"{field}.{key}")
        pairs.append((key, _plain(value, f"{field}.{key}")))
    return tuple(pairs)


def _infrastructure_diffs(left: McpAddress, right: McpAddress) -> list[str]:
    diffs: list[str] = []
    fields = (
        "mode",
        "ssh_host",
        "execution_root",
        "config_file",
        "input_dir",
        "output_dir",
        "partition",
        "cpus",
        "mem",
        "time",
        "gres",
        "account",
        "container_runtime",
        "container_image",
    )
    for name in fields:
        lvalue = getattr(left, name)
        rvalue = getattr(right, name)
        if lvalue != rvalue:
            diffs.append(
                f"{name} differs between {left.id} ({lvalue!r}) and {right.id} ({rvalue!r})"
            )
    left_env = dict(left.env)
    right_env = dict(right.env)
    if left_env != right_env:
        diffs.append(f"address env differs between {left.id} and {right.id}")
    left_tools = {item.name: item.path for item in left.tools}
    right_tools = {item.name: item.path for item in right.tools}
    for name in sorted(set(left_tools) & set(right_tools)):
        if left_tools[name] != right_tools[name]:
            diffs.append(
                f"tool {name} path differs between {left.id} ({left_tools[name]}) "
                f"and {right.id} ({right_tools[name]})"
            )
    return diffs


def _compatibility_conflicts(
    left: McpAddress,
    right: McpAddress,
    task: McpTaskSpec,
) -> list[str]:
    conflicts: list[str] = []
    for name in task.required_tools:
        ltool = left.tool(name)
        rtool = right.tool(name)
        if ltool is None or rtool is None:
            missing = [item.id for item, tool in ((left, ltool), (right, rtool)) if tool is None]
            conflicts.append(
                f"required tool {name!r} is not declared on {', '.join(missing)}"
            )
            continue
        if ltool.version != rtool.version:
            conflicts.append(
                f"required tool {name!r} version differs between {left.id} "
                f"({ltool.version}) and {right.id} ({rtool.version})"
            )
    if left.container_runtime == right.container_runtime and left.container_runtime != "none":
        if left.container_digest != right.container_digest:
            conflicts.append(
                f"container_digest differs between {left.id} ({left.container_digest!r}) "
                f"and {right.id} ({right.container_digest!r})"
            )
    return conflicts


def _reject_foreign_addresses(
    script: str,
    selected: McpAddress,
    addresses: tuple[McpAddress, ...],
) -> None:
    for other in addresses:
        if other.id == selected.id:
            continue
        tokens = (
            other.execution_root,
            other.config_file,
            other.input_dir,
            other.output_dir,
            other.container_image,
            other.ssh_host,
        )
        for token in tokens:
            if token and _contains_token(script, token):
                raise McpExecutionError(
                    f"Job body for {selected.id} contains {token!r} from address {other.id}. "
                    "A task must use only the selected address.",
                    field=f"mcp_execution.addresses.{selected.id}",
                )


def _reject_nested_paths(left: McpAddress, right: McpAddress) -> None:
    pairs = (
        (left.execution_root, right.execution_root),
        (left.input_dir, right.input_dir),
        (left.output_dir, right.output_dir),
        (left.execution_root, right.input_dir),
        (left.execution_root, right.output_dir),
        (left.input_dir, right.execution_root),
        (left.output_dir, right.execution_root),
    )
    for child, parent in pairs:
        if _is_inside(child, parent):
            raise McpExecutionError(
                f"Address paths overlap: {child} is inside {parent}. "
                "Each address must keep its own execution, input, and output directories.",
                field="mcp_execution.addresses",
            )


def _contains_token(text: str, token: str) -> bool:
    pattern = r"(?<![A-Za-z0-9_.-])" + re.escape(token.rstrip("/")) + r"(?![A-Za-z0-9_.-])"
    return re.search(pattern, text) is not None


def _is_inside(child: str, parent: str) -> bool:
    child_n = child.rstrip("/") or "/"
    parent_n = parent.rstrip("/") or "/"
    return child_n.startswith(parent_n + "/")


def _reject_unknown(raw: Mapping[str, Any], allowed: frozenset[str], field: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise McpExecutionError(
            f"{field} has unknown keys: {', '.join(unknown)}.",
            field=field,
        )


def _reject_forbidden(raw: Mapping[str, Any], field: str) -> None:
    found = sorted(set(raw) & _FORBIDDEN_SPEC_KEYS)
    if found:
        raise McpExecutionError(
            f"{field} must not contain {', '.join(found)}. "
            "The MCP execution profile does not fall back to the Pipeline checkout.",
            field=field,
        )


def _reject_markers(text: str, field: str) -> None:
    for marker in _PIPELINE_MARKERS:
        if marker in text:
            raise McpExecutionError(
                f"{field} contains original Pipeline marker {marker!r}. "
                "Use MCP-owned paths.",
                field=field,
            )


def _plain(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise McpExecutionError(f"{field} is required.", field=field)
    if value != value.strip() or any(ch in value for ch in "\n\r\x00"):
        raise McpExecutionError(f"{field} must be a single-line string.", field=field)
    _reject_markers(value, field)
    return value


def _absolute_path(value: Any, field: str) -> str:
    text = _plain(value, field)
    if not text.startswith("/") or text.startswith("//"):
        raise McpExecutionError(
            f"{field} must be an absolute path on the execution address. "
            f"Got {text!r}.",
            field=field,
        )
    if ":" in text or any(part in ("", ".", "..") for part in text.split("/")[1:]):
        raise McpExecutionError(
            f"{field} must be an absolute path without '..' or ':'. Got {text!r}.",
            field=field,
        )
    return text.rstrip("/") or "/"


def _relative_entrypoint(value: Any, field: str) -> str:
    text = _plain(value, field)
    if text.startswith("/") or text.startswith("./") or "\\" in text:
        raise McpExecutionError(
            f"{field} must be a relative path under the address execution_root.",
            field=field,
        )
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise McpExecutionError(
            f"{field} must be a relative path under the address execution_root.",
            field=field,
        )
    return text


def _docker_image(value: str, field: str) -> str:
    text = _plain(value, field)
    if text.startswith("/"):
        return _absolute_path(text, field)
    if not _DOCKER_REF_RE.fullmatch(text) or ".." in text:
        raise McpExecutionError(
            f"{field} must be an absolute image path or a Docker image reference.",
            field=field,
        )
    return text
