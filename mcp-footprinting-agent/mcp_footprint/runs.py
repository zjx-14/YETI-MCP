"""Build job specifications by rendering per-tool container command templates.

This module is SELF-CONTAINED: the command(s) for each caller/analysis come from
the registry (registry/tools.yaml, registry/analyses.yaml), not from any external
pipeline. A JobSpec names the final inner shell command (container exec + the
rendered tool commands), the resource profile, the image to ensure, and warnings.
The Executor turns it into an sbatch/nohup dispatch on the chosen backend.
"""

from __future__ import annotations

import math
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .net_proxy import system_proxy_shell

from .config import Config
from .executor import is_safe_path
from .job_resources import FLOOR_MEM_GB, size_caller_job
from .run_config import FINEMAP_LOCUS_GIB, fit_cpu_request, gib_per_cpu, read_host_gib_per_cpu
from .genome_refs import macs_genome_size, resolve_blacklist, resolve_fimo_root, resolve_genome_build
from .pipeline_paths import (
    PIPELINE_CONTAINER_ROOT,
    resolve_access_atac_vendor_dir,
    resolve_pipeline_repo,
)
from .registry import normalize_assay

# Registry assay label -> pipeline assay token used by drivers (e.g. HINT --assay).
_ASSAY_TOKEN = {"DNase-seq": "DNase", "ATAC-seq": "ATAC", "scATAC": "scATAC",
                "deaminase": "deaminase", "pseudo-cutsite": "pseudo-cutsite"}


def resolve_bedpe_assay(assay: str | None) -> dict[str, Any]:
    """Assay for BEDPE prep. An omission is not ATAC.

    The token selects the MACS2 Tn5 window. Local and Slurm both receive it
    through ``build_prep_spec``.
    """
    raw = str(assay or "").strip()
    if not raw:
        return {
            "ok": False,
            "assay": None,
            "assay_label": None,
            "assay_status": "unresolved",
            "source": "unspecified",
            "error": "bedpe_assay_required",
        }
    label = normalize_assay(raw)
    token = _ASSAY_TOKEN.get(label, "")
    if not token:
        return {
            "ok": False,
            "assay": None,
            "assay_label": None,
            "assay_status": "unresolved",
            "source": "unrecognized",
            "token": raw,
            "error": "bedpe_assay_unrecognized",
        }
    return {
        "ok": True,
        "assay": token,
        "assay_label": label,
        "assay_status": "confirmed",
        "source": "explicit",
    }

DOWNSTREAM_STAGES = ("motif", "motif_import", "annotation", "footprint_consensus", "unannotated_consensus", "evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping")
DOCUMENTED_DOWNSTREAM_STAGES = DOWNSTREAM_STAGES
# Upstream of the callers: peak calling produces the {peaks} that prepare_run takes.
# Kept separate from DOWNSTREAM_STAGES so run_downstream cannot be handed a stage
# that consumes a BAM rather than a footprint BED.
# Stages that run UPSTREAM of a caller, producing one of its inputs.
PREP_STAGES = (
    "peaks",
    "pseudocutsite",
    "deaminase_prep",
    "liftover_fragments",
    "scatac_pseudobulk",
    "bedpe_pseudobulk",
    "downsample",
    "peaks_fimo",
)
# Shared reference caches (no BAM). Dedicated MCP tools — not run_downstream / run_prep.
REFERENCE_STAGES = (
    "peakseq_mapdir",
    "hint_rgtdata",
    "fimo_scan",
    "cell_tf_list",
    "scprinter_cache",
    "scprinter_offline_bootstrap",
)
_ANALYSES_PATH = Path(__file__).resolve().parent.parent / "registry" / "analyses.yaml"

# Motif-informed callers that ship native TF/motif labels in footprints.bed col4.
# MILLIPEDE / FLR remain on the FIMO motif stage (pipeline benchmark_motif_step).
NATIVE_MOTIF_IMPORT_CALLERS = frozenset({
    "TOBIAS", "PIQ", "CENTIPEDE", "msCentipede", "BinDNase",
})
NATIVE_MOTIF_LABEL_MODE = {
    "TOBIAS": "motif",
    "PIQ": "motif",
    "CENTIPEDE": "motif",
    "msCentipede": "motif",
    "BinDNase": "tf",
}

# Pipeline config.global.toml evaluate defaults (per-caller filters before AUPRC).
# filter_peaks: Neph dhs_only / FLR evaluate_filter_dhs
# min_score: PIQ purity_cut=0.7; CENTIPEDE/msCentipede postpr_min_eval=0.5
EVALUATE_FILTER_DEFAULTS: dict[str, dict[str, Any]] = {
    "Neph": {"filter_peaks": True, "min_score": None},
    "FLR": {"filter_peaks": True, "min_score": None},
    "PIQ": {"filter_peaks": False, "min_score": 0.7},
    "CENTIPEDE": {"filter_peaks": False, "min_score": 0.5},
    "msCentipede": {"filter_peaks": False, "min_score": 0.5},
}

# Unified artifact filenames (must match drivers/_lib/artifact_paths.py)
SCORED_BED_NAME = "footprints_scored.bed"
ANNOTATIONS_NAME = "footprint_tf_annotations.tsv"


