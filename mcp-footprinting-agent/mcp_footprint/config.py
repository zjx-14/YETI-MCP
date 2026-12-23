"""Configuration loading and path resolution for the MCP Footprint server."""

from __future__ import annotations

import copy
import json
import os
import re
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

# Repo root = parent of this package directory.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "config.yaml"
_CALL_CONFIG_NAME = re.compile(r"^yeti-config-\d{8}T\d{12}Z-[0-9a-f]{8}\.yaml$")

from .workspace_roots import (  # noqa: E402
    DEFAULT_DRIVERS_DIR,
    DEFAULT_PIPELINE_REPO_STAGED,
    DEFAULT_PIPELINE_RUNS_ROOT,
    DEFAULT_REFERENCE_CACHE,
    REL_CONFIG,
    path_under_workdir,
)


class ConfigLoadError(RuntimeError):
    """Raised when the requested site config cannot be read (no silent defaults)."""


def _env_or(key: str, default: Any) -> Any:
    value = os.environ.get(key, "").strip()
    return value if value else default


# Omitted execution settings stay portable. SSH, Slurm, and Apptainer are
# selected only when a site file or environment variable sets them.
_VALID_MODES = frozenset({"local", "ssh"})
_VALID_SCHEDULERS = frozenset({"none", "slurm"})
_VALID_RUNTIMES = frozenset({"", "docker", "apptainer"})


def _normalize_mode(value: Any) -> str:
    return str("local" if value is None else value).strip().lower()


def _normalize_scheduler(value: Any) -> str:
    text = str("none" if value is None else value).strip().lower()
    if text == "local":
        return "none"
    return text


def _normalize_runtime(value: Any) -> str:
    return str("" if value is None else value).strip().lower()


def _validate_execution(execution: ExecutionConfig) -> None:
    """Reject incomplete SSH/Slurm settings and unknown execution values.

    An omitted container runtime stays empty. Callers that need a container
    must set ``docker`` or ``apptainer``; loading config does not pick one.
    """
    if execution.mode not in _VALID_MODES:
        raise ConfigLoadError(
            "execution.mode must be 'local' or 'ssh', "
            f"got {execution.mode!r}. SSH mode delegates to yeti-hpc-slurm "
            "when executor_id or ssh_host is set."
        )
    remote_id = str(execution.executor_id or "").strip() or str(execution.ssh_host or "").strip()
    if execution.mode == "ssh" and not remote_id:
        raise ConfigLoadError(
            "execution.mode is 'ssh' but executor_id is empty. "
            "Set execution.executor_id or FOOTPRINT_MCP_EXECUTOR_ID. "
            "Commands are sent to yeti-hpc-slurm; this server does not open SSH. "
            "ssh_host / FOOTPRINT_MCP_SSH_HOST is accepted only as a legacy executor id."
        )
    if execution.mode == "local" and str(execution.ssh_host or "").strip():
        raise ConfigLoadError(
            "execution.mode is 'local' but ssh_host is set "
            f"({execution.ssh_host!r}). "
            "Ask the user to update the site configuration: unset execution.ssh_host "
            "and FOOTPRINT_MCP_SSH_HOST, or set execution.mode to ssh. "
            "Local mode does not open SSH. Execution stays stopped until that change."
        )
    if execution.scheduler not in _VALID_SCHEDULERS:
        raise ConfigLoadError(
            "execution.scheduler must be 'none' or 'slurm' "
            "(alias 'local' means none), "
            f"got {execution.scheduler!r}."
        )
    if execution.scheduler == "slurm" and not str(execution.slurm.partition or "").strip():
        raise ConfigLoadError(
            "execution.scheduler is 'slurm' but slurm.partition is empty. "
            "Ask the user to update the site configuration and set slurm.partition "
            "before Slurm submission. scheduler 'none' does not use a partition. "
            "Execution stays stopped until that change."
        )
    if execution.container_runtime not in _VALID_RUNTIMES:
        raise ConfigLoadError(
            "execution.container_runtime must be 'docker' or 'apptainer', "
            "or omitted. Omitting it does not select Apptainer. "
            f"Got {execution.container_runtime!r}."
        )
    if execution.slurm.user_cpu_cap < 0:
        raise ConfigLoadError(
            "slurm.user_cpu_cap must be 0 (disabled) or a positive integer, "
            f"got {execution.slurm.user_cpu_cap}."
        )


# Executor submission defaults. Scientific runtime and memory estimates are
# not these values. Every submit path reads this one set.
DEFAULT_SLURM_CPUS = 4
DEFAULT_SLURM_MEM = "32G"
DEFAULT_SLURM_TIME = "3-00:00:00"


@dataclass
class SlurmConfig:
    partition: str = ""
    cpus: int = DEFAULT_SLURM_CPUS
    mem: str = DEFAULT_SLURM_MEM
    time: str = DEFAULT_SLURM_TIME
    gpu_partition: str = ""
    # 0 disables the per-user CPU cap. A site file sets a positive cap.
    user_cpu_cap: int = 0
    # Slurm node size. Both 0 means unknown, and jobs are not padded with idle CPUs.
    node_mem_mb: int = 0
    node_cpus: int = 0


@dataclass
class ExecutionConfig:
    mode: str = "local"               # local | ssh
    ssh_host: str = ""                # legacy executor id; not an SSH destination
    executor_id: str = ""             # yeti-hpc-slurm executor; wins over ssh_host
    scheduler: str = "none"          # none | slurm
    container_runtime: str = ""      # "" | docker | apptainer
    containers_dir: str = ""         # dir holding .sif images (apptainer)
    binds: list[str] = field(default_factory=list)  # specific dirs; broad roots rejected in runs.py
    drivers_mount: str = "/opt/mcp_drivers"  # where drivers_dir is mounted in containers
    # Bridge between how the registry NAMES a .sif and how it is stored on disk.
    # sif_aliases wins; sif_suffix covers the bulk case of a build-time suffix.
    sif_aliases: dict[str, str] = field(default_factory=dict)
    sif_suffix: str = ""
    # Same bridge for docker: registry image ref -> ref that exists on this host.
    docker_aliases: dict[str, str] = field(default_factory=dict)
    # When Docker Hub is unreachable, rewrite pull refs to this host (Apptainer
    # docker:// and docker pull). Example: docker.1ms.run
    docker_registry_mirror: str = ""
    group_writable: bool = False
    slurm: SlurmConfig = field(default_factory=SlurmConfig)