@dataclass
class JobSpec:
    stage: str                     # caller | motif | evaluate | ldsc | gchromvar | finemapping
    caller: str | None
    job_name: str
    inner_cmd: str
    partition: str
    cpus: int
    mem: str
    time: str
    gres: str | None = None
    warnings: list[str] = field(default_factory=list)
    output_dir: str | None = None
    image_ref: str | None = None   # primary (caller) image to ensure present before submit
    image_pull: str | None = None  # ref to pull it from if missing
    # All images used across steps (multi-container tools): [{ref, pull}]
    images: list[dict[str, str | None]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    # Assay and library size used to estimate wall time from the resource table.
    library: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        body = {
            "stage": self.stage, "caller": self.caller, "job_name": self.job_name,
            "inner_cmd": self.inner_cmd, "partition": self.partition, "cpus": self.cpus,
            "mem": self.mem, "time": self.time, "gres": self.gres, "warnings": self.warnings,
            "output_dir": self.output_dir, "image_ref": self.image_ref,
            "image_pull": self.image_pull, "images": self.images, "files": self.files,
        }
        if self.library:
            body["library"] = self.library
        return body


class _SafeDict(dict):
    """format_map helper: leaves unknown {placeholders} intact instead of raising."""
    def __missing__(self, key):  # noqa: D401
        return "{" + key + "}"


# Optional registry flags use ``--flag {name}``. Empty inputs are omitted from ``_ns``,
# so unfilled ``{name}`` must be stripped or drivers see literal ``{naked_bam}`` paths.
_UNFILLED_CLI_OPT = re.compile(r"\s+--[-\w]+\s+\{[a-zA-Z0-9_]+\}")


def _clean_rendered_command(cmd: str) -> str:
    prev = None
    while prev != cmd:
        prev = cmd
        cmd = _UNFILLED_CLI_OPT.sub("", cmd)
    return cmd


def _substitute_bind_placeholders(cfg: Config, bind_spec: str) -> str:
    """Resolve registry container.binds tokens to execution-host paths."""
    return (
        bind_spec.replace("{drivers_host}", cfg.drivers_dir)
        .replace("{pipeline_repo}", resolve_pipeline_repo(cfg))
        .replace("{access_atac_vendor}", resolve_access_atac_vendor_dir(cfg))
    )


def _ns(params: dict[str, Any]) -> "_SafeDict":
    """Namespace for rendering, with EMPTY values treated as absent.

    An empty value must render as "{name}", not as nothing. `--blacklist
    {blacklist}` with blacklist="" becomes `--blacklist  --chroms chr22`, and the
    driver's `--blacklist) X="$2"; shift 2` then eats --chroms as the value,
    leaving chr22 orphaned: "unknown arg: chr22". One unset optional silently
    corrupts every flag after it, and the error names a value the user did pass
    rather than the empty one responsible.

    Every driver already strips a "{"-prefixed value as "not supplied", so
    routing empties through that path keeps a single convention for "absent".
    Four keys ship empty — motif_db, mapdir, scprinter_data, summit_flank — so
    this is the default configuration, not an edge case.
    """
    return _SafeDict({k: v for k, v in params.items()
                      if v is not None and str(v) != ""})


# --------------------------------------------------------------------------
# Container image resolution + exec wrapping
# --------------------------------------------------------------------------
def resolve_sif_name(cfg: Config, sif: str) -> str:
    """Map a registry .sif name onto the filename that actually exists on disk.

    The registry names images the way they will be published (`hint.sif`), while
    an existing cluster may hold them under build-time names (`rgt-hint_docker.sif`).
    Without this indirection the apptainer path resolves to a file that is not
    there and every caller fails with "sif not found" — which is the state the
    cluster is in today, for all 17 entries.

    Resolution order:
      1. an explicit `execution.sif_aliases` entry — the only way to express the
         cases where the stem itself differs (hint -> rgt-hint, neph -> fp2012,
         footprint_tools -> vierstra), which no suffix rule can reach;
      2. `execution.sif_suffix` appended to the stem, for the majority that differ
         only by a build suffix;
      3. the name unchanged.

    Deliberately no filesystem probing: execution may be over SSH, so the local
    process cannot see the remote directory, and a resolver whose answer depends
    on where it runs is worse than one that is wrong in a single obvious way.
    `ensure_image` already reports a missing .sif from the exec host.
    """
    aliases = getattr(cfg.execution, "sif_aliases", None) or {}
    if sif in aliases:
        return aliases[sif]
    suffix = getattr(cfg.execution, "sif_suffix", "") or ""
    if suffix and sif.endswith(".sif"):
        return f"{sif[:-4]}{suffix}.sif"
    return sif


def _effective_max_iter(entry: dict[str, Any], method_values: dict[str, str] | None) -> int:
    """EM cap for msCentipede container selection (benchmark default may live on the entry)."""
    if method_values and "max_iter" in method_values:
        raw = method_values["max_iter"]
    else:
        bench = entry.get("benchmark_defaults") or {}
        raw = bench.get("max_iter", "0")
    try:
        return int(str(raw).strip())
    except ValueError:
        return 0


def resolve_caller_container(
    entry: dict[str, Any], method_values: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Pick primary caller container; optional ``container_maxiter`` when max_iter > 0."""
    notes: list[str] = []
    base = entry.get("container") or {}
    alt = entry.get("container_maxiter")
    if alt and _effective_max_iter(entry, method_values) > 0:
        notes.append(
            "msCentipede: using container_maxiter (yetifootprint/mscentipede-maxiter) "
            "because max_iter > 0 — required for --maxiter EM cap (pipeline benchmark parity)."
        )
        return dict(alt), notes
    return dict(base), notes


def resolve_image(cfg: Config, container: dict[str, Any]) -> tuple[str, str | None]:
    """Return (image_ref_to_run, pull_ref_or_None) for the active runtime."""
    from .docker_mirror import mirror_pull_ref

    runtime = cfg.execution.container_runtime
    spec = (container or {}).get(runtime, {})
    if runtime not in ("docker", "apptainer"):
        return "", None
    if runtime == "docker":
        # Same indirection as sif_aliases, for the same reason: the registry
        # names images as they will be PUBLISHED, and a given host may hold them
        # under the tag they were built with. Four refs had no image anywhere
        # under their registry name — two were never pushed, and two exist only
        # as tars that load as `centipede:latest` / `vierstra:latest`.
        # A lock row replaces that tag with its digest before the command exists.
        from .image_lock import execution_image_ref

        ref = spec.get("image", "")
        ref = (getattr(cfg.execution, "docker_aliases", None) or {}).get(ref, ref)
        ref = execution_image_ref(cfg, ref)
        pull = mirror_pull_ref(cfg, ref)
        return ref, pull
    # apptainer: resolve .sif under containers_dir unless absolute
    from .image_lock import apptainer_pull_ref_for_sif, lock_row_for_sif_path

    sif = spec.get("sif", "")
    sif_file = resolve_sif_name(cfg, sif) if sif else ""
    locked = apptainer_pull_ref_for_sif(cfg, sif_file) if sif_file else None
    hit = lock_row_for_sif_path(cfg, sif_file) if sif_file else None
    if hit:
        digest = str(hit[1].get("image_digest") or "").strip()
        if not digest or not locked or "@sha256:" not in locked:
            raise ValueError(
                f"{hit[0]} image lock has no usable image_digest. "
                f"Refusing to pull {spec.get('pull') or sif_file}."
            )
        stated = str(spec.get("pull") or "")
        if "@sha256:" in stated and digest.lower() not in stated.lower():
            raise ValueError(
                f"{stated} does not match the locked digest {digest} for {hit[0]}."
            )
    pull = locked or mirror_pull_ref(cfg, spec.get("pull"))
    if sif and "/" not in sif:
        sif = sif_file
        if cfg.execution.containers_dir:
            sif = f"{cfg.execution.containers_dir.rstrip('/')}/{sif}"
    return sif, pull


def _step_image_spec(cfg: Config, caller_container: dict[str, Any],
                     img_name: str | None) -> tuple[str, dict[str, Any], bool]:
    """Logical image key, container block to resolve, default GPU flag."""
    if img_name in (None, "self", ""):
        gpu = (caller_container or {}).get("compute") == "gpu"
        return "self", caller_container or {}, gpu
    key = str(img_name)
    hspec = (cfg.helper_images or {}).get(key)
    if hspec:
        return key, hspec, hspec.get("compute") == "gpu"
    return key, {}, False


def _run_preview(run: str, *, limit: int = 140) -> str:
    text = " ".join(str(run or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def collect_entry_images(cfg: Config, entry: dict[str, Any], *,
                         stage: str, self_label: str = "self") -> dict[str, Any]:
    """Enumerate container images for each command step in a registry entry."""
    container = entry.get("container") or {}
    primary_img, primary_pull = resolve_image(cfg, container)
    steps: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}

    def _record(key: str, img: str, pull: str | None, gpu: bool, step_idx: int, run: str) -> None:
        label = self_label if key == "self" else key
        steps.append({
            "step": step_idx,
            "image_key": label,
            "image": img or None,
            "pull": pull,
            "gpu": gpu,
            "run_preview": _run_preview(run),
        })
        if not img:
            return
        if label not in by_key:
            by_key[label] = {
                "image_key": label,
                "image": img,
                "pull": pull,
                "gpu": gpu,
            }
        elif gpu:
            by_key[label]["gpu"] = True

    cmds = entry.get("commands") or []
    if not cmds and primary_img:
        by_key[self_label] = {
            "image_key": self_label,
            "image": primary_img,
            "pull": primary_pull,
            "gpu": entry.get("compute") == "gpu",
        }
    for i, c in enumerate(cmds, start=1):
        if isinstance(c, dict):
            key, cont, gpu0 = _step_image_spec(cfg, container, c.get("image", "self"))
            img, pull = resolve_image(cfg, cont) if cont else ("", None)
            gpu = bool(c.get("gpu", gpu0))
            _record(key, img, pull, gpu, i, str(c.get("run", "")))
        else:
            run = str(c)
            gpu = entry.get("compute") == "gpu"
            _record("self", primary_img, primary_pull, gpu, i, run)

    unique = sorted(
        by_key.values(),
        key=lambda r: (r["image_key"] != self_label, r["image_key"]),
    )
    return {
        "stage": stage,
        "compute": entry.get("compute"),
        "unique_images": unique,
        "steps": steps,
    }


def suggested_reference_stages(entry: dict[str, Any]) -> list[str]:
    """Reference-cache stages implied by placeholders in a caller registry entry."""
    used = placeholders_in(entry)
    out: list[str] = []
    if "rgtdata" in used:
        out.append("hint_rgtdata")
    if "mapdir" in used or "assemseqdir" in used:
        out.append("peakseq_mapdir")
    if "scprinter_data" in used:
        out.extend(["scprinter_offline_bootstrap", "scprinter_cache"])
    return out


# Broad Apptainer binds; site-specific prefixes belong in execution.binds overlay.
_BROAD_BINDS = {"/"}


def _covered(path: str, root: str) -> bool:
    root = root.split(":", 1)[0].rstrip("/") or "/"
    path = path.rstrip("/") or "/"
    return path == root or path.startswith(root + "/")


def bind_dirs_for_paths(
    configured: list[str],
    values: list[object],
    *,
    container_paths: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Parent directories of job paths that are not already under a bind.

    The container does not receive a blanket filesystem-root mount. A BAM or
    reference that lives elsewhere is added as its own directory.

    ``container_paths`` are destinations inside the container, such as
    ``/opt/mcp_drivers``. They appear in the placeholder namespace so commands
    can call ``{drivers}/...``. They are not host directories, and binding them
    as host sources makes Apptainer look for a path that does not exist.
    """
    extra: list[str] = []
    have = list(configured) + extra
    mounted = {str(path).rstrip("/") for path in container_paths if str(path).strip()}
    for raw in values:
        text = str(raw or "").strip()
        if not text.startswith("/") or "{" in text:
            continue
        candidate = text.rstrip("/") or "/"
        if Path(candidate).suffix:
            candidate = str(Path(candidate).parent)
        candidate = candidate.rstrip("/") or "/"
        if candidate in _BROAD_BINDS:
            continue
        if any(candidate == mount or candidate.startswith(mount + "/") for mount in mounted):
            continue
        if any(_covered(candidate, root) for root in have):
            continue
        extra.append(candidate)
        have.append(candidate)
    return extra


def _biotools_image(image: str) -> bool:
    name = (image or "").rsplit("/", 1)[-1].split("@", 1)[0].split(":", 1)[0]
    return name in {"biotools", "biotools.sif"}


def _bind_source(spec: str) -> str:
    return (spec or "").split(":", 1)[0].rstrip("/") or "/"


def _bind_is_readonly(spec: str) -> bool:
    parts = (spec or "").split(":")
    return len(parts) >= 3 and parts[-1] == "ro"


def _covers(spec: str, path: str) -> bool:
    root = _bind_source(spec)
    target = (path or "").rstrip("/") or "/"
    return target == root or target.startswith(root + "/")


def _qualify_bind(spec: str, writable_dir: str) -> str:
    """Keep a mount writable when it contains the output. Other plain paths are read-only."""
    text = (spec or "").strip()
    if not text or ":" in text or not writable_dir:
        return text
    if _covers(text, writable_dir):
        return text.rstrip("/") or text
    source = text.rstrip("/") or text
    return f"{source}:{source}:ro"


def _writable_covers(mounts: list[str], extra: list[str], writable_dir: str) -> bool:
    for spec in list(mounts) + list(extra):
        if spec and not _bind_is_readonly(spec) and _covers(spec, writable_dir):
            return True
    return False


def _mounted(mounts: list[str], extra: list[str], path: str) -> bool:
    return any(spec and _covers(spec, path) for spec in list(mounts) + list(extra))


def _apptainer_retry_prelude() -> str:
    """Retry an Apptainer start that dies after a stalled filesystem call.

    ``apptainer exec`` on 1.4.5 has no ``--runscript-timeout`` flag. Its action
    script still uses a one-minute context. A filesystem call that blocks past
    that minute and then returns is reported as ``context deadline exceeded``
    with exit 127, after the stall is already over. The same image starts on
    the next attempt. Other failures are returned as-is.
    """
    return (
        "yeti_apptainer_exec() {\n"
        "  _yeti_attempt=1\n"
        "  while [ \"$_yeti_attempt\" -le 3 ]; do\n"
        "    _yeti_err=$(mktemp)\n"
        "    _yeti_rc=0\n"
        "    \"$@\" 2>\"$_yeti_err\" || _yeti_rc=$?\n"
        "    cat \"$_yeti_err\" >&2\n"
        "    if [ \"$_yeti_rc\" -eq 0 ]; then\n"
        "      rm -f \"$_yeti_err\"\n"
        "      return 0\n"
        "    fi\n"
        "    if ! grep -q \"context deadline exceeded\" \"$_yeti_err\"; then\n"
        "      rm -f \"$_yeti_err\"\n"
        "      return \"$_yeti_rc\"\n"
        "    fi\n"
        "    rm -f \"$_yeti_err\"\n"
        "    if [ \"$_yeti_attempt\" -eq 3 ]; then\n"
        "      echo \"container startup failed after 3 attempts: context deadline exceeded\" >&2\n"
        "      return \"$_yeti_rc\"\n"
        "    fi\n"
        "    echo \"container startup hit context deadline exceeded; retrying ($_yeti_attempt/3)\" >&2\n"
        "    _yeti_attempt=$((_yeti_attempt + 1))\n"
        "    sleep 5\n"
        "  done\n"
        "}\n"
    )


def container_exec(cfg: Config, image: str, command: str, *, gpu: bool,
                   extra_binds: list[str] | None = None,
                   cleanenv: bool = False, no_home: bool = False,
                   login_shell: bool = True,
                   writable_dir: str = "",
                   input_paths: list[str] | None = None) -> str:
    """Wrap a shell command to run inside the container for the active runtime.

    The repo's driver scripts (cfg.drivers_dir on the exec host) are bind-mounted
    read-only at cfg.execution.drivers_mount, so commands can call {drivers}/... —
    that keeps driver code in this repo instead of baked into the image.

    extra_binds are per-tool "src:dest[:ro]" mounts (e.g. overriding a file inside a
    read-only image, like TOBIAS's wilson.snake).
    cleanenv and no_home are opt-in Apptainer isolation flags. Docker does not
    inherit the host environment or home directory unless explicitly mounted.
    Set login_shell=False for images whose PATH/Python environment is replaced
    by the host's login profile when bash reads it.
    """
    from .image_lock import execution_image_ref

    image = execution_image_ref(cfg, image)
    # biotools must not inherit the host Python, PATH, or user site-packages.
    # Docker already starts with a clean environment. Apptainer does not unless
    # these flags are present, so they are mandatory for this image.
    if _biotools_image(image):
        cleanenv = True
        no_home = True
    ex = cfg.execution
    mounts = list(ex.binds)
    extra = [_qualify_bind(b, writable_dir) for b in (extra_binds or [])]
    if writable_dir and not _writable_covers(mounts, extra, writable_dir):
        raise ValueError(
            f"output directory {writable_dir} is not covered by a writable mount. "
            "The container was not started and no output file was written."
        )
    for path in input_paths or []:
        if path.startswith("/") and not _mounted(mounts, extra, path):
            raise ValueError(
                f"input {path} is not mounted into the container. "
                "The host copy was not used instead."
            )
    if cfg.drivers_dir:
        extra.insert(0, f"{cfg.drivers_dir}:{ex.drivers_mount}:ro")
    # Independent jobs do not bind or create the pipeline checkout. An explicit
    # registry bind may still name a host file; that file must already exist.
    prelude = ""
    if cfg.drivers_dir:
        quoted_drivers = shlex.quote(str(cfg.drivers_dir))
        quoted_mount = shlex.quote(str(ex.drivers_mount))
        prelude += (
            f"if [ ! -d {quoted_drivers} ]; then "
            f"echo \"Driver directory is missing on the execution host: {quoted_drivers}. "
            f"Stage drivers there before the container starts. "
            f"{quoted_mount} is only the in-container mount, not a host path.\" >&2; "
            f"exit 1; fi; "
        )
    prelude += system_proxy_shell()
    if prelude and not prelude.endswith("\n"):
        prelude += "\n"

    if ex.container_runtime == "docker":
        vols = " ".join(f"-v {shlex.quote(b)}:{shlex.quote(b)}" for b in mounts if b)
        for b in extra:
            if ":" in b:
                vols += f" -v {shlex.quote(b)}"
            else:
                vols += f" -v {shlex.quote(b)}:{shlex.quote(b)}"
        gpus = "--gpus all " if gpu else ""
        # --entrypoint bash is required, not cosmetic: several caller images set
        # ENTRYPOINT (mscentipede uses ["/bin/bash"]), and without the override
        # `docker run img bash -lc '...'` becomes `/bin/bash bash -lc '...'`, i.e.
        # bash asked to execute the FILE named bash -> "cannot execute binary
        # file", exit 126. apptainer exec ignores ENTRYPOINT, so this only ever
        # shows up in docker mode.
        shell_flag = "-lc" if login_shell else "-c"
        return (f"{prelude}docker run --rm -e http_proxy -e https_proxy -e HTTP_PROXY -e HTTPS_PROXY "
                f"--entrypoint bash {gpus}{vols} {shlex.quote(image)} "
                f"{shell_flag} {shlex.quote(command)}")
    if ex.container_runtime != "apptainer":
        raise ValueError(
            "container_runtime must be 'docker' or 'apptainer' before a container "
            f"command is built, got {ex.container_runtime!r}. "
            "An omitted runtime does not select Apptainer."
        )
    binds = " ".join(f"--bind {shlex.quote(b)}" for b in mounts if b)
    for b in extra:
        binds += f" --bind {shlex.quote(b)}"
    nv = "--nv " if gpu else ""
    isolation = ("--cleanenv " if cleanenv else "") + ("--no-home " if no_home else "")
    shell_flag = "-lc" if login_shell else "-c"
    # --cleanenv drops the host environment. Proxy variables are the only
    # forwarded names; PATH, PYTHONPATH, and user site-packages are not.
    # This Apptainer rejects a bare ``--env NAME``. The shell adds
    # ``--env NAME=value`` only when that variable is set on the host.
    forwarded = ""
    if cleanenv:
        forwarded = (
            "$(for _n in http_proxy https_proxy HTTP_PROXY HTTPS_PROXY; do "
            "eval \"_v=\\${$_n:-}\"; "
            "[ -n \"$_v\" ] && printf -- '--env %s=%q ' \"$_n\" \"$_v\"; "
            "done) "
        )
    return (
        f"{prelude}{_apptainer_retry_prelude()}"
        f"yeti_apptainer_exec apptainer exec {nv}{isolation}{forwarded}{binds} {shlex.quote(image)} "
        f"bash {shell_flag} {shlex.quote(command)}"
    )


def docker_daemon_reachable() -> tuple[bool, str]:
    """Ask the local Docker client whether its daemon answers. Does not pull or run."""
    import subprocess

    try:
        proc = subprocess.run(
            ["docker", "info"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "docker info failed").strip()
        return False, detail.splitlines()[-1]
    return True, ""


def _command_sif(inner_cmd: str, name: str) -> str:
    try:
        parts = shlex.split(inner_cmd or "")
    except ValueError:
        parts = (inner_cmd or "").split()
    for part in parts:
        if part.endswith(name):
            return part
    return ""


def container_preflight(inner_cmd: str, runtime: str, *,
                        docker_info_rc: int | None = None,
                        apptainer_present: bool | None = None,
                        sif_ready: bool | None = None,
                        lock_cfg: Config | None = None) -> str:
    """Refuse a container command whose runtime or image identity is not usable.

    ``docker_info_rc`` and ``apptainer_present`` are injected by tests. When
    they are omitted, the local client is queried and no image is pulled.
    """
    import shutil

    text = inner_cmd or ""
    uses_docker = "docker run" in text
    uses_apptainer = "apptainer exec" in text
    if not uses_docker and not uses_apptainer:
        return ""
    if runtime not in ("docker", "apptainer"):
        return (
            "container_runtime is empty. "
            "Host samtools, bedtools, MACS2, and system Python were not used."
        )
    if uses_docker and runtime != "docker":
        return "the command uses docker, but container_runtime is not docker."
    if uses_apptainer and runtime != "apptainer":
        return "the command uses apptainer, but container_runtime is not apptainer."
    if "biotools" in text and ":latest" in text and "@sha256:" not in text:
        return "biotools is still addressed by the latest tag. Refusing to run it."
    if uses_apptainer and "biotools" in text and (
        "--cleanenv" not in text or "--no-home" not in text
    ):
        return (
            "biotools Apptainer command does not isolate the host environment. "
            "PYTHONPATH, PATH, and user site-packages were not inherited."
        )
    if uses_docker:
        if docker_info_rc is None:
            ok, detail = docker_daemon_reachable()
            docker_info_rc = 0 if ok else 1
            daemon_detail = detail
        else:
            daemon_detail = "Docker daemon is not available."
        if docker_info_rc != 0:
            return (
                f"{daemon_detail} The container was not started and "
                "the command was not run with host tools."
            )
    if uses_apptainer:
        if apptainer_present is None:
            apptainer_present = shutil.which("apptainer") is not None
        if not apptainer_present:
            return (
                "apptainer is not installed. The container was not started and "
                "the command was not run with host tools."
            )
        sif = _command_sif(text, "biotools.sif")
        if sif and sif_ready is not True:
            from .image_lock import pinned_fetch_ready

            ready = sif_ready
            if ready is None:
                try:
                    ready = pinned_fetch_ready(lock_cfg or Config(), sif)
                except Exception:
                    ready = False
            if not ready:
                return (
                    "biotools.sif is missing or its sidecar digest does not match "
                    "the image lock. The container was not started."
                )
    return ""


PREP_SMOKE_STEPS = (
    "Inside biotools, print Python, numpy, pysam, samtools, bedtools, and MACS2 versions.",
    "Read the header, one record, and the index of a tiny coordinate-sorted BAM.",
    "Build one pseudobulk BAM from a minimal fragments file and barcode list.",
    "Write BMMC Ery, Mono, and HSC outputs under three separate unit directories.",
    "Scan a synthetic deaminase BAM for edits inside the container.",
    "Run MACS2 on a minimal legal treatment and read the peak file back.",
    "Confirm a failed container start leaves no peak, BAM, or edit-scan output.",
)


# --------------------------------------------------------------------------
# Template rendering
# --------------------------------------------------------------------------
# Placeholders a command may legitimately use. Anything else in a registry
# template is a typo, and typos are otherwise INVISIBLE: _SafeDict leaves an
# unmatched {foo} intact, the drivers treat a "{"-prefixed value as "not
# supplied", and the run proceeds with a silently missing input. Keep this in
# step with _params() and the per-call keywords of the build_* functions.
_CONFIG_KEYS = {
    "outdir", "threads", "genome", "genome_fasta", "motif_db", "motif_db_jaspar", "motif_db_meme", "motif_db_transfac", "fimo_root", "rgtdata",
    "chrom_sizes", "assemseqdir", "mapdir", "blacklist", "scprinter_data",
    "summit_flank", "ldsc_ref_root", "ld_reference_template", "drivers",
    "gwas_extend_bp",
}
_CALL_KEYS = {
    # build_caller_spec
    "bam", "peaks", "chip_bed", "tf", "assay", "sample",
    # build_downstream_spec
    "footprint_bed", "pip_bed", "sumstats", "tf_list", "annotations",
    "footprint_dir", "trait_id", "gwas_n", "cache_root", "score_kind",
    "label_mode", "caller", "filter_peaks", "min_score",
    # build_prep_spec
    "fragments", "fastq_r1", "fastq_r2", "pct",
    "liftover_chain", "publish_fragments",
}
# Optional, supplied only through extra=...; absent by design most of the time.
_EXTRA_KEYS = {
    "train_chroms", "test_chroms", "pre_shifted", "ldsc_chroms",
    "chrom_mode", "train_bam", "train_peaks", "train_chip_bed",
    "max_regions", "max_motifs", "min_coverage", "region_chroms", "top_n_peaks", "min_peak_width",
    "scprinter_n_seqlets", "scprinter_progress_every", "scprinter_epochs",
    "genome_size", "qvalue", "macs_args", "chroms", "min_width", "max_width",
    "resize", "top_n",
    "liftover_chain", "publish_fragments", "publish_bam", "mode", "paired_end",
    "chr",            # per-chromosome template expanded inside the driver
    "consensus_manifest",
    "motif_accessions", "calling_signal_wig",
    # LDSC munge column names. Defaults stay the Vuckovic subset (ID/ALT/REF/...).
    "snp_col", "a1_col", "a2_col", "frq_col", "beta_col", "p_col",
    # run_ldsc fills this from the workdir. It is not a config path.
    "munged_root",
    "counts_rds",
    # build_reference_spec (PeakSeq mapdir / HINT rgtdata)
    "readlen", "keep_work", "fetch_genome", "organism", "fimo_thresh",
    "force", "skip_download", "skip_index", "sample",
    # prep-stage extras
    "barcodes", "barcode_map", "cell_types", "mode", "min_cells", "max_fragment_lines",
    "call_peaks", "bwa_index", "mapq_min", "publish_bam", "seed",
    # bedpe_pseudobulk: original-BEDPE input + nucleus annotation table
    "bedpe", "ann_table",
    # Synthetic-BAM layout, used by the two prep stages that build one
    # (pseudocutsite, scatac_pseudobulk). Supplied by _paired_end_flag() through
    # extra= in their tools, AND defaulted to "1" by build_prep_spec for exactly
    # those stages — so it is never left rendering literally. Verified against a
    # real run: the rendered command carried `--paired-end 0`, and paired_end.path
    # held "0" on disk.
    "paired_end",
}
KNOWN_PLACEHOLDERS = _CONFIG_KEYS | _CALL_KEYS | _EXTRA_KEYS


def placeholders_in(entry: dict[str, Any]) -> set[str]:
    """Every {placeholder} appearing in an entry's command templates."""
    import re
    found: set[str] = set()
    for c in entry.get("commands", []) or []:
        text = c.get("run", "") if isinstance(c, dict) else str(c)
        found |= set(re.findall(r"\{([a-z_][a-z0-9_]*)\}", text))
    return found


def validate_registry(entries: dict[str, dict[str, Any]]) -> list[str]:
    """Report command placeholders that nothing can ever fill.

    Returns one message per offending entry; an empty list means every template
    is satisfiable. This is the only check that catches a typo like {fimo_rot},
    which otherwise renders literally and is read downstream as "not supplied".
    """
    problems: list[str] = []
    for name, entry in (entries or {}).items():
        unknown = sorted(placeholders_in(entry) - KNOWN_PLACEHOLDERS)
        if unknown:
            problems.append(
                f"{name}: unknown placeholder(s) {', '.join('{%s}' % u for u in unknown)} "
                f"— nothing supplies these, so they render literally and the driver "
                f"treats them as missing input")
    return problems


def _unused_extra(entry: dict[str, Any], extra: dict[str, str] | None) -> list[str]:
    """Warn about extra={} keys this entry's commands never reference.

    Same failure as an unknown placeholder, reached from the API side:
    extra={"max_regons": "10"} is accepted, ignored, and the run proceeds
    without the cap the caller asked for.
    """
    if not extra:
        return []
    used = placeholders_in(entry)
    stray = sorted(k for k in extra if k not in used)
    if not stray:
        return []
    return [f"extra key(s) {', '.join(stray)} are not used by this entry's commands "
            f"— they will be ignored. Placeholders it accepts: "
            f"{', '.join(sorted(used)) or '(none)'}"]


def _params(cfg: Config, *, outdir: str, threads: int, **inputs: Any) -> dict[str, Any]:
    """Assemble the placeholder namespace for command templates."""
    genome_token = inputs.get("genome")
    # Kept across the genome re-resolve below. Site config often has a full-library
    # FIMO tree; a caller can pass a smaller one (the demo chr19 package). Replacing
    # the caller value with an empty config path drops --fimo-root.
    explicit_fimo = str(inputs.get("fimo_root") or "").strip()
    if genome_token:
        build, fasta, sizes = resolve_genome_build(cfg, str(genome_token))
    else:
        build, fasta, sizes = "", "", ""
    base = {
        "outdir": outdir, "threads": threads,
        "genome": build, "genome_fasta": fasta, "chrom_sizes": sizes,
        "motif_db": cfg.motif_db,
        # Fall back to the generic value so a config that sets only
        # motif_db keeps working.
        "motif_db_jaspar": cfg.motif_db_jaspar or cfg.motif_db,
        "motif_db_meme": cfg.motif_db_meme or cfg.motif_db,
        "motif_db_transfac": cfg.motif_db_transfac or cfg.motif_db,
        "rgtdata": cfg.rgtdata,
        "fimo_root": resolve_fimo_root(cfg, build),
        "assemseqdir": cfg.assemseqdir, "mapdir": cfg.mapdir,
        "blacklist": resolve_blacklist(cfg, build),
        "scprinter_data": cfg.scprinter_data,
        "summit_flank": cfg.summit_flank,
        "ldsc_ref_root": cfg.ldsc_ref_root,
        "ld_reference_template": cfg.ld_reference_template,
        "gwas_extend_bp": int((cfg.benchmark_gwas or {}).get("extend_bp", 0)),
        "drivers": cfg.execution.drivers_mount,  # in-container path to repo driver scripts
    }
    base.update({k: v for k, v in inputs.items() if v is not None})
    # Request-level genome token re-resolves refs unless caller overrode paths explicitly.
    if inputs.get("genome") and not any(
        inputs.get(k) for k in ("genome_fasta", "chrom_sizes", "blacklist")
    ):
        b2, fa2, sz2 = resolve_genome_build(cfg, str(inputs["genome"]))
        base["genome"] = b2
        base["genome_fasta"] = fa2
        base["chrom_sizes"] = sz2
        base["blacklist"] = resolve_blacklist(cfg, b2)
        if explicit_fimo:
            base["fimo_root"] = explicit_fimo
        else:
            base["fimo_root"] = resolve_fimo_root(cfg, b2)
    # MACS2 -g follows the assembly unless the caller passed genome_size.
    if not str(inputs.get("genome_size") or "").strip() and str(base.get("genome") or "").strip():
        base["genome_size"] = macs_genome_size(str(base["genome"]))
    return base


def _check_required(entry: dict[str, Any], params: dict[str, Any]) -> list[str]:
    req = (entry.get("inputs") or {}).get("required", [])
    missing = [k for k in req if not params.get(k)]
    return [f"Missing required input '{k}'." for k in missing]


def _render_commands(entry: dict[str, Any], params: dict[str, Any]) -> list[str]:
    ns = _ns(params)
    return [
        _clean_rendered_command(str(cmd).format_map(ns))
        for cmd in entry.get("commands", [])
    ]


def _mem_gb(text: str) -> int:
    raw = str(text).strip().upper()
    if raw.endswith("G"):
        return int(math.ceil(float(raw[:-1])))
    if raw.endswith("M"):
        return max(1, int(math.ceil(float(raw[:-1]) / 1024)))
    return int(math.ceil(float(raw)))


def _machine_gib_per_cpu(slurm) -> float | None:
    share = gib_per_cpu(int(slurm.node_mem_mb or 0), int(slurm.node_cpus or 0))
    return share if share else read_host_gib_per_cpu()


def _resources(cfg: Config, entry: dict[str, Any], *, stage: str, name: str,
               params: dict[str, Any]) -> tuple[str, int, str, str, str | None, bool, str, int]:
    """Return partition, cpus, mem, time, gres, gpu, note, command threads.

    Command threads are the cores the program should use. Allocated CPUs can
    be higher when a thread needs more memory than the machine gives one CPU.
    """
    slurm = cfg.execution.slurm
    gpu = entry.get("compute") == "gpu"
    partition = entry.get("partition") or (slurm.gpu_partition if gpu else slurm.partition)
    gres = "gpu:1" if gpu else None
    share = _machine_gib_per_cpu(slurm)
    if stage == "caller":
        sized = size_caller_job(
            name,
            assay=params.get("_assay") or params.get("assay"),
            depth=params.get("_depth"),
            n_reads=_optional_float(params.get("_n_reads")),
            n_fragments=_optional_float(params.get("_n_fragments")),
            n_barcodes=_optional_float(params.get("_n_barcodes")),
            n_cut_sites=_optional_float(params.get("_n_cut_sites")),
            decided_estimate=_planned_resource_estimate(
                name, params.get("_assay") or params.get("assay"),
            ),
        )
        cpus, mem_gb, threads = fit_cpu_request(
            _mem_gb(str(sized["mem"])), int(sized["cpus"]), share, int(slurm.user_cpu_cap or 0))
        note = sized["note"]
        if cpus > threads:
            note += (f" {threads} threads on {cpus} CPUs so {mem_gb}G stays within "
                     f"the node's {share:.2f}G per CPU.")
        return partition, cpus, f"{mem_gb}G", sized["time"], gres, gpu, note, threads
    threads = max(1, int(slurm.cpus))
    if stage == "finemapping":
        # One single-threaded locus per core. Memory is the measured fit, not the 32G floor.
        mem_gb = FINEMAP_LOCUS_GIB * threads
    else:
        mem_gb = max(FLOOR_MEM_GB, _mem_gb(str(entry.get("default_mem", slurm.mem))))
    cpus, mem_gb, threads = fit_cpu_request(
        mem_gb, threads, share, int(slurm.user_cpu_cap or 0))
    note = ""
    if stage == "finemapping" or cpus > threads:
        idle = cpus - threads
        share_bit = f", node {share:.2f}G/CPU" if share else ""
        note = (f"{threads} threads on {cpus} CPUs, {mem_gb}G"
                + (f" ({idle} CPUs left idle)" if idle else "")
                + share_bit + ".")
    return partition, cpus, f"{mem_gb}G", slurm.time, gres, gpu, note, threads


def _planned_resource_estimate(caller: str, assay: str | None = None) -> dict[str, Any] | None:
    """Use the plan's resource decision when this job is that caller and assay.

    The recommendation, the plan, and Slurm then share one wall and one memory
    choice. A different caller or assay sizes itself from the resource engine.
    ``size_caller_job`` still checks scale, profile, and model identity.
    """
    try:
        from .request_plan import current_request_plan
    except Exception:
        return None
    plan = current_request_plan() or {}
    if str(plan.get("caller") or "") != caller:
        return None
    plan_assay = plan.get("assay")
    if assay and plan_assay and normalize_assay(str(assay)) != normalize_assay(str(plan_assay)):
        return None
    recommendation = plan.get("recommendation")
    if not isinstance(recommendation, dict):
        return None
    estimate = recommendation.get("resource_estimate")
    if not isinstance(estimate, dict):
        return None
    decision = estimate.get("resource_decision")
    if not isinstance(decision, dict):
        return None
    stamped_caller = decision.get("caller")
    if stamped_caller and str(stamped_caller) != caller:
        return None
    stamped_assay = decision.get("assay")
    if assay and stamped_assay and normalize_assay(str(stamped_assay)) != normalize_assay(str(assay)):
        return None
    return estimate


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _assemble(cfg: Config, entry: dict[str, Any], *, stage: str, name: str,
              job_name: str, outdir: str, params: dict[str, Any],
              method_values: dict[str, str] | None = None) -> JobSpec:
    """Common builder: validate inputs, render+wrap commands, set resources."""
    partition, cpus, mem, time, gres, gpu, note, threads = _resources(
        cfg, entry, stage=stage, name=name, params=params)
    params["threads"] = threads
    container, container_notes = resolve_caller_container(entry, method_values)
    image, pull = resolve_image(cfg, container)
    warnings: list[str] = list(container_notes)
    if note:
        warnings.append(note)
    warnings += _check_required(entry, params)
    warnings += [w for w in (_validate_paths(*[v for v in params.values() if isinstance(v, str)]))]

    # Per-tool extra binds (e.g. override a file inside a read-only image). Placeholders
    # resolve to bind SOURCES on the execution host ({drivers_host}, {pipeline_repo}, …).
    extra_binds = [_substitute_bind_placeholders(cfg, str(b)) for b in container.get("binds", [])]
    data_binds = bind_dirs_for_paths(
        cfg.execution.binds,
        list(params.values()) + [outdir, cfg.runs_root],
        container_paths=(cfg.execution.drivers_mount, PIPELINE_CONTAINER_ROOT),
    )

    # Each command is a string (run in the caller image) OR a dict {image, run}
    # where image names a helper (e.g. "biotools") or "self" for the caller image.
    ns = _ns(params)
    steps = [f"mkdir -p {shlex.quote(outdir)}"]
    images: list[dict[str, str | None]] = []
    if image:
        images.append({"ref": image, "pull": pull})
    for c in entry.get("commands", []):
        step_container = container
        if isinstance(c, dict):
            img_name = c.get("image", "self")
            run = _clean_rendered_command(str(c.get("run", "")).format_map(ns))
            if img_name in (None, "self", ""):
                step_img, step_pull, step_gpu = image, pull, gpu
            else:
                hspec = cfg.helper_images.get(img_name)
                if not hspec:
                    warnings.append(f"{name}: unknown helper image '{img_name}' "
                                    "(add it under helper_images in config).")
                    step_img, step_pull, step_gpu = "", None, False
                else:
                    step_container = hspec
                    step_img, step_pull = resolve_image(cfg, hspec)
                    # A helper step is CPU unless it (or its image) asks for the GPU —
                    # e.g. finemo call-hits runs on cuda inside the caller's GPU job.
                    step_gpu = bool(c.get("gpu", hspec.get("compute") == "gpu"))
                    if step_img and not any(i["ref"] == step_img for i in images):
                        images.append({"ref": step_img, "pull": step_pull})
        else:
            run = _clean_rendered_command(str(c).format_map(ns))
            step_img, step_pull, step_gpu = image, pull, gpu
        if not step_img:
            warnings.append(f"No {cfg.execution.container_runtime} image for a step of {name}.")
        step_binds = list(data_binds)
        if step_container is container:
            step_binds.extend(extra_binds)
        steps.append(container_exec(cfg, step_img, run, gpu=step_gpu,
                                    extra_binds=step_binds,
                                    cleanenv=bool(step_container.get("cleanenv", False)),
                                    no_home=bool(step_container.get("no_home", False)),
                                    login_shell=bool(step_container.get("login_shell", True)),
                                    writable_dir=outdir))
    inner = " && \\\n".join(steps)

    if entry.get("command_status") == "template":
        warnings.append(f"{name}: command_status=template — verify the command matches your "
                        "published container before trusting results.")
    warnings += list(entry.get("caveats", []))
    if entry.get("maturity") == "blocked":
        warnings.append(f"{name} is marked 'blocked' — likely to fail until its image/data are staged.")

    return JobSpec(stage=stage, caller=(name if stage == "caller" else None),
                   job_name=job_name, inner_cmd=inner, partition=partition, cpus=cpus,
                   mem=mem, time=time, gres=gres, warnings=warnings, output_dir=outdir,
                   image_ref=image, image_pull=pull, images=images)


def _validate_paths(*paths: str | None) -> list[str]:
    bad = [p for p in paths if p and _looks_like_path(p) and not is_safe_path(p)]
    return [f"Unsafe path rejected: {p}" for p in bad]


def _looks_like_path(v: str) -> bool:
    return v.startswith("/") or v.startswith("./") or v.endswith((".bam", ".bed", ".fa", ".fasta"))


# --------------------------------------------------------------------------
# Public builders
# --------------------------------------------------------------------------
def resolve_caller_assay_token(assay: str | None, caller_info: dict[str, Any]) -> str:
    """Map a confirmed assay to the driver token.

    An omitted or unknown assay is not DNase. An assay the catalog does not
    list for this caller is not rewritten to one it does list. ``pseudo-cutsite``
    stays that token; membership uses the deaminase family.
    """
    from .registry import caller_supports

    text = str(assay or "").strip()
    if not text:
        raise ValueError("assay is required; DNase was not assumed")
    canon = normalize_assay(text)
    token = _ASSAY_TOKEN.get(canon)
    if not token:
        raise ValueError(
            f"assay {text!r} is not a footprint assay; DNase was not assumed"
        )
    if not caller_supports(caller_info, assay=canon, task=""):
        listed = ", ".join(str(item) for item in (caller_info.get("assays") or []))
        raise ValueError(
            f"assay {canon} is not listed for this caller"
            f" (listed: {listed}); ask the user to choose another caller or assay"
        )
    return token


def build_caller_spec(cfg: Config, caller_info: dict[str, Any], caller_name: str, *,
                      outdir: str, bam: str, peaks: str | None = None,
                      motif_db: str | None = None, chip_bed: str | None = None,
                      tf: str | None = None, sample: str | None = None,
                      assay: str | None = None,
                      depth: str | None = None,
                      n_reads: float | None = None,
                      n_fragments: float | None = None,
                      n_barcodes: float | None = None,
                      n_cut_sites: float | None = None,
                      count_source: str | None = None,
                      count_note: str | None = None,
                      bam_path: str | None = None,
                      extra: dict[str, str] | None = None,
                      method_values: dict[str, str] | None = None) -> JobSpec:
    """Build a footprint-calling job from the caller's registry entry."""
    assay_token = resolve_caller_assay_token(assay, caller_info)
    params = _params(cfg, outdir=outdir, threads=cfg.execution.slurm.cpus,
                     bam=bam, peaks=peaks, chip_bed=chip_bed, tf=tf, assay=assay_token,
                     sample=(sample or caller_name.lower()),
                     **{k: v for k, v in (extra or {}).items()})
    params["_assay"] = assay
    params["_depth"] = depth
    params["_n_reads"] = n_reads
    params["_n_fragments"] = n_fragments
    params["_n_barcodes"] = n_barcodes
    params["_n_cut_sites"] = n_cut_sites
    if motif_db:  # request-level override of the configured default
        params["motif_db"] = motif_db
        # TOBIAS and CENTIPEDE read {motif_db_meme}. The override has to reach
        # that placeholder; writing only motif_db leaves the site-wide file.
        if "motif_db_meme" in placeholders_in(caller_info):
            params["motif_db_meme"] = motif_db
    spec = _assemble(cfg, caller_info, stage="caller", name=caller_name,
                     job_name=f"fp_{caller_name.lower()}", outdir=outdir, params=params,
                     method_values=method_values)
    spec.library = {
        "assay": assay,
        "depth": depth,
        "n_reads": n_reads,
        "n_fragments": n_fragments,
        "n_barcodes": n_barcodes,
        "n_cut_sites": n_cut_sites,
        "count_source": count_source,
        "count_note": count_note,
        "bam": bam_path or params.get("bam"),
    }
    # ``genome`` is consumed by ``_params`` (FASTA, blacklist, MACS2 -g) even
    # when the caller command has no ``{genome}`` placeholder.
    warn_extra = {k: v for k, v in (extra or {}).items() if k != "genome"}
    spec.warnings = _unused_extra(caller_info, warn_extra) + spec.warnings
    spec.inner_cmd = independent_caller_preamble(caller_name) + spec.inner_cmd
    return spec


def independent_caller_preamble(caller_name: str) -> str:
    """Job-shell lines sbatch.py sets for this caller, outside the container.

    Every pipeline job sets ``umask 002``. TOBIAS then raises the open-file
    limit: BINDetect opens one temporary BED per motif after the scan, and the
    container inherits this process's limit. TraceBIND exports
    ``PYTHONUNBUFFERED``; that container does not use ``--cleanenv``, so the
    job shell is the same place as the benchmark preamble. ``PYTHONPATH`` to
    the pipeline checkout, and scPrinter benchmark phase variables, stay on
    the benchmark body. An independent scPrinter job is the full run, which
    is the phase that does not export those variables.
    """
    lines = ["umask 002"]
    name = str(caller_name).casefold().replace("-", "").replace("_", "")
    if name == "tobias":
        lines.append("ulimit -n 65536 2>/dev/null || true")
    elif name == "tracebind":
        lines.append("export PYTHONUNBUFFERED=1")
    return "\n".join(lines) + "\n"


def load_analyses() -> dict[str, dict[str, Any]]:
    if not _ANALYSES_PATH.is_file():
        return {}
    return yaml.safe_load(_ANALYSES_PATH.read_text()) or {}


def build_prep_spec(cfg: Config, stage: str, *, outdir: str,
                    bam: str | None = None, peaks: str | None = None,
                    sample: str | None = None, assay: str | None = None,
                    blacklist: str | None = None,
                    fragments: str | None = None,
                    fastq_r1: str | None = None, fastq_r2: str | None = None,
                    pct: str | int | None = None,
                    extra: dict[str, str] | None = None) -> JobSpec:
    """Build an upstream prep job (peaks, pseudocutsite, scatac, …)."""
    if stage not in PREP_STAGES:
        raise ValueError(f"Unknown prep stage '{stage}'. Choose from {', '.join(PREP_STAGES)}.")
    entry = load_analyses().get(stage)
    if not entry:
        raise ValueError(f"No registry entry for prep stage '{stage}' in analyses.yaml.")
    # An omitted assay is not ATAC. scATAC and deaminase stages name themselves.
    # Peak calling and BEDPE stay blank so the driver refuses the Tn5 window.
    stage_assay = {
        "scatac_pseudobulk": "scATAC",
        "pseudocutsite": "deaminase",
        "deaminase_prep": "deaminase",
    }
    if stage == "bedpe_pseudobulk":
        resolved_assay = resolve_bedpe_assay(assay)
        assay_token = resolved_assay["assay"] or ""
    elif assay:
        assay_token = _ASSAY_TOKEN.get(normalize_assay(assay), "")
    else:
        assay_token = stage_assay.get(stage, "")
    params = _params(cfg, outdir=outdir, threads=cfg.execution.slurm.cpus,
                     bam=bam, peaks=peaks, fragments=fragments,
                     fastq_r1=fastq_r1, fastq_r2=fastq_r2, pct=pct,
                     assay=assay_token, sample=(sample or stage),
                     **{k: v for k, v in (extra or {}).items()})
    if blacklist:
        params["blacklist"] = blacklist
    # Defaults that drivers treat as "{placeholder}" when empty
    if stage == "deaminase_prep" and not params.get("bwa_index"):
        params["bwa_index"] = params.get("genome_fasta") or ""
    if stage == "downsample" and not params.get("seed"):
        params["seed"] = "1"
    if stage == "bedpe_pseudobulk" and not params.get("mode"):
        params["mode"] = "by-celltype"
    if stage in ("scatac_pseudobulk", "pseudocutsite") and not params.get("paired_end"):
        params["paired_end"] = "1"
    if stage == "peaks_fimo" and not params.get("tf_list"):
        params["tf_list"] = cfg.tf_list or ""
    spec = _assemble(cfg, entry, stage=stage, name=stage, job_name=f"fp_{stage}",
                     outdir=outdir, params=params)
    # ``genome`` selects FASTA / blacklist / MACS2 -g inside ``_params`` even
    # when the stage command has no ``{genome}`` placeholder.
    warn_extra = {k: v for k, v in (extra or {}).items() if k != "genome"}
    spec.warnings = _unused_extra(entry, warn_extra) + spec.warnings
    return spec


def build_reference_spec(cfg: Config, stage: str, *, outdir: str,
                         mapdir: str | None = None,
                         assemseqdir: str | None = None,
                         rgtdata: str | None = None,
                         readlen: int | str | None = None,
                         keep_work: bool | str | None = None,
                         fetch_genome: bool | str | None = None,
                         organism: str | None = None,
                         extra: dict[str, str] | None = None) -> JobSpec:
    """Build a shared-reference bootstrap job (PeakSeq mapdir / HINT rgtdata).

    These stages do not take a BAM. Outputs land under ``mapdir`` / ``rgtdata``
    (config defaults or explicit overrides); ``outdir`` holds the job log/spec.
    """
    if stage not in REFERENCE_STAGES:
        raise ValueError(
            f"Unknown reference stage '{stage}'. Choose from {', '.join(REFERENCE_STAGES)}.")
    entry = load_analyses().get(stage)
    if not entry:
        raise ValueError(f"No registry entry for reference stage '{stage}' in analyses.yaml.")
    supplied = dict(extra or {})
    genome = supplied.pop("genome", None)
    if genome is None and stage == "peakseq_mapdir":
        genome = cfg.genome
    params = _params(
        cfg, outdir=outdir, threads=cfg.execution.slurm.cpus,
        genome=genome,
        mapdir=(mapdir if mapdir is not None else cfg.mapdir),
        assemseqdir=(assemseqdir if assemseqdir is not None else cfg.assemseqdir),
        rgtdata=(rgtdata if rgtdata is not None else cfg.rgtdata),
        readlen=readlen,
        keep_work=("1" if keep_work in (True, 1, "1", "true", "TRUE", "yes", "on") else
                   ("0" if keep_work is not None else None)),
        fetch_genome=("1" if fetch_genome in (True, 1, "1", "true", "TRUE", "yes", "on") else
                      ("0" if fetch_genome is not None else "0")),
        organism=(organism or ""),
        **supplied,
    )
    if stage == "peakseq_mapdir" and params.get("keep_work") in (None, ""):
        params["keep_work"] = "0"
    if stage == "peakseq_mapdir" and not params.get("readlen"):
        # Leave empty so the driver fails with a clear message; merlen is assay-specific.
        pass
    if stage == "fimo_scan" and not params.get("fimo_thresh"):
        params["fimo_thresh"] = "1e-4"
    if stage == "scprinter_offline_bootstrap":
        for key in ("skip_download", "skip_index", "force"):
            if params.get(key) in (None, ""):
                params[key] = "0"
        if not str(params.get("scprinter_data") or "").strip():
            params["scprinter_data"] = cfg.scprinter_data
    spec = _assemble(cfg, entry, stage=stage, name=stage, job_name=f"fp_{stage}",
                     outdir=outdir, params=params)
    spec.warnings = _unused_extra(entry, extra) + spec.warnings
    if stage == "hint_rgtdata" and params.get("fetch_genome") in ("0", 0, False, None, ""):
        spec.warnings.insert(
            0,
            "fetch_genome=0: if genome_*.fa is missing the job will exit and tell you to "
            "pre-stage rgtdata OR re-run with fetch_genome=1 on a networked host.")
    return spec


def build_downstream_spec(cfg: Config, stage: str, *, outdir: str,
                          footprint_bed: str | None = None, chip_bed: str | None = None,
                          pip_bed: str | None = None, sumstats: str | None = None,
                          motif_db: str | None = None, tf: str | None = None,
                          tf_list: str | None = None, annotations: str | None = None,
                          footprint_dir: str | None = None, peaks: str | None = None,
                          trait_id: str | None = None, gwas_n: int | None = None,
                          label_mode: str | None = None, caller: str | None = None,
                          filter_peaks: bool | str | None = None,
                          min_score: float | str | None = None,
                          extra: dict[str, str] | None = None,
                          contract: dict | None = None) -> JobSpec:
    """Build a downstream-analysis job from registry/analyses.yaml.

    A frozen ``contract`` replaces every scientific path. This function does not
    invent a footprints.bed path when that contract is present.
    """
    if contract is not None:
        if not contract.get("ok"):
            raise ValueError(str(contract.get("reason") or "BLOCKED"))
        argv = contract.get("argv") if isinstance(contract.get("argv"), dict) else {}
        required = [str(item) for item in contract.get("required_args") or []]
        missing = [name for name in required if not argv.get(name)]
        if missing:
            raise ValueError("BLOCKED: " + ", ".join(missing))
        footprint_bed = argv.get("footprint_bed")
        chip_bed = argv.get("chip_bed", chip_bed)
        pip_bed = argv.get("pip_bed")
        sumstats = argv.get("sumstats")
        motif_db = argv.get("motif_db", motif_db)
        annotations = argv.get("annotations", annotations)
        footprint_dir = argv.get("footprint_dir")
        peaks = argv.get("peaks")
        if argv.get("ldsc_ref_root"):
            extra = dict(extra or {})
            extra["ldsc_ref_root"] = argv["ldsc_ref_root"]
        if argv.get("ld_reference_template"):
            extra = dict(extra or {})
            extra["ld_reference_template"] = argv["ld_reference_template"]
    if stage not in DOWNSTREAM_STAGES:
        raise ValueError(f"Unknown downstream stage '{stage}'. "
                         f"Choose from {', '.join(DOWNSTREAM_STAGES)}.")
    analyses = load_analyses()
    entry = analyses.get(stage)
    if not entry:
        raise ValueError(f"No registry entry for analysis stage '{stage}' in analyses.yaml.")
    # `caller` is also a named parameter of this function, so an extra={"caller": ...}
    # would splat a duplicate keyword into _params() and raise TypeError. Fold it into
    # the named parameter instead — callers reach for `extra` first, and a hard error
    # there is how the wellington score direction silently failed to be applied.
    extra = dict(extra or {})
    if caller is None:
        caller = extra.pop("caller", None)
    else:
        extra.pop("caller", None)
    params = _params(cfg, outdir=outdir, threads=cfg.execution.slurm.cpus,
                     footprint_bed=footprint_bed, chip_bed=chip_bed, pip_bed=pip_bed,
                     sumstats=sumstats, tf=tf, tf_list=(tf_list or cfg.tf_list),
                     annotations=annotations, footprint_dir=footprint_dir, peaks=peaks,
                     trait_id=(trait_id or "trait"), gwas_n=gwas_n,
                     label_mode=label_mode, caller=caller,
                     filter_peaks=filter_peaks, min_score=min_score,
                     **extra)
    if stage == "ldsc":
        for key, default in (
            ("snp_col", "ID"), ("a1_col", "ALT"), ("a2_col", "REF"),
            ("frq_col", "ALT_FREQ"), ("beta_col", "EFFECT"), ("p_col", "P"),
        ):
            if not params.get(key):
                params[key] = default
    if motif_db:
        params["motif_db"] = motif_db
    if stage == "motif_import" and not params.get("label_mode"):
        params["label_mode"] = native_label_mode_for_caller(str(caller or params.get("caller") or ""))
    if stage == "evaluate":
        from .reference_set import apply_evaluate_ground_truth_defaults

        apply_evaluate_ground_truth_defaults(cfg, params)
        if caller:
            defaults = evaluate_filter_defaults_for_caller(caller)
            if params.get("filter_peaks") in (None, "") and defaults.get("filter_peaks"):
                params["filter_peaks"] = "1"
            if params.get("min_score") in (None, "") and defaults.get("min_score") is not None:
                params["min_score"] = str(defaults["min_score"])
            if not params.get("caller"):
                params["caller"] = caller
    spec = _assemble(cfg, entry, stage=stage, name=stage, job_name=f"fp_{stage}",
                     outdir=outdir, params=params)
    # `genome` selects FASTA, FIMO, and MACS -g inside _params.
    visible_extra = {key: value for key, value in extra.items() if key != "genome"}
    spec.warnings = _unused_extra(entry, visible_extra) + spec.warnings
    if stage == "gchromvar" and not pip_bed:
        spec.warnings.insert(0, "g-chromVAR REQUIRES a finemapping PIP BED. None provided — "
                             "run the 'finemapping' stage first (or use LDSC, which needs no PIP).")
    return spec


def calling_motif_requirement(caller: str) -> str | None:
    """Motif input the caller itself needs before it can score footprints.

    ``motif_database``: TOBIAS and PIQ score the supplied motif database.
    ``motif_database_scan``: CENTIPEDE scans sites from that database during the call.
    ``fimo_intervals``: BinDNase and msCentipede read an existing FIMO interval tree.
    The later annotation table only reformats labels the call already wrote.
    """
    key = str(caller or "").strip()
    groups = (
        ("motif_database", ("TOBIAS", "PIQ")),
        ("motif_database_scan", ("CENTIPEDE",)),
        ("fimo_intervals", ("BinDNase", "msCentipede")),
    )
    folded = key.lower()
    for kind, names in groups:
        if key in names or any(name.lower() == folded for name in names):
            return kind
    return None


def motif_stage_for_caller(caller: str) -> str:
    """Return ``motif_import`` for native-label informed callers, else ``motif`` (FIMO)."""
    key = str(caller or "").strip()
    if key in NATIVE_MOTIF_IMPORT_CALLERS:
        return "motif_import"
    for name in NATIVE_MOTIF_IMPORT_CALLERS:
        if name.lower() == key.lower():
            return "motif_import"
    return "motif"


def default_downstream_stages_for_caller(caller: str) -> list[str]:
    """Caller, then annotation, then the motif stage that this caller can actually feed.

    FIMO-only callers run the motif stage before annotation so the annotation
    stage reads a provenance-checked table instead of inventing labels.
    """
    import sys

    lib = Path(__file__).resolve().parent.parent / "drivers" / "_lib"
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    from motif_annotation import annotation_workflow

    return annotation_workflow(caller)


def plan_container_requirements(
    cfg: Config,
    *,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
) -> dict[str, Any]:
    """Resolve images per workflow stage from registry YAML (tools + analyses)."""
    analyses = load_analyses()
    runtime = cfg.execution.container_runtime
    stages_out: list[dict[str, Any]] = []
    union: dict[str, dict[str, Any]] = {}

    def _merge(collected: dict[str, Any]) -> None:
        stages_out.append(collected)
        for row in collected.get("unique_images") or []:
            key = row["image_key"]
            if key not in union:
                union[key] = dict(row)
            elif row.get("gpu"):
                union[key]["gpu"] = True

    if include_all_callers or not caller:
        from .user_methods import load_effective_registry

        registry = load_effective_registry(cfg)
        caller_summaries: dict[str, Any] = {}
        for name, info in sorted(registry.items()):
            if not isinstance(info, dict) or not info.get("container"):
                continue
            coll = collect_entry_images(cfg, info, stage=f"caller:{name}", self_label=name)
            caller_summaries[name] = {
                "unique_images": coll["unique_images"],
                "compute": coll.get("compute"),
                "reference_stages": suggested_reference_stages(info),
            }
            for row in coll["unique_images"]:
                key = row["image_key"]
                if key not in union:
                    union[key] = dict(row)
                elif row.get("gpu"):
                    union[key]["gpu"] = True
        return {
            "ok": True,
            "runtime": runtime,
            "mode": "all_callers",
            "callers": caller_summaries,
            "union_images": sorted(union.values(), key=lambda r: r["image_key"]),
            "hint": "Pass caller=<name> for step-by-step images including downstream analyses.",
        }

    from .user_methods import load_effective_registry
    from .registry import get_caller

    reg = load_effective_registry(cfg)
    info = get_caller(reg, caller)
    _merge(collect_entry_images(cfg, info, stage=f"caller:{caller}", self_label=caller))

    for st in prep or []:
        ent = analyses.get(st)
        if ent:
            _merge(collect_entry_images(cfg, ent, stage=f"prep:{st}", self_label=st))

    ds = downstream if downstream is not None else default_downstream_stages_for_caller(caller)
    for st in ds:
        ent = analyses.get(st)
        if ent:
            _merge(collect_entry_images(cfg, ent, stage=f"downstream:{st}", self_label=st))

    refs = reference if reference is not None else suggested_reference_stages(info)
    for st in refs:
        ent = analyses.get(st)
        if ent:
            _merge(collect_entry_images(cfg, ent, stage=f"reference:{st}", self_label=st))

    return {
        "ok": True,
        "runtime": runtime,
        "caller": caller,
        "downstream_stages": ds,
        "prep_stages": prep or [],
        "reference_stages": refs,
        "stages": stages_out,
        "union_images": sorted(union.values(), key=lambda r: r["image_key"]),
    }


def workflow_image_keys(
    cfg: Config,
    *,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
) -> list[str]:
    """``image_key`` values from ``plan_container_requirements`` (deduped, ordered)."""
    plan = plan_container_requirements(
        cfg,
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        include_all_callers=include_all_callers,
    )
    keys: list[str] = []
    seen: set[str] = set()
    for row in plan.get("union_images") or []:
        key = str(row.get("image_key") or "").strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def native_label_mode_for_caller(caller: str) -> str:
    key = str(caller or "").strip()
    if key in NATIVE_MOTIF_LABEL_MODE:
        return NATIVE_MOTIF_LABEL_MODE[key]
    for name, mode in NATIVE_MOTIF_LABEL_MODE.items():
        if name.lower() == key.lower():
            return mode
    return "motif"


def evaluate_filter_defaults_for_caller(caller: str) -> dict[str, Any]:
    """Return evaluate prepare defaults (filter_peaks / min_score) for a caller."""
    key = str(caller or "").strip()
    if key in EVALUATE_FILTER_DEFAULTS:
        return dict(EVALUATE_FILTER_DEFAULTS[key])
    for name, defaults in EVALUATE_FILTER_DEFAULTS.items():
        if name.lower() == key.lower():
            return dict(defaults)
    return {"filter_peaks": False, "min_score": None}