@dataclass
class Config:
    server_name: str = "mcp-footprinting-agent"
    log_level: str = "INFO"
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    runs_root: str = ""
    # Driver scripts: local repo copy, and where they are staged on the exec host
    # (bind-mounted into containers at execution.drivers_mount).
    drivers_local: Path = REPO_ROOT / "drivers"
    drivers_dir: str = ""
    registry_path: Path = REPO_ROOT / "registry" / "tools.yaml"
    # User-provided method overlays merged over ``registry_path`` (files or dirs).
    user_registry_paths: list[Path] = field(default_factory=list)
    # User image manifest: their own image refs/.sif paths + aliases + mirror.
    user_images_path: Path | None = None
    user_images: dict[str, Any] = field(default_factory=dict)
    # Placeholder manifest of image download links (filled once images are published).
    images_manifest: Path = REPO_ROOT / "registry" / "images.yaml"
    benchmark_results: Path = REPO_ROOT / "data" / "benchmark_results.json"
    benchmark_results_remote: str = ""
    # Baked tables (composite, evaluate, resources, method overview, score direction).
    # Runtime reads only this file, not the pipeline result tree.
    benchmark_catalog: Path = REPO_ROOT / "data" / "benchmark_catalog.json"
    reference_cache_dir: str = ""
    reference_assets: dict[str, dict[str, str]] = field(default_factory=dict)
    reference_bundle: dict[str, str] = field(default_factory=dict)
    reference_bundle_manifest: Path = REPO_ROOT / "config" / "reference_bundle_manifest.yaml"
    # Reference data made available to command templates as {genome}/{genome_fasta}/{motif_db}.
    genome: str = "hg38"
    genome_fasta: str = ""
    liftover_hg19_hg38_chain: str = ""
    motif_db: str = ""
    motif_db_jaspar: str = ""   # PIQ: JASPAR PFM text
    motif_db_meme: str = ""     # TOBIAS: MEME format
    motif_db_transfac: str = ""  # motif stage: TRANSFAC format
    fimo_root: str = ""   # FIMO tree <root>/<TF>/<ACCESSION>/fimo.tsv (BinDNase etc.)
    fimo_root_hg19: str = ""
    fimo_root_mm39: str = ""
    fimo_root_mm10: str = ""
    jaspar_metadata: str = ""
    chrom_sizes: str = ""  # genome chrom.sizes (ACCESS-ATAC)
    genome_fasta_hg19: str = ""
    chrom_sizes_hg19: str = ""
    genome_fasta_mm39: str = ""
    chrom_sizes_mm39: str = ""
    genome_fasta_mm10: str = ""
    chrom_sizes_mm10: str = ""
    rgtdata: str = ""      # RGT-HINT data tree (data.config + hg38 genome)
    assemseqdir: str = ""  # DNase2TF: per-chromosome genome sequence dir (tetramer bias)
    mapdir: str = ""       # DNase2TF: prebuilt PeakSeq mappability dir (chrNb.out)
    blacklist: str = ""    # ENCODE blacklist BED (ChromBPNet peak filtering + negatives)
    blacklist_hg19: str = ""
    blacklist_mm39: str = ""  # mm39.excluderanges (GRCm39; not ENCODE hg38 v2)
    blacklist_mm10: str = ""
    tf_list: str = ""      # unused global list; cell-line lists come from tf_list_by_cell_line
    # Prefer these for MCP motif-caller scope (ChIP∩FIMO curated lists).
    tf_list_by_cell_line: dict[str, str] = field(default_factory=dict)
    motif_accessions_by_cell_line: dict[str, str] = field(default_factory=dict)
    # GWAS stages: LDSC reference bundle root, and the per-chromosome plink LD
    # reference used by SuSiE fine-mapping ({chr} = 1..22, no "chr" prefix).
    # scPrinter offline cache (genome FASTA/GTF + hg38 bias model) — compute nodes
    # have no network, so this must be pre-staged.
    scprinter_data: str = ""
    summit_flank: str = ""   # scPrinter regions.bed: narrowPeak summit +/- this many bp
    ldsc_ref_root: str = ""
    ld_reference_template: str = ""
    # Helper images for multi-container tools (e.g. biotools for BinDNase prep).
    # {name: {apptainer: {sif, pull}, docker: {image}}}
    helper_images: dict[str, Any] = field(default_factory=dict)
    # Benchmark datasets: {name: {assay, sample, chip_bed, bam: {...}, peaks: {...}}}.
    # Public ENCODE accessions with download URLs, so a comparison against the
    # published numbers does not require access to the cluster they were run on.
    benchmark_datasets: dict[str, Any] = field(default_factory=dict)
    benchmark_data_dir: str = ""
    # Paper figure scripts: the benchmark repo's ``analysis/`` tree on the execution
    # host. Used by plot_method_overview / plot_accuracy_robustness_scalability / plot_gwas_enrichment,
    # which run those scripts (not a copy) inside the biotools image.
    analysis_root: str = ""
    benchmark_fetch: dict[str, Any] = field(default_factory=dict)
    # HPC benchmark pipeline work units ({runner}_benchmark/{sample}/ds_*).
    pipeline_runs_root: str = ""
    # Benchmark/pipeline on the exec host (bundled snapshot; GitLab optional upstream).
    pipeline_repo: str = ""
    pipeline_repo_staged: str = ""
    # yaml | env | staged. Benchmark jobs refuse source=staged.
    pipeline_repo_source: str = "staged"
    bundled_pipeline_local: str = ""
    pipeline_git_url: str = ""
    # Prep: parity (default, MCP ≡ reference chain) | pipeline_gitlab (legacy external runner)
    benchmark_prep_backend: str = "parity"
    # Catalog benchmark_caller: independent (registry drivers) | pipeline (explicit
    # runners/run_*_benchmark.py compatibility; never a silent fallback).
    benchmark_runner_backend: str = "independent"
    chip_bed_map: dict[str, str] = field(default_factory=dict)
    benchmark_ground_truth: dict[str, Any] = field(default_factory=dict)
    gwas_vuckovic_manifest: Path = REPO_ROOT / "config" / "gwas_vuckovic_traits.yaml"
    benchmark_gwas: dict[str, Any] = field(default_factory=dict)
    benchmark_reference_set: dict[str, Any] = field(default_factory=dict)
    benchmark_chip_unions: dict[str, Any] = field(default_factory=dict)
    benchmark_fimo_cache: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    config_path: str = ""
    config_loaded: bool = False
    config_workdir: str = ""


def config_workdir() -> Path:
    """Host path used to resolve relative ``paths.runs_root`` and ``FOOTPRINT_MCP_CONFIG``.

    Override when the MCP process cwd is not the operator workspace
    (``FOOTPRINT_MCP_WORKDIR``).
    """
    raw = os.environ.get("FOOTPRINT_MCP_WORKDIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.cwd().resolve()


def _bind_covers_path(bind: str, path: str) -> bool:
    """True when ``path`` lies under the host side of a bind mount."""
    root = bind.split(":", 1)[0].rstrip("/") or "/"
    path = path.rstrip("/") or "/"
    return path == root or path.startswith(root + "/")


def _normalize_resolved_path(text: str, *, base: Path) -> str:
    p = Path(text)
    if p.is_absolute():
        return str(p.resolve())
    return str((base / p).resolve())


def _expand_workdir_templates(
    text: str,
    *,
    runs_root: str,
    reference_cache_dir: str,
    path_base: Path,
) -> str:
    """Replace ``{runs_root}`` / ``{reference_cache_dir}`` in config path strings."""
    raw = str(text or "").strip()
    if not raw:
        return raw
    if "{" not in raw:
        if not Path(raw).is_absolute():
            return _normalize_resolved_path(raw, base=path_base)
        return raw
    out = (
        raw.replace("{runs_root}", runs_root)
        .replace("{reference_cache_dir}", reference_cache_dir)
    )
    if "{" in out:
        return out
    if ".." in out or not Path(out).is_absolute():
        return _normalize_resolved_path(out, base=path_base)
    return out


def _merge_workdir_binds(
    configured: list[str],
    *,
    runs_root: str,
    reference_cache_dir: str,
    benchmark_data_dir: str,
    drivers_dir: str,
    analysis_root: str = "",
    path_base: Path,
) -> list[str]:
    """Ensure writable workspace roots are bind-mounted (derived from ``runs_root``)."""
    have = [
        _expand_workdir_templates(
            b, runs_root=runs_root, reference_cache_dir=reference_cache_dir, path_base=path_base,
        )
        for b in configured if str(b or "").strip()
    ]
    runs = str(runs_root or "").strip().rstrip("/")
    for root in (runs_root, reference_cache_dir, benchmark_data_dir, drivers_dir,
                 analysis_root):
        r = str(root or "").strip().rstrip("/")
        if not r.startswith("/"):
            continue
        if runs and not path_under_workdir(r, runs):
            continue
        if any(_bind_covers_path(b, r) for b in have):
            continue
        have.append(r)
    return have


def _resolve(base: Path, value: str) -> Path:
    """Resolve a possibly-relative config path against the repo root."""
    p = Path(value)
    return p if p.is_absolute() else (base / p)


def _split_paths(value: Any) -> list[str]:
    """Split a config/env list of paths on commas or the OS path separator."""
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        text = str(value or "")
        raw = re.split(r"[," + re.escape(os.pathsep) + r"]", text) if text else []
    return [p.strip() for p in raw if str(p).strip()]


def _resolve_config_path(path: str | os.PathLike[str] | None, workdir: Path) -> Path:
    if path is not None:
        p = Path(path)
        return p.resolve() if p.is_absolute() else (workdir / p).resolve()
    env_cfg = os.environ.get("FOOTPRINT_MCP_CONFIG", "").strip()
    if env_cfg:
        p = Path(env_cfg)
        return p.resolve() if p.is_absolute() else (workdir / p).resolve()
    allow_shipped = os.environ.get("FOOTPRINT_MCP_ALLOW_SHIPPED_CONFIG", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if allow_shipped and DEFAULT_CONFIG.is_file():
        return DEFAULT_CONFIG.resolve()
    raise ConfigLoadError(
        "FOOTPRINT_MCP_CONFIG is unset and shipped config fallback is disabled. "
        "Set FOOTPRINT_MCP_CONFIG to your site YAML, or load env from a per-run "
        "workspace_snapshot.json (read_workspace_snapshot), or set "
        "FOOTPRINT_MCP_ALLOW_SHIPPED_CONFIG=1 for local dev only."
    )


# Process config loaded at startup. Tool calls do not mutate it.
_BASE_CFG: Config | None = None
# Config for the tool call on this thread or task. Absent means the base config.
_CALL_CFG: ContextVar[Config | None] = ContextVar("yeti_call_cfg", default=None)


def install_base_config(cfg: Config) -> None:
    """Remember the config loaded at startup. Tool calls copy it."""
    global _BASE_CFG
    _BASE_CFG = cfg


def base_config() -> Config:
    if _BASE_CFG is None:
        raise ConfigLoadError("base config is not installed")
    return _BASE_CFG


def bind_call_config(cfg: Config | None) -> Token[Config | None]:
    return _CALL_CFG.set(cfg)


def reset_call_config(token: Token[Config | None]) -> None:
    _CALL_CFG.reset(token)


def call_config() -> Config | None:
    return _CALL_CFG.get()


def visible_config() -> Config:
    """Config a tool call should read. A call copy wins over the startup config."""
    bound = _CALL_CFG.get()
    if bound is not None:
        return bound
    return base_config()


class ActiveConfig:
    """Forwards attribute access to this call's config, or the startup config."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(visible_config(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(visible_config(), name, value)

    def __deepcopy__(self, memo: dict[int, Any]) -> Config:
        return copy.deepcopy(visible_config(), memo)

    def __repr__(self) -> str:
        return f"ActiveConfig({visible_config()!r})"


def unwrap_config(cfg: Config | ActiveConfig) -> Config:
    """Return the real config when ``cfg`` is the active-config proxy."""
    if isinstance(cfg, ActiveConfig):
        return visible_config()
    return cfg


def use_session_config(cfg: Config | None) -> None:
    """Ignored. A call's execution settings are not kept for a later call."""
    del cfg


def session_config() -> Config | None:
    return None


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    text: str | None = None,
    resolve_paths: bool = True,
    preserve_file_execution: bool = False,
) -> Config:
    """Load config.yaml (env FOOTPRINT_MCP_CONFIG overrides the default location).

    Raises ``ConfigLoadError`` when the resolved config file is missing or unreadable.
    Relative ``paths.runs_root`` and ``FOOTPRINT_MCP_CONFIG`` resolve against
    ``config_workdir()`` (``FOOTPRINT_MCP_WORKDIR`` or process cwd).
    During a tool call, the config bound for that call is returned. A host or
    work directory chosen by another call is not returned.

    ``preserve_file_execution`` keeps mode, host, executor, scheduler, and
    container runtime from the file. A conversation file read over SSH uses it
    so ``FOOTPRINT_MCP_MODE=local`` cannot mark that file local while
    ``ssh_host`` is still set. Other loads still apply those environment values.
    """
    if path is None and text is None:
        bound = _CALL_CFG.get()
        if bound is not None:
            return bound
    workdir = config_workdir()
    cfg_path = _resolve_config_path(path, workdir)
    if text is None:
        if not cfg_path.is_file():
            raise ConfigLoadError(
                f"config file is not readable: {cfg_path} "
                f"(workdir={workdir}; set FOOTPRINT_MCP_CONFIG or use read_workspace_snapshot to recover env)"
            )
        text = cfg_path.read_text(encoding="utf-8")
    data: dict[str, Any] = yaml.safe_load(text) or {}
    loaded = True

    server = data.get("server", {})
    ex = data.get("execution", {})
    slurm = ex.get("slurm", {})
    paths = data.get("paths", {})

    references = data.get("references", {}) or {}
    # These four values were accidentally documented under
    # benchmark_ground_truth in the original shipped config even though they
    # are runtime references consumed by command templates. Prefer the proper
    # references section, but keep reading the old location so existing user
    # configs do not silently lose LDSC/fine-mapping or scPrinter inputs.
    legacy_references = data.get("benchmark_ground_truth", {}) or {}

    def reference_value(key: str, default: Any = "") -> Any:
        if key in references:
            return references[key]
        return legacy_references.get(key, default)

    runs_root_raw = str(_env_or("FOOTPRINT_MCP_RUNS_ROOT", paths.get("runs_root", "")) or "").strip()
    if not runs_root_raw:
        runs_root = ""
    elif Path(runs_root_raw).expanduser().is_absolute():
        expanded = Path(runs_root_raw).expanduser()
        runs_root = str(expanded.resolve()) if resolve_paths else str(expanded)
    else:
        runs_root = str((workdir / runs_root_raw).resolve())
    if runs_root:
        try:
            if resolve_paths:
                outside_checkout(Path(runs_root), what="paths.runs_root")
            else:
                _refuse_checkout_prefix(runs_root, what="paths.runs_root")
        except ConfigLoadError as exc:
            raise ConfigLoadError(
                f"{exc}. Name an absolute work directory on this machine or the execution host. "
                "plan_workdir stores it in this conversation's config file."
            ) from exc

    reference_cache_tpl = str(paths.get("reference_cache_dir", DEFAULT_REFERENCE_CACHE))
    if not runs_root and "{runs_root}" in reference_cache_tpl:
        reference_cache = ""
    else:
        reference_cache = _expand_workdir_templates(
            reference_cache_tpl,
            runs_root=runs_root,
            reference_cache_dir="",
            path_base=workdir,
        )

    tpl = {"runs_root": runs_root, "reference_cache_dir": reference_cache}

    def expand_path(text: str) -> str:
        raw = str(text or "")
        if not runs_root and "{runs_root}" in raw:
            return ""
        if not reference_cache and "{reference_cache_dir}" in raw:
            return ""
        return _expand_workdir_templates(
            text,
            runs_root=tpl["runs_root"],
            reference_cache_dir=tpl["reference_cache_dir"],
            path_base=workdir,
        )

    drivers_dir_raw = str(paths.get("drivers_dir", "") or "").strip()
    if not drivers_dir_raw:
        drivers_dir_raw = DEFAULT_DRIVERS_DIR
    drivers_dir = expand_path(drivers_dir_raw)

    pipeline_runs_root = expand_path(
        str(paths.get("pipeline_runs_root", DEFAULT_PIPELINE_RUNS_ROOT)),
    )
    pipeline_repo_staged = expand_path(
        str(paths.get("pipeline_repo_staged", DEFAULT_PIPELINE_REPO_STAGED)),
    )
    pipeline_repo_raw = str(paths.get("pipeline_repo", "") or "").strip()
    env_repo = os.environ.get("FOOTPRINT_MCP_PIPELINE_REPO", "").strip()
    if env_repo:
        pipeline_repo = expand_path(env_repo)
        pipeline_repo_source = "env"
    elif pipeline_repo_raw:
        pipeline_repo = expand_path(pipeline_repo_raw)
        pipeline_repo_source = "yaml"
    else:
        pipeline_repo = pipeline_repo_staged
        pipeline_repo_source = "staged"
    bundled_pipeline_local = str(
        (REPO_ROOT / "vendor" / "benchmark_pipeline").resolve(),
    )
    pipeline_git_url = str(paths.get("pipeline_git_url", "") or "")
    benchmark_prep_backend = str(paths.get("benchmark_prep_backend", "") or "")
    benchmark_runner_backend = str(
        paths.get("benchmark_runner_backend", "independent") or "independent",
    )

    benchmark_data_raw = str(data.get("benchmark_data_dir", "") or "").strip()
    if not benchmark_data_raw:
        benchmark_data_raw = "{runs_root}/benchmark_data"
    benchmark_data_dir = expand_path(benchmark_data_raw)

    # Paper figure scripts (method overview / accuracy-robustness-scalability ranks / LDSC-g-chromVAR).
    analysis_root_raw = str(
        _env_or("FOOTPRINT_MCP_ANALYSIS_ROOT", paths.get("analysis_root", "")) or ""
    ).strip()
    analysis_root = expand_path(analysis_root_raw) if analysis_root_raw else ""

    # ---- user-provided methods + their image manifest ----
    # Overlay files are merged over registry/tools.yaml. A configured path may be
    # a file or a directory of *.yaml; the default auto-loads only if it exists.
    user_registry_raw = _env_or(
        "FOOTPRINT_MCP_USER_REGISTRY",
        paths.get("user_registry", "registry/user_tools.yaml"),
    )
    user_registry_paths = [
        _resolve(REPO_ROOT, str(p).strip()) for p in _split_paths(user_registry_raw)
    ]
    user_images_raw = _env_or(
        "FOOTPRINT_MCP_USER_IMAGES",
        paths.get("user_images", "registry/user_images.yaml"),
    )
    user_images_path = _resolve(REPO_ROOT, str(user_images_raw).strip()) if str(user_images_raw).strip() else None
    user_images: dict[str, Any] = {}
    if user_images_path and user_images_path.is_file():
        loaded = yaml.safe_load(user_images_path.read_text()) or {}
        if isinstance(loaded, dict):
            user_images = loaded

    # The manifest may carry its own mirror and ref aliases so a user never has to
    # edit config.yaml. An explicit env/config value still wins for the mirror.
    manifest_aliases = user_images.get("aliases") or {}
    sif_aliases = dict(ex.get("sif_aliases", {}) or {})
    sif_aliases.update(dict(manifest_aliases.get("apptainer") or {}))
    docker_aliases = dict(ex.get("docker_aliases", {}) or {})
    docker_aliases.update(dict(manifest_aliases.get("docker") or {}))
    docker_mirror = _env_or(
        "FOOTPRINT_MCP_DOCKER_REGISTRY_MIRROR",
        ex.get("docker_registry_mirror", "") or "",
    ) or str(user_images.get("docker_mirror") or "").strip()

    def _execution_setting(env_key: str, file_value: Any) -> Any:
        if preserve_file_execution:
            return file_value
        return _env_or(env_key, file_value)

    execution = ExecutionConfig(
        mode=_normalize_mode(_execution_setting("FOOTPRINT_MCP_MODE", ex.get("mode", "local"))),
        ssh_host=str(
            _execution_setting("FOOTPRINT_MCP_SSH_HOST", ex.get("ssh_host", "")) or ""
        ).strip(),
        executor_id=str(
            _execution_setting("FOOTPRINT_MCP_EXECUTOR_ID", ex.get("executor_id", "")) or ""
        ).strip(),
        scheduler=_normalize_scheduler(
            _execution_setting("FOOTPRINT_MCP_SCHEDULER", ex.get("scheduler", "none")),
        ),
        container_runtime=_normalize_runtime(
            _execution_setting(
                "FOOTPRINT_MCP_CONTAINER_RUNTIME", ex.get("container_runtime", ""),
            ),
        ),
        containers_dir=expand_path(
            str(ex.get("containers_dir", "") or "").strip()
            or "{runs_root}/_workspace/containers"
        ),
        binds=_merge_workdir_binds(
            list(ex.get("binds") or []),
            runs_root=runs_root,
            reference_cache_dir=reference_cache,
            benchmark_data_dir=benchmark_data_dir,
            drivers_dir=drivers_dir,
            analysis_root=analysis_root,
            path_base=workdir,
        ),
        drivers_mount=ex.get("drivers_mount", "/opt/mcp_drivers"),
        sif_aliases=sif_aliases,
        sif_suffix=ex.get("sif_suffix", "") or "",
        docker_aliases=docker_aliases,
        docker_registry_mirror=docker_mirror,
        group_writable=bool(ex.get("group_writable", False)),
        slurm=SlurmConfig(
            partition=str(slurm.get("partition", "") or "").strip(),
            cpus=int(slurm.get("cpus", DEFAULT_SLURM_CPUS)),
            mem=slurm.get("mem", DEFAULT_SLURM_MEM),
            time=slurm.get("time", DEFAULT_SLURM_TIME),
            gpu_partition=str(slurm.get("gpu_partition", "") or "").strip(),
            user_cpu_cap=int(slurm.get("user_cpu_cap", 0) or 0),
            node_mem_mb=int(slurm.get("node_mem_mb", 0) or 0),
            node_cpus=int(slurm.get("node_cpus", 0) or 0),
        ),
    )
    _validate_execution(execution)

    managed_keys = (
        "genome_fasta", "motif_db", "motif_db_jaspar", "motif_db_meme",
        "motif_db_transfac", "fimo_root", "fimo_root_hg19", "fimo_root_mm39", "fimo_root_mm10",
        "jaspar_metadata",
        "chrom_sizes", "genome_fasta_hg19", "chrom_sizes_hg19",
        "genome_fasta_mm39", "chrom_sizes_mm39",
        "genome_fasta_mm10", "chrom_sizes_mm10",
        "rgtdata", "liftover_hg19_hg38_chain",
        "assemseqdir", "mapdir", "blacklist", "blacklist_hg19", "blacklist_mm39", "blacklist_mm10",
        "tf_list", "scprinter_data",
        "reference_set_manifest",
        "ldsc_ref_root", "ld_reference_template",
    )
    assets: dict[str, dict[str, str]] = {}

    def managed_value(key: str, default: Any = "") -> str:
        value = reference_value(key, default)
        if not isinstance(value, dict):
            return str(value or "")
        asset = {str(k): str(v or "") for k, v in value.items()}
        path_value = asset.get("path", "")
        if not path_value and asset.get("filename"):
            path_value = str(Path(reference_cache) / asset["filename"])
        path_value = expand_path(path_value)
        asset["path"] = path_value
        assets[key] = asset
        return path_value

    managed = {key: managed_value(key) for key in managed_keys}

    chip_bed_raw = references.get("chip_bed") if isinstance(references.get("chip_bed"), dict) else {}
    chip_bed_map: dict[str, str] = {}
    for cell, val in (chip_bed_raw or {}).items():
        key = str(cell)
        if isinstance(val, dict):
            asset = {str(k): str(v or "") for k, v in val.items()}
            path_value = asset.get("path", "")
            if not path_value and asset.get("filename"):
                path_value = str(Path(reference_cache) / asset["filename"])
            path_value = expand_path(path_value)
            asset["path"] = path_value
            assets[f"chip_bed.{key}"] = asset
            chip_bed_map[key] = path_value
        else:
            chip_bed_map[key] = expand_path(str(val or ""))

    benchmark_ground_truth = dict(data.get("benchmark_ground_truth", {}) or {})
    for gt_key, gt_val in list(benchmark_ground_truth.items()):
        if isinstance(gt_val, str) and gt_val.strip():
            benchmark_ground_truth[gt_key] = expand_path(gt_val)
    if not str(benchmark_ground_truth.get("fimo_root_dir") or "").strip():
        benchmark_ground_truth["fimo_root_dir"] = managed.get("fimo_root", "")

    benchmark_gwas = dict(data.get("benchmark_gwas", {}) or {})
    gwas_manifest_rel = str(benchmark_gwas.get("traits_manifest") or "config/gwas_vuckovic_traits.yaml")

    benchmark_reference_set = dict(data.get("benchmark_reference_set", {}) or {})
    staging_tpl = str(benchmark_reference_set.get("staging_dir") or "{reference_cache_dir}/reference_set")
    benchmark_reference_set["staging_dir"] = expand_path(staging_tpl)
    eval_cache_tpl = str(
        benchmark_reference_set.get("evaluate_cache_root")
        or "{reference_cache_dir}/reference_set/evaluate_gt"
    )
    benchmark_reference_set["evaluate_cache_root"] = expand_path(eval_cache_tpl)
    archives = benchmark_reference_set.get("archives")
    if isinstance(archives, dict):
        expanded_archives: dict[str, Any] = {}
        for key, val in archives.items():
            if not isinstance(val, dict):
                expanded_archives[key] = val
                continue
            entry = dict(val)
            rel = str(entry.get("extract_to") or "").strip()
            if rel and not rel.startswith("/"):
                entry["extract_to"] = expand_path(
                    rel if "{" in rel else f"{{reference_cache_dir}}/{rel.lstrip('/')}",
                )
            expanded_archives[key] = entry
        benchmark_reference_set["archives"] = expanded_archives

    benchmark_chip_unions = dict(data.get("benchmark_chip_unions", {}) or {})
    for key in ("staging_dir",):
        val = benchmark_chip_unions.get(key)
        if isinstance(val, str) and val.strip():
            benchmark_chip_unions[key] = expand_path(val)
    cu_arch = benchmark_chip_unions.get("archives")
    if isinstance(cu_arch, dict):
        cu_exp: dict[str, Any] = {}
        for ak, av in cu_arch.items():
            if not isinstance(av, dict):
                cu_exp[ak] = av
                continue
            ent = dict(av)
            rel = str(ent.get("extract_to") or "").strip()
            if rel and "{" in rel:
                ent["extract_to"] = expand_path(rel)
            elif rel and not rel.startswith("/"):
                ent["extract_to"] = expand_path(f"{{reference_cache_dir}}/{rel.lstrip('/')}")
            cu_exp[ak] = ent
        benchmark_chip_unions["archives"] = cu_exp

    benchmark_fimo_cache = dict(data.get("benchmark_fimo_cache", {}) or {})
    fc_root = str(benchmark_fimo_cache.get("default_root") or "").strip()
    if fc_root:
        benchmark_fimo_cache["default_root"] = expand_path(fc_root)
    fc_arch = benchmark_fimo_cache.get("archives")
    if isinstance(fc_arch, dict):
        fc_exp: dict[str, Any] = {}
        for fk, fv in fc_arch.items():
            if not isinstance(fv, dict):
                fc_exp[fk] = fv
                continue
            ent = dict(fv)
            rel = str(ent.get("extract_to") or "").strip()
            if rel and "{" in rel:
                ent["extract_to"] = expand_path(rel)
            elif rel and not rel.startswith("/"):
                ent["extract_to"] = expand_path(f"{{reference_cache_dir}}/{rel.lstrip('/')}")
            fc_exp[fk] = ent
        benchmark_fimo_cache["archives"] = fc_exp

    cfg = Config(
        server_name=server.get("name", "mcp-footprinting-agent"),
        log_level=server.get("log_level", "INFO"),
        execution=execution,
        runs_root=runs_root,
        drivers_dir=drivers_dir,
        pipeline_runs_root=pipeline_runs_root,
        pipeline_repo=pipeline_repo,
        pipeline_repo_staged=pipeline_repo_staged,
        pipeline_repo_source=pipeline_repo_source,
        bundled_pipeline_local=bundled_pipeline_local,
        pipeline_git_url=pipeline_git_url,
        benchmark_prep_backend=benchmark_prep_backend,
        benchmark_runner_backend=benchmark_runner_backend,
        registry_path=_resolve(REPO_ROOT, paths.get("registry", "registry/tools.yaml")),
        user_registry_paths=user_registry_paths,
        user_images_path=user_images_path,
        user_images=user_images,
        images_manifest=_resolve(REPO_ROOT, paths.get("images_manifest", "registry/images.yaml")),
        benchmark_results=_resolve(REPO_ROOT, paths.get("benchmark_results", "data/benchmark_results.json")),
        benchmark_results_remote=paths.get("benchmark_results_remote", ""),
        benchmark_catalog=_resolve(REPO_ROOT, paths.get("benchmark_catalog", "data/benchmark_catalog.json")),
        reference_cache_dir=reference_cache,
        reference_assets=assets,
        reference_bundle={str(k): str(v or "") for k, v in
                          (data.get("reference_bundle", {}) or {}).items()
                          if k != "manifest"},
        reference_bundle_manifest=_resolve(
            REPO_ROOT,
            (data.get("reference_bundle", {}) or {}).get(
                "manifest", "config/reference_bundle_manifest.yaml"),
        ),
        genome=references.get("genome", "hg38"),
        genome_fasta=managed["genome_fasta"],
        liftover_hg19_hg38_chain=managed["liftover_hg19_hg38_chain"],
        motif_db=managed["motif_db"],
        motif_db_jaspar=managed["motif_db_jaspar"],
        motif_db_meme=managed["motif_db_meme"],
        motif_db_transfac=managed["motif_db_transfac"],
        fimo_root=managed["fimo_root"],
        fimo_root_hg19=managed["fimo_root_hg19"],
        fimo_root_mm39=managed["fimo_root_mm39"],
        fimo_root_mm10=managed["fimo_root_mm10"],
        jaspar_metadata=managed["jaspar_metadata"],
        chrom_sizes=managed["chrom_sizes"],
        genome_fasta_hg19=managed["genome_fasta_hg19"],
        chrom_sizes_hg19=managed["chrom_sizes_hg19"],
        genome_fasta_mm39=managed["genome_fasta_mm39"],
        chrom_sizes_mm39=managed["chrom_sizes_mm39"],
        genome_fasta_mm10=managed["genome_fasta_mm10"],
        chrom_sizes_mm10=managed["chrom_sizes_mm10"],
        rgtdata=managed["rgtdata"],
        assemseqdir=managed["assemseqdir"],
        mapdir=managed["mapdir"],
        blacklist=managed["blacklist"],
        blacklist_hg19=managed["blacklist_hg19"],
        blacklist_mm39=managed["blacklist_mm39"],
        blacklist_mm10=managed["blacklist_mm10"],
        tf_list=managed["tf_list"],
        scprinter_data=managed["scprinter_data"],
        summit_flank=str(reference_value("summit_flank") or ""),
        ldsc_ref_root=managed["ldsc_ref_root"],
        ld_reference_template=managed["ld_reference_template"],
        helper_images=data.get("helper_images", {}) or {},
        benchmark_datasets=data.get("benchmark_datasets", {}) or {},
        benchmark_data_dir=benchmark_data_dir,
        analysis_root=analysis_root,
        benchmark_fetch=data.get("benchmark_fetch", {}) or {},
        chip_bed_map=chip_bed_map,
        **_cell_line_ref_maps(references, REPO_ROOT),
        benchmark_ground_truth=benchmark_ground_truth,
        gwas_vuckovic_manifest=_resolve(REPO_ROOT, gwas_manifest_rel),
        benchmark_gwas=benchmark_gwas,
        benchmark_reference_set=benchmark_reference_set,
        benchmark_chip_unions=benchmark_chip_unions,
        benchmark_fimo_cache=benchmark_fimo_cache,
        raw=data,
    )
    cfg.config_path = str(cfg_path)
    cfg.config_loaded = loaded
    cfg.config_workdir = str(workdir)
    return cfg


def _cell_line_ref_maps(references: dict[str, Any], repo_root: Path) -> dict[str, dict[str, str]]:
    from .chip_motif_refs import cell_line_maps_from_config

    tf_map, ma_map = cell_line_maps_from_config(references, repo_root)
    return {"tf_list_by_cell_line": tf_map, "motif_accessions_by_cell_line": ma_map}


def outside_checkout(directory: Path, *, what: str) -> Path:
    """Resolved path for a conversation file. Refuses the YETI-MCP checkout."""
    resolved = directory.expanduser().resolve()
    blocked = [REPO_ROOT.resolve()]
    outer = blocked[0].parent
    if (outer / "mcp-footprinting-agent").is_dir():
        blocked.append(outer.resolve())
    if any(resolved == root or root in resolved.parents for root in blocked):
        raise ConfigLoadError(f"{what} is saved outside the YETI-MCP checkout")
    return resolved


def host_state_dir(*parts: str) -> Path:
    """Writable files for this machine. Not the checkout and not a work directory.

    ``YETI_HOST_STATE_DIR`` selects the root. Otherwise files go under
    ``~/.cache/yeti-mcp``. Demo downloads and the executor registry use this
    directory. A conversation's work directory is a separate path the user names.
    """
    raw = os.environ.get("YETI_HOST_STATE_DIR", "").strip()
    directory = Path(raw).expanduser() if raw else Path.home() / ".cache" / "yeti-mcp"
    if parts:
        directory = directory.joinpath(*parts)
    return outside_checkout(directory, what="host state")


def runtime_record_path(name: str) -> Path:
    """One runtime log or model overlay. Never a file inside the checkout."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ConfigLoadError("runtime record name must be one file")
    return host_state_dir("records") / name


def _execution_is_remote(cfg: Config) -> bool:
    return str(getattr(cfg.execution, "mode", "") or "") == "ssh"


def _refuse_checkout_prefix(path: str, *, what: str) -> None:
    """Reject a checkout path without asking the local filesystem to resolve it."""
    text = str(path or "").rstrip("/")
    blocked = [str(REPO_ROOT.resolve())]
    outer = REPO_ROOT.resolve().parent
    if (outer / "mcp-footprinting-agent").is_dir():
        blocked.append(str(outer))
    for root in blocked:
        if text == root or text.startswith(root + "/"):
            raise ConfigLoadError(f"{what} is saved outside the YETI-MCP checkout")


def _absolute_workdir(cfg: Config, work_dir: str) -> str:
    """Absolute work directory on the host that will run the job.

    A remote path is kept as given. ``Path.resolve()`` would ask this machine
    about a directory that lives on the execution host.
    """
    remote = _execution_is_remote(cfg)
    raw = str(work_dir or "").strip()
    if remote:
        named = raw.rstrip("/")
    else:
        named = str(Path(raw).expanduser().resolve()) if raw else ""
    if not named.startswith("/"):
        raise ConfigLoadError("work directory must be an absolute path")
    if remote:
        _refuse_checkout_prefix(named, what="a work directory")
    else:
        outside_checkout(Path(named), what="a work directory")
    return named


def call_config_dir(cfg: Config | None = None) -> Path:
    """Directory for one conversation's config. Not the checkout.

    ``YETI_HOST_CONFIG_DIR`` selects the directory for this process. Otherwise
    a known work directory receives ``{runs_root}/config`` on the execution
    host. Before a work directory exists, the file goes under
    ``~/.cache/yeti-mcp/configs``.
    """
    raw = os.environ.get("YETI_HOST_CONFIG_DIR", "").strip()
    if raw:
        return outside_checkout(Path(raw), what="a conversation config")
    root = ""
    bound_cfg: Config | None = None
    if cfg is not None:
        bound_cfg = unwrap_config(cfg)
        root = str(bound_cfg.runs_root or "").strip()
    if not root:
        bound = _CALL_CFG.get()
        if bound is not None:
            bound_cfg = bound
            root = str(bound.runs_root or "").strip()
    if root.startswith("/"):
        if bound_cfg is not None and _execution_is_remote(bound_cfg):
            root = root.rstrip("/")
            _refuse_checkout_prefix(root, what="a work directory")
            return Path(root) / REL_CONFIG
        outside_checkout(Path(root), what="a work directory")
        return Path(root) / REL_CONFIG
    directory = Path.home() / ".cache" / "yeti-mcp" / "configs"
    return outside_checkout(directory, what="a conversation config")


def write_conversation_text(cfg: Config, dest: Path, text: str) -> None:
    """Write one conversation file on the execution host, under the work directory when set."""
    cfg = unwrap_config(cfg)
    if _execution_is_remote(cfg):
        from .executor import Executor

        wrote = Executor(cfg.execution).write_file(str(dest), text, mkdir=True)
        if not wrote.ok:
            detail = (wrote.stderr or wrote.stdout or "could not write the work directory file").strip()
            raise ConfigLoadError(detail)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")


def read_conversation_text(cfg: Config, path: Path) -> str:
    """Read one conversation file from this host, or from the execution host when it is remote."""
    cfg = unwrap_config(cfg)
    if _execution_is_remote(cfg):
        from .executor import Executor

        res = Executor(cfg.execution).read_file(str(path), max_bytes=4_000_000)
        if not res.ok:
            detail = (res.stderr or res.stdout or f"config file is not on the execution host: {path}").strip()
            raise ConfigLoadError(detail)
        return res.stdout
    if not path.is_file():
        raise ConfigLoadError(f"config file is not on this host: {path}")
    return path.read_text(encoding="utf-8")


def call_config_filename() -> str:
    """Timestamp plus a random suffix. Two conversations do not share a name."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"yeti-config-{stamp}-{uuid.uuid4().hex[:8]}.yaml"


def is_call_config_path(path: str) -> bool:
    return bool(_CALL_CONFIG_NAME.match(Path(str(path or "")).name))


def pipeline_config_filename() -> str:
    """Timestamped pipeline TOML. The fixed ``config.global.mcp.toml`` name is not reused."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"config.global.mcp-{stamp}-{uuid.uuid4().hex[:8]}.toml"


def _patch_reference_text(text: str, key: str, path: str) -> str:
    lines = text.splitlines(keepends=True)
    needle = f"  {key}:"
    out: list[str] = []
    i = 0
    found = False
    block = f"  {key}:\n    path: {path}\n"
    while i < len(lines):
        if lines[i].startswith(needle):
            found = True
            out.append(block)
            i += 1
            while i < len(lines) and lines[i].startswith("    "):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    if not found:
        raise KeyError(f"references entry {key!r} not found")
    return "".join(out)


def _read_host_config_text(path: str, cfg: Config | None = None) -> str:
    """Read a config file on the host that owns it.

    A conversation file on an SSH executor is read through that executor.
    A missing remote file stays an error from that read. It is not treated as
    a local file that happens to be absent.
    """
    local = Path(path).expanduser()
    if cfg is not None and _config_text_is_remote(unwrap_config(cfg), local):
        return read_conversation_text(cfg, local)
    if not local.is_file():
        raise ConfigLoadError(f"config file is not on this host: {path}")
    return local.read_text(encoding="utf-8")


def _config_text_is_remote(cfg: Config, path: Path) -> bool:
    if not _execution_is_remote(cfg):
        return False
    text = str(path)
    root = str(cfg.runs_root or "").rstrip("/")
    if root and (text == root or text.startswith(root + "/")):
        return True
    # A conversation file in SSH mode is read on the executor. Do not stat it locally.
    return is_call_config_path(text)


def _patch_runs_root(text: str, work_dir: str) -> str:
    """Replace the ``runs_root`` scalar. Other path templates stay as ``{runs_root}``."""
    value = json.dumps(work_dir)
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if re.match(r"^\s*runs_root\s*:", line):
            indent = re.match(r"^(\s*)", line).group(1) or "  "
            newline = "\n" if line.endswith("\n") else ""
            lines[index] = f"{indent}runs_root: {value}{newline}"
            return "".join(lines)
    for index, line in enumerate(lines):
        if re.match(r"^paths\s*:", line):
            lines.insert(index + 1, f"  runs_root: {value}\n")
            return "".join(lines)
    suffix = "" if text.endswith("\n") or not text else "\n"
    return f"{text}{suffix}paths:\n  runs_root: {value}\n"


def _same_config_dir(left: Path, right: Path, *, remote: bool) -> bool:
    if remote:
        return str(left).rstrip("/") == str(right).rstrip("/")
    try:
        return left.expanduser().resolve() == right.expanduser().resolve()
    except OSError:
        return str(left) == str(right)


def _list_call_config_paths(cfg: Config, dest_dir: Path) -> list[str]:
    """Conversation config files already stored in ``dest_dir`` on that host."""
    if _execution_is_remote(cfg):
        from .executor import Executor

        remote = Executor(cfg.execution)
        directory = str(dest_dir)
        listed = remote.list_regular_files(directory)
        found = []
        for line in (listed.stdout or "").splitlines():
            path = line.strip()
            if path and is_call_config_path(path):
                found.append(path)
        if found:
            return sorted(found)
        if listed.ok or not remote.path_exists(directory):
            return []
        detail = (listed.stderr or listed.stdout or "could not list conversation config").strip()
        raise ConfigLoadError(
            f"could not list conversation config on the execution host: {directory}: {detail}"
        )
    if not dest_dir.is_dir():
        return []
    found = [
        str(path)
        for path in dest_dir.glob("yeti-config-*.yaml")
        if path.is_file() and is_call_config_path(path.name)
    ]
    return sorted(found)


def _read_optional_config_text(cfg: Config, path: str) -> str | None:
    try:
        return _read_host_config_text(path, cfg)
    except ConfigLoadError:
        return None


def effective_execution_text(cfg: Config, source_text: str) -> str:
    """YAML for the config that will actually run.

    The site file on this machine can still say ``mode: local``. The file
    written on the execution host records the executor, scheduler, container
    runtime, partition, and work directory used for this call. The workdir
    grant checksum is the checksum of that file.
    """
    cfg = unwrap_config(cfg)
    try:
        data = yaml.safe_load(source_text) if source_text else {}
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict):
        return _patch_runs_root(source_text, str(cfg.runs_root or ""))
    execution = data.get("execution")
    if not isinstance(execution, dict):
        execution = {}
    slurm = execution.get("slurm")
    if not isinstance(slurm, dict):
        slurm = {}
    chosen = cfg.execution
    execution["mode"] = str(chosen.mode or "local")
    execution["executor_id"] = str(chosen.executor_id or "")
    execution["ssh_host"] = str(chosen.ssh_host or "")
    execution["scheduler"] = str(chosen.scheduler or "none")
    execution["container_runtime"] = str(chosen.container_runtime or "")
    slurm["partition"] = str(chosen.slurm.partition or "")
    execution["slurm"] = slurm
    data["execution"] = execution
    paths = data.get("paths")
    if not isinstance(paths, dict):
        paths = {}
    paths["runs_root"] = str(cfg.runs_root or "")
    data["paths"] = paths
    dumped = yaml.safe_dump(data, sort_keys=False)
    return dumped if dumped.endswith("\n") else dumped + "\n"


def prepare_remote_config_read(cfg: Config, spec: dict[str, Any], config_file: str) -> None:
    """Point a missing conversation file at the SSH executor that stores it.

    The local filesystem is not asked to open that path. An explicit local mode
    stays local and reports that the file is not here. With an executor id and
    no explicit local mode, the read uses SSH even when the portable default
    mode is still local.
    """
    cfg = unwrap_config(cfg)
    named = str(config_file or "").strip()
    if not named or not is_call_config_path(named):
        return
    local = Path(named).expanduser()
    try:
        on_this_host = local.is_file()
    except OSError:
        on_this_host = False
    if on_this_host:
        return
    requested = str(spec.get("mode") or "").strip().lower()
    executor = str(
        spec.get("executor_id")
        or getattr(cfg.execution, "executor_id", "")
        or spec.get("ssh_host")
        or getattr(cfg.execution, "ssh_host", "")
        or ""
    ).strip()
    if requested == "local":
        raise ConfigLoadError(
            f"config file is not on this host: {named}. "
            "execution.mode is local, so this path was not opened on an SSH executor."
        )
    if not executor:
        raise ConfigLoadError(
            f"config file is not on this host: {named}. "
            "No SSH executor was selected, so the file was not read on this machine "
            "and no workdir authorization was recorded."
        )
    cfg.execution.mode = "ssh"
    if not str(cfg.execution.executor_id or "").strip():
        cfg.execution.executor_id = str(spec.get("executor_id") or spec.get("ssh_host") or executor)
    host = str(spec.get("ssh_host") or "").strip()
    if host and not str(cfg.execution.ssh_host or "").strip():
        cfg.execution.ssh_host = host


def record_conversation_workdir(cfg: Config, work_dir: str) -> Path:
    """Write the user-named work directory into this conversation's config file.

    The shared site file stays unchanged. The file is ``{work_directory}/config``
    on the execution host, outside the checkout. The same executor, work
    directory, and config text reuse that file. A different text updates it
    in place so the fingerprint changes with the file that will actually run.
    """
    cfg = unwrap_config(cfg)
    named = _absolute_workdir(cfg, work_dir)
    cfg.runs_root = named
    # The normalized path is the one later checks compare. A symlink or
    # /var -> /private/var rewrite must stay a path the user already named.
    from .execution_session import relocate_runs_root

    relocate_runs_root(cfg, named)
    source = str(cfg.config_path or "") or str(DEFAULT_CONFIG)
    text = effective_execution_text(cfg, _read_host_config_text(source, cfg))
    dest_dir = call_config_dir(cfg)
    remote = _execution_is_remote(cfg)
    chosen = ""
    if is_call_config_path(source):
        dest = Path(source).expanduser()
        if _same_config_dir(dest.parent, dest_dir, remote=remote):
            chosen = str(dest)
    if not chosen:
        existing = _list_call_config_paths(cfg, dest_dir)
        identical = [
            path for path in existing
            if (_read_optional_config_text(cfg, path) or "").strip() == text.strip()
        ]
        if identical:
            chosen = identical[-1]
            cfg.config_path = chosen
            return Path(chosen)
        if existing:
            chosen = existing[-1]
    if chosen:
        current = _read_optional_config_text(cfg, chosen)
        if (current or "").strip() != text.strip():
            write_conversation_text(cfg, Path(chosen), text)
        cfg.config_path = chosen
        return Path(chosen)
    return Path(materialize_call_config(cfg, text))


def materialize_call_config(cfg: Config, text: str) -> str:
    """Write ``text`` under the work directory when one is known.

    The shared ``config/config.yaml`` is not changed. On an SSH execution host
    the file is written there, not on this machine's temporary directory. The
    returned path is the only file a later call should open.
    """
    cfg = unwrap_config(cfg)
    directory = call_config_dir(cfg)
    dest = directory / call_config_filename()
    write_conversation_text(cfg, dest, text)
    cfg.config_path = str(dest)
    return str(dest)


def adopt_call_config(cfg: Config, path: str) -> None:
    """Load one conversation's config file from the host that owns it.

    SSH mode reads through the current executor. The path is not opened on
    this machine unless this call's execution mode is local.
    """
    cfg = unwrap_config(cfg)
    named = str(path or "").strip()
    if not is_call_config_path(named):
        raise ConfigLoadError(
            "config_file must be the yeti-config file returned for this conversation"
        )
    local = Path(named).expanduser()
    if _execution_is_remote(cfg):
        loaded = load_config(
            local,
            text=read_conversation_text(cfg, local),
            resolve_paths=False,
            preserve_file_execution=True,
        )
        cfg.__dict__.update(copy.deepcopy(loaded.__dict__))
        cfg.config_path = named
        return
    if not local.is_file():
        raise ConfigLoadError(f"config file is not on this host: {named}")
    loaded = load_config(local)
    cfg.__dict__.update(copy.deepcopy(loaded.__dict__))
    cfg.config_path = str(local)


def write_reference_path(key: str, path: str, *, config_path: Path | None = None) -> Path:
    """Store an absolute reference path in this conversation's config file.

    An explicit ``config_path`` is patched in place for tests. Otherwise the
    shared ``config/config.yaml`` is left unchanged and a new timestamped file
    is written on this host, outside the checkout. A file already created for
    this call is updated in place.
    """
    if config_path is not None:
        dest = Path(config_path).expanduser()
        dest.write_text(
            _patch_reference_text(dest.read_text(encoding="utf-8"), key, path),
            encoding="utf-8",
        )
        return dest
    cfg = _CALL_CFG.get()
    if cfg is None:
        raise ConfigLoadError(
            "refusing to edit the shared config.yaml; this write belongs in one conversation's host config file"
        )
    source = str(cfg.config_path or "") or str(DEFAULT_CONFIG)
    text = _patch_reference_text(_read_host_config_text(source, cfg), key, path)
    if is_call_config_path(source):
        dest = Path(source).expanduser()
        write_conversation_text(cfg, dest, text)
        cfg.config_path = str(dest)
        return dest
    return Path(materialize_call_config(cfg, text))
