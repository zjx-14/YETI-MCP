"""Preflight: user inputs, shared references, and execution environment for a caller run."""

from __future__ import annotations

import shlex
from typing import Any

from .config import Config
from .genome_refs import resolve_blacklist, resolve_fimo_root, resolve_genome_build
from .method_identity import canonical_method_id
from .peaks_plan import assay_is_scatac
from .prep_chain import infer_input_kind
from .registry import assay_family, caller_requires_peaks, get_caller, normalize_assay
from .runs import placeholders_in, plan_container_requirements, resolve_image

# Must match drivers/scprinter/ensure_scprinter_cache.sh REQUIRED=(...)
SCPRINTER_CACHE_FILES: tuple[str, ...] = (
    "TFBS_model_py.pt",
    "nucleosome_model_py.pt",
    "dispersion_model_py.h5",
    "hg38_bias_v2.h5",
    "gencode_v41_GRCh38.fa.gz",
    "gencode_v41_GRCh38.gff3.gz",
)

# Offline benchmark units (use_scprinter_cache_only) require pre-built indexes.
SCPRINTER_OFFLINE_INDEX_FILES: tuple[str, ...] = (
    "gencode_v41_GRCh38.fa.gz.decomp",
    "gencode_v41_GRCh38.fa.gz.decomp.fai",
    "gencode_v41_GRCh38.gff3.gz.decomp",
    "gencode_v41_GRCh38.gff3.gz.decomp.db",
)


def _caller_params(
    cfg: Config,
    *,
    genome_build: str,
    genome_fasta: str,
    chrom_sizes: str,
    bam: str | None,
    peaks: str | None,
    fragments: str | None,
    fastq_r1: str | None,
    motif_db: str | None,
    chip_bed: str | None,
    tf: str | None,
    extra: dict[str, str] | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "outdir": "/placeholder",
        "threads": 4,
        "genome": genome_build,
        "genome_fasta": genome_fasta,
        "chrom_sizes": chrom_sizes,
        "motif_db": motif_db or cfg.motif_db,
        "motif_db_jaspar": cfg.motif_db_jaspar or cfg.motif_db,
        "motif_db_meme": cfg.motif_db_meme or cfg.motif_db,
        "motif_db_transfac": cfg.motif_db_transfac or cfg.motif_db,
        "rgtdata": cfg.rgtdata,
        "fimo_root": resolve_fimo_root(cfg, genome_build),
        "assemseqdir": cfg.assemseqdir,
        "mapdir": cfg.mapdir,
        "blacklist": resolve_blacklist(cfg, genome_build),
        "scprinter_data": cfg.scprinter_data,
        "summit_flank": cfg.summit_flank,
        "ldsc_ref_root": cfg.ldsc_ref_root,
        "ld_reference_template": cfg.ld_reference_template,
        "drivers": cfg.execution.drivers_mount,
        "bam": bam or "",
        "peaks": peaks or "",
        "fragments": fragments or "",
        "fastq_r1": fastq_r1 or "",
        "chip_bed": chip_bed or "",
        "tf": tf or "",
    }
    if extra:
        params.update({k: v for k, v in extra.items() if v is not None})
    return params


_UNSPECIFIED_OUTPUTS = {"", "/placeholder"}


def _is_container_destination(cfg: Config, path: str) -> bool:
    """True for in-container mount points. They are not host directories."""
    from .pipeline_paths import PIPELINE_CONTAINER_ROOT

    mounts = [
        str(cfg.execution.drivers_mount or "").rstrip("/"),
        str(PIPELINE_CONTAINER_ROOT or "").rstrip("/"),
    ]
    candidate = str(path or "").rstrip("/")
    if any(mount and (candidate == mount or candidate.startswith(mount + "/")) for mount in mounts):
        return True
    # In-image installs (e.g. /opt/BinDNase in bindnase.sif) are not host paths.
    # Drivers mount is already covered above; bare /opt/* must not block submit_job.
    return candidate == "/opt" or candidate.startswith("/opt/")


def _paths_to_probe(cfg: Config, params: dict[str, Any], used: set[str]) -> list[tuple[str, str]]:
    """(label, path) pairs to test on the execution host."""
    rows: list[tuple[str, str]] = []
    for key in sorted(used):
        val = params.get(key)
        if key == "outdir" and str(val or "") in _UNSPECIFIED_OUTPUTS:
            continue
        if isinstance(val, str) and val.startswith("/") and not _is_container_destination(cfg, val):
            rows.append((key, val))
    for label, path in (
        ("user.bam", params.get("bam") or ""),
        ("user.peaks", params.get("peaks") or ""),
        ("user.chip_bed", params.get("chip_bed") or ""),
        ("user.tf_list", params.get("tf_list") or ""),
    ):
        if isinstance(path, str) and path.startswith("/"):
            rows.append((label, path))
    build = str(params.get("genome") or "").strip()
    if "rgtdata" in used and build:
        for label, path in _hint_rgtdata_probe_rows(cfg, build, str(params.get("rgtdata") or "")):
            rows.append((label, path))
    if "scprinter_data" in used:
        for label, path in _scprinter_cache_probe_rows(
            cfg, str(params.get("scprinter_data") or ""),
        ):
            rows.append((label, path))
    if cfg.drivers_dir:
        rows.append(("env.drivers_dir", cfg.drivers_dir.rstrip("/")))
        rows.append(
            ("env.reference_cache_script",
             f"{cfg.drivers_dir.rstrip('/')}/_lib/reference_cache.py"))
    # de-dupe
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for label, path in rows:
        if path and path not in seen:
            seen.add(path)
            out.append((label, path))
    return out


def hint_rgtdata_paths(cfg: Config, genome_build: str | None = None) -> dict[str, str]:
    """Resolved paths HINT expects under ``references.rgtdata``."""
    org = (genome_build or "").strip()
    root = str(cfg.rgtdata or "").strip().rstrip("/")
    return {
        "organism": org,
        "root": root,
        "data_config": f"{root}/data.config" if root else "",
        "genome_fa": f"{root}/{org}/genome_{org}.fa" if root else "",
    }


def _hint_rgtdata_probe_rows(
    cfg: Config, genome_build: str, rgtdata_override: str = "",
) -> list[tuple[str, str]]:
    root = str(rgtdata_override or cfg.rgtdata or "").strip().rstrip("/")
    paths = hint_rgtdata_paths(cfg, genome_build)
    if not root:
        return [("rgtdata.root", "")]
    org = paths["organism"]
    return [
        ("rgtdata.root", root),
        ("rgtdata.data_config", f"{root}/data.config"),
        (f"hint.genome_{org}", f"{root}/{org}/genome_{org}.fa"),
    ]


def _probed_present(
    path: str,
    present: dict[str, bool],
    states: dict[str, str] | None,
) -> bool | None:
    """True, False, or None when this path was not accepted as present or missing."""
    if states and path in states:
        state = states[path]
        if state == "present":
            return True
        if state == "missing":
            return False
        return None
    if path in present:
        return bool(present[path])
    if present and not states:
        return False
    return None


def assess_hint_rgtdata(
    cfg: Config,
    genome_build: str | None = None,
    *,
    present: dict[str, bool] | None = None,
    states: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Whether HINT's RGT reference tree is configured and present on the exec host."""
    paths = hint_rgtdata_paths(cfg, genome_build)
    present = present or {}
    checks: list[dict[str, Any]] = []
    missing: list[str] = []

    if not paths["root"]:
        missing.append("references.rgtdata path is empty (default: {runs_root}/_references/rgtdata)")
        checks.append({"label": "rgtdata.root", "path": "", "present": False})
    else:
        for label, key in (
            ("rgtdata.root", "root"),
            ("rgtdata.data_config", "data_config"),
            ("hint.genome_fa", "genome_fa"),
        ):
            p = paths[key]
            ok = _probed_present(p, present, states) if p else None
            checks.append({"label": label, "path": p, "present": ok})
            if ok is False:
                missing.append(f"{label} not found at {p}")

    next_steps: list[dict[str, str]] = []
    if missing:
        next_steps.append({
            "tool": "ensure_hint_rgtdata",
            "reason": (
                "; ".join(missing)
                + " — run on a networked login/build node with fetch_genome=True, "
                "then confirm references.rgtdata in config"
            ),
        })

    default_target = f"{cfg.reference_cache_dir.rstrip('/')}/rgtdata"
    return {
        "ok": not missing,
        "paths": paths,
        "checks": checks,
        "missing": missing,
        "next_steps": next_steps,
        "default_target": default_target,
    }


def scprinter_cache_paths(cfg: Config, cache_override: str = "") -> dict[str, Any]:
    """Resolved scPrinter offline cache directory and required artifact paths."""
    root = str(cache_override or cfg.scprinter_data or "").strip().rstrip("/")
    names = SCPRINTER_CACHE_FILES + SCPRINTER_OFFLINE_INDEX_FILES
    files = {name: f"{root}/{name}" if root else "" for name in names}
    return {"root": root, "files": files}


def _scprinter_cache_probe_rows(
    cfg: Config, cache_override: str = "",
) -> list[tuple[str, str]]:
    paths = scprinter_cache_paths(cfg, cache_override)
    if not paths["root"]:
        return [("scprinter_data.root", "")]
    rows: list[tuple[str, str]] = [("scprinter_data.root", paths["root"])]
    for name in SCPRINTER_CACHE_FILES:
        rows.append((f"scprinter.{name}", paths["files"][name]))
    return rows


def assess_scprinter_cache(
    cfg: Config,
    *,
    cache_override: str = "",
    present: dict[str, bool] | None = None,
    states: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Whether scPrinter's offline cache is configured and complete on the exec host."""
    paths = scprinter_cache_paths(cfg, cache_override)
    present = present or {}
    checks: list[dict[str, Any]] = []
    missing: list[str] = []

    if not paths["root"]:
        missing.append(
            "references.scprinter_data path is empty "
            "(default: {runs_root}/_references/scprinter_cache)"
        )
        checks.append({"label": "scprinter_data.root", "path": "", "present": False})
    else:
        checks.append({
            "label": "scprinter_data.root",
            "path": paths["root"],
            "present": _probed_present(paths["root"], present, states) if present or states else None,
        })
        for name in SCPRINTER_CACHE_FILES + SCPRINTER_OFFLINE_INDEX_FILES:
            p = paths["files"][name]
            ok = _probed_present(p, present, states) if p else None
            checks.append({"label": f"scprinter.{name}", "path": p, "present": ok})
            if ok is False:
                missing.append(f"scprinter.{name} not found at {p}")

    next_steps: list[dict[str, str]] = []
    if missing:
        index_missing = [m for m in missing if "decomp" in m]
        tool = (
            "bootstrap_scprinter_offline_cache"
            if index_missing or not paths["root"] or len(missing) > 3
            else "ensure_scprinter_cache"
        )
        reason_suffix = (
            " — cold-start on a networked build node (download + indexes). "
            "Apptainer scprinter.sif must exist under containers_dir."
            if tool == "bootstrap_scprinter_offline_cache"
            else " — minimal six-file top-up on a networked login/build node with fetch=True "
            "(needs references.genome_fasta for gzipped FASTA)."
        )
        next_steps.append({
            "tool": tool,
            "reason": "; ".join(missing) + reason_suffix,
        })

    default_target = f"{cfg.reference_cache_dir.rstrip('/')}/scprinter_cache"
    return {
        "ok": not missing,
        "paths": paths,
        "checks": checks,
        "missing": missing,
        "next_steps": next_steps,
        "default_target": default_target,
    }


def _asset_key(param_key: str, build: str) -> str:
    per_build = {
        "hg19": {
            "genome_fasta": "genome_fasta_hg19",
            "chrom_sizes": "chrom_sizes_hg19",
            "blacklist": "blacklist_hg19",
        },
        "mm39": {
            "genome_fasta": "genome_fasta_mm39",
            "chrom_sizes": "chrom_sizes_mm39",
            "blacklist": "blacklist_mm39",
        },
        "mm10": {
            "genome_fasta": "genome_fasta_mm10",
            "chrom_sizes": "chrom_sizes_mm10",
            "blacklist": "blacklist_mm10",
        },
    }
    return per_build.get(build, {}).get(param_key, param_key)


def _downloadable_gap(
    path: str,
    present: dict[str, bool],
    states: dict[str, str],
) -> bool:
    """True only when this path was checked and is absent.

    An empty probe, a transport failure, or an install still running is not a
    missing file and does not become a download.
    """
    if states:
        return states.get(path) == "missing"
    if present:
        return not present.get(path, False)
    return False


def _ensure_hints(cfg: Config, used: set[str], params: dict[str, Any],
                  present: dict[str, bool], *, build: str,
                  states: dict[str, str] | None = None) -> list[dict[str, str]]:
    hints: list[dict[str, str]] = []
    states = dict(states or {})
    if "rgtdata" in used:
        hint = assess_hint_rgtdata(cfg, build, present=present, states=states)
        hints.extend(hint.get("next_steps") or [])
    if "scprinter_data" in used:
        sc_status = assess_scprinter_cache(
            cfg, cache_override=str(params.get("scprinter_data") or ""),
            present=present, states=states,
        )
        hints.extend(sc_status.get("next_steps") or [])
    if "assemseqdir" in used or "mapdir" in used:
        for key in ("assemseqdir", "mapdir"):
            p = str(params.get(key) or "")
            if p and _downloadable_gap(p, present, states):
                hints.append({
                    "tool": "build_reference_spec / peakseq_mapdir on cluster",
                    "reason": f"DNase2TF reference {key} not staged at {p}",
                })
    if "chip_bed" in used:
        for cell, path in (cfg.chip_bed_map or {}).items():
            if not path:
                continue
            asset = cfg.reference_assets.get(f"chip_bed.{cell}") or {}
            if states:
                if not _downloadable_gap(path, present, states):
                    continue
            elif present and present.get(path, False):
                continue
            if asset.get("url"):
                hints.append({
                    "tool": "ensure_references",
                    "reason": (
                        f"missing ChIP BED for {cell} at {path} "
                        f"(download via references.chip_bed.{cell} Zenodo url)"
                    ),
                })
            elif present:
                hints.append({
                    "tool": "ensure_references / site overlay",
                    "reason": (
                        f"missing ChIP BED for {cell} at {path} — publish on Zenodo and set "
                        f"references.chip_bed.{cell}.url + sha256, or path: on cluster"
                    ),
                })

    managed: list[str] = []
    for key in sorted(used):
        name = _asset_key(key, build)
        asset = cfg.reference_assets.get(name) or {}
        path = str(asset.get("path") or params.get(key) or "")
        if path and _downloadable_gap(path, present, states) and asset.get("url"):
            managed.append(name)
    if managed:
        hints.append({
            "tool": "ensure_references",
            "reason": f"missing managed assets: {', '.join(managed)}",
            "names": managed,
        })
    motif_path = str(params.get("motif_db") or "")
    if "motif_db" in used and (not motif_path or _downloadable_gap(motif_path, present, states)):
        hints.append({
            "tool": "ensure_references",
            "reason": (
                "motif_db is missing. Ask whether to download it with ensure_references, "
                "or ask the user to provide a motif database path."
            ),
        })
    fimo_path = str(params.get("fimo_root") or "")
    if "fimo_root" in used and (not fimo_path or _downloadable_gap(fimo_path, present, states)):
        hints.append({
            "tool": "ensure_fimo / plan_fimo_cache_staging",
            "reason": (
                "fimo_root is missing. Ask whether to stage the FIMO cache or run ensure_fimo, "
                "or ask the user to provide a FIMO root path."
            ),
        })
    if not present.get(cfg.drivers_dir, True) and cfg.drivers_dir:
        hints.append({"tool": "sync_drivers", "reason": "drivers_dir absent on execution host"})
    return hints


def _bind_tokens(rendered: str) -> list[str]:
    try:
        parts = shlex.split(rendered)
    except ValueError:
        return []
    tokens: list[str] = []
    index = 0
    while index < len(parts):
        if parts[index] in {"--bind", "-v", "-B"} and index + 1 < len(parts):
            tokens.append(parts[index + 1])
            index += 2
            continue
        index += 1
    return tokens


def _driver_bind_status(cfg: Config, source_state: str) -> dict[str, Any]:
    """Describe the driver bind without requiring the container destination on the host."""
    mount = str(cfg.execution.drivers_mount or "").rstrip("/") or "/opt/mcp_drivers"
    source = str(cfg.drivers_dir or "").rstrip("/")
    spec = f"{source}:{mount}:ro" if source else ""
    rendered = ""
    if spec and cfg.execution.container_runtime in {"apptainer", "docker"}:
        from .runs import container_exec

        try:
            rendered = container_exec(cfg, "/images/readiness-unused.sif", "true", gpu=False)
        except ValueError:
            rendered = ""
    tokens = _bind_tokens(rendered)
    occurrences = sum(1 for token in tokens if token == spec)
    bare = any(token == mount or token == f"{mount}:{mount}" for token in tokens)
    return {
        "source": source,
        "destination": mount,
        "spec": spec,
        "read_only": True,
        "source_state": source_state,
        "host_destination_required": False,
        "occurrences_per_container": occurrences,
        "bare_destination_bind": bare,
        "container_destination_checked": False,
    }


def _keeps_deferred_step(step: dict[str, Any], deferred: set[str]) -> bool:
    reason = str(step.get("reason") or "")
    if reason.startswith("missing required "):
        return reason.removeprefix("missing required ") not in deferred
    if "peaks" in deferred and reason.startswith("peaks required"):
        return False
    return True


# Callers that run on a file other than a BAM. TraceBIND copies a precomputed
# fragments.tsv.gz and skips the BAM conversion (TRACEBIND_FRAGMENTS_INPUT;
# pass "-" as the BAM). A BAM is still accepted. scPrinter writes fragments
# inside its own job; that fragments-in workflow is not a separate route.
_FRAGMENTS_FINAL = frozenset({"TraceBIND"})

# CRAM and SAM become a sorted BAM inside prepare_run (normalize_inputs),
# not in a separate prep job. The caller-phase check still sees this path.
_IN_JOB_BAM = {"cram": "CRAM", "sam": "SAM"}


def _method_id(caller: str | None) -> str:
    return canonical_method_id(caller) or str(caller or "")


def _fragments_path(bam: str, fragments: str, bam_kind: str) -> str:
    if fragments:
        return fragments
    if bam and bam_kind == "fragments":
        return bam
    return ""


def _accepts_fragments(caller: str | None, bam: str, fragments: str, bam_kind: str) -> str:
    """Path already in a non-BAM format this caller runs on, or empty."""
    if _method_id(caller) not in _FRAGMENTS_FINAL or bam_kind == "aligned_bam":
        return ""
    return _fragments_path(bam, fragments, bam_kind)


def _is_pseudobulk_bam(path: str) -> bool:
    """True for the BAM written by pseudo-bulk aggregation, not a single-cell BAM."""
    name = path.rstrip("/").rsplit("/", 1)[-1].lower()
    return name in {"pseudo_bulk.bam", "pseudo_bulk.paired.bam"}


def _deaminase_assay(assay: str | None) -> bool:
    canon = normalize_assay(assay) if assay else ""
    return assay_family(assay or "") == "deaminase" or canon == "pseudo-cutsite"


def _final_formats(caller: str | None, assay: str | None) -> frozenset[str]:
    """Formats this method can run on. A file in one of these skips conversion."""
    method = _method_id(caller)
    if method == "TraceBIND":
        return frozenset({"fragments", "bam"})
    if method == "ACCESS-ATAC":
        return frozenset({"bam"})
    if assay_is_scatac(assay):
        return frozenset({"pseudobulk_bam"})
    if _deaminase_assay(assay):
        return frozenset({"pseudocutsite_bam"})
    return frozenset({"bam"})


def _candidate_formats(
    assay: str | None,
    bam: str,
    fragments: str,
    fastq_r1: str,
    bam_kind: str,
) -> list[str]:
    """Files in hand, precursors first. A later final-format match still wins."""
    found: list[str] = []
    if fragments or bam_kind == "fragments":
        found.append("fragments")
    if bam_kind == "bedpe":
        found.append("bedpe")
    if fastq_r1 or bam_kind == "fastq_pair":
        found.append("fastq")
    if bam_kind in _IN_JOB_BAM:
        found.append(bam_kind)
    if bam and bam_kind == "aligned_bam":
        if assay_is_scatac(assay) and _is_pseudobulk_bam(bam):
            found.append("pseudobulk_bam")
        elif assay and normalize_assay(assay) == "pseudo-cutsite":
            found.append("pseudocutsite_bam")
        else:
            found.append("bam")
    return found


def _format_matches(observed: str, finals: frozenset[str]) -> bool:
    if not observed or observed not in {"fragments", "bam", "pseudobulk_bam", "pseudocutsite_bam"}:
        return False
    if observed in finals:
        return True
    if observed == "pseudobulk_bam" and "bam" in finals:
        return True
    return observed == "pseudocutsite_bam" and "bam" in finals


def _precursor_path(observed: str, bam: str, fragments: str, fastq_r1: str, bam_kind: str) -> str:
    if observed == "fragments":
        return _fragments_path(bam, fragments, bam_kind)
    if observed == "fastq":
        return fastq_r1 or (bam if bam_kind == "fastq_pair" else "")
    return bam


def _generic_converter(
    observed: str,
    finals: frozenset[str],
    assay: str | None,
) -> tuple[str, str, str] | None:
    """Pick a conversion tool from the file in hand to this method's format.

    The tools are not owned by a caller. ``produced`` is the format the tool
    writes; a later check accepts it only when that format is final.
    """
    wants_bam = bool(finals & {"bam", "pseudobulk_bam", "pseudocutsite_bam"})
    if observed in _IN_JOB_BAM and wants_bam:
        label = _IN_JOB_BAM[observed]
        return ("run_prepare_inputs", "bam", f"{label} is normalized to a sorted BAM in prepare_run")
    if assay_is_scatac(assay) and wants_bam:
        if observed == "fragments":
            return (
                "run_scatac_pseudobulk",
                "pseudobulk_bam",
                "fragments are not the BAM this method needs; convert them with the shared pseudo-bulk step.",
            )
        if observed == "bedpe":
            return (
                "run_bedpe_pseudobulk",
                "pseudobulk_bam",
                "BEDPE is not the BAM this method needs; convert it with the shared pseudo-bulk step.",
            )
        if observed == "bam" and "pseudobulk_bam" in finals:
            return (
                "run_scatac_pseudobulk",
                "pseudobulk_bam",
                "this BAM is not the pseudo-bulk this method needs; aggregate fragments with the shared converter.",
            )
    if _deaminase_assay(assay) and wants_bam:
        if observed == "fastq":
            return (
                "run_deaminase_prep",
                "bam",
                "FASTQ is not the BAM this method needs; align it with the shared deaminase prep.",
            )
        if observed == "bam" and "pseudocutsite_bam" in finals:
            return (
                "run_pseudocutsite",
                "pseudocutsite_bam",
                "this BAM is not the pseudo-cutsite this method needs; convert it with the shared pseudo-cutsite step.",
            )
    return None


def prep_input_plan(
    assay: str | None,
    caller: str | None,
    bam: str | None,
    fragments: str | None,
    fastq_r1: str | None = None,
    *,
    phase: str = "preliminary",
) -> dict[str, Any]:
    """Route on whether the file is already this method's final format.

    A final file goes on. A precursor names a generic converter
    (pseudo-bulk, BEDPE aggregation, deaminase alignment, or pseudo-cutsite).
    The same tool is used for every method that still needs its output.
    ``phase='caller'`` checks the file again against that format: a product
    that is final continues, and a product that is still a precursor names
    the next converter.
    """
    empty = {
        "route": None,
        "deferred": [],
        "source_path": "",
        "prep_tool": "",
        "prep_reason": "",
        "missing_reason": "",
        "accepted_format": "",
        "recheck": False,
    }
    bam_text = str(bam or "").strip()
    fragment_text = str(fragments or "").strip()
    fastq_text = str(fastq_r1 or "").strip()
    bam_kind = infer_input_kind(bam=bam_text) if bam_text else ""
    finals = _final_formats(caller, assay)
    ranked = _candidate_formats(assay, bam_text, fragment_text, fastq_text, bam_kind)
    observed = next((item for item in ranked if _format_matches(item, finals)), ranked[0] if ranked else "")
    ready_route = "caller" if phase == "caller" else "direct"
    if _format_matches(observed, finals):
        source = _precursor_path(observed, bam_text, fragment_text, fastq_text, bam_kind)
        accepted = "fragments" if observed == "fragments" else "bam"
        deferred = ["bam"] if accepted == "fragments" else []
        return {
            **empty,
            "route": ready_route,
            "deferred": deferred,
            "source_path": source,
            "accepted_format": accepted,
        }
    converter = _generic_converter(observed, finals, assay)
    if converter is None:
        if assay_is_scatac(assay) and not observed:
            return {
                **empty,
                "route": "missing",
                "missing_reason": "need this method's final format, or a precursor that can be converted to it",
            }
        return empty
    tool, produced, reason = converter
    source = _precursor_path(observed, bam_text, fragment_text, fastq_text, bam_kind)
    if not source:
        return {
            **empty,
            "route": "missing",
            "prep_tool": tool,
            "missing_reason": f"{tool} needs its precursor before calling",
        }
    separate = tool != "run_prepare_inputs"
    return {
        "route": "preprocess",
        "deferred": ["bam", "peaks"] if separate else [],
        "source_path": source,
        "prep_tool": tool,
        "prep_reason": reason,
        "missing_reason": "",
        "accepted_format": "fragments" if produced == "fragments" else "bam",
        "recheck": separate,
    }


def check_run_readiness(
    cfg: Config,
    registry: dict[str, dict[str, Any]],
    caller: str,
    *,
    bam: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    fastq_r1: str | None = None,
    assay: str | None = None,
    genome: str | None = None,
    motif_db: str | None = None,
    chip_bed: str | None = None,
    tf: str | None = None,
    extra: dict[str, str] | None = None,
    exists: dict[str, bool] | None = None,
    path_states: dict[str, str] | None = None,
    probe_images: bool = True,
    phase: str = "preliminary",
    downstream: list[str] | None = None,
) -> dict[str, Any]:
    """Assess whether a caller run can proceed (inputs, refs, env)."""
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    info = get_caller(registry, caller)
    stated = explicit_genome_build(genome)
    if not stated:
        return genome_clarification_needed()
    build, fasta, sizes = resolve_genome_build(cfg, stated)
    params = _caller_params(
        cfg, genome_build=build, genome_fasta=fasta, chrom_sizes=sizes,
        bam=bam, peaks=peaks, fragments=fragments, fastq_r1=fastq_r1,
        motif_db=motif_db, chip_bed=chip_bed, tf=tf, extra=extra,
    )
    used = placeholders_in(info)
    req = list((info.get("inputs") or {}).get("required") or [])
    missing_req = [k for k in req if not str(params.get(k) or "").strip()]

    warnings: list[str] = []
    if build in {"mm39", "mm10"} and "blacklist" in used:
        bl = str(params.get("blacklist") or "")
        if "hg38" in bl.lower() or bl.endswith("hg38-blacklist.v2.bed"):
            key = "blacklist_mm39" if build == "mm39" else "blacklist_mm10"
            warnings.append(
                f"blacklist path is hg38 ENCODE v2 — not valid for {build}; set "
                f"references.{key}.")
        elif not bl:
            warnings.append(f"references.blacklist_{build} is empty for {build} run.")
    if build == "hg19" and "blacklist" in used:
        bl = str(params.get("blacklist") or "")
        if "hg38" in bl.lower() and "hg19" not in bl.lower():
            warnings.append(
                "blacklist path looks hg38-specific — set references.blacklist_hg19 "
                "(hg19-blacklist.v2.bed) for hg19 runs.")
        elif not bl:
            warnings.append("references.blacklist_hg19 is empty for hg19 run.")
    if assay:
        canon = assay_family(assay)
        assays = {assay_family(a) for a in info.get("assays", [])}
        if assays and canon not in assays:
            warnings.append(
                f"assay {canon!r} is not listed for this caller "
                f"(listed: {sorted(assays)!r}). Ask the user to choose another caller or assay."
            )

    input_plan = prep_input_plan(
        assay, caller, bam, fragments, fastq_r1, phase=phase,
    )
    if not caller_requires_peaks(info):
        input_plan = {
            **input_plan,
            "deferred": [key for key in (input_plan.get("deferred") or []) if key != "peaks"],
        }
    bam_text = str(bam or "").strip()
    bam_kind = infer_input_kind(bam=bam_text) if bam_text else ""
    accepted_non_bam = _accepts_fragments(
        caller, bam_text, str(fragments or "").strip(), bam_kind,
    )
    if phase == "caller" and accepted_non_bam:
        input_plan = {
            **input_plan,
            "accepted_format": "fragments",
            "source_path": accepted_non_bam,
            "deferred": list(dict.fromkeys([*(input_plan.get("deferred") or []), "bam"])),
        }
    elif phase == "caller" and bam_text:
        input_plan = {**input_plan, "accepted_format": "bam", "source_path": bam_text}
    probe_rows = _paths_to_probe(cfg, params, used)
    source_path = str(input_plan.get("source_path") or "")
    if source_path.startswith("/") and not any(path == source_path for _label, path in probe_rows):
        probe_rows.append(("user.fragments", source_path))
    present = dict(exists or {})
    states = dict(path_states or {})
    path_checks: list[dict[str, Any]] = []
    for label, path in probe_rows:
        state = states.get(path)
        if state is None and present:
            state = "present" if present.get(path, False) else "missing"
        elif state is None:
            state = "unprobed"
        path_checks.append({
            "label": label,
            "path": path,
            "present": True if state == "present" else (False if state in {"missing", "inaccessible", "transport_error"} else None),
            "state": state,
        })

    images: list[dict[str, Any]] = []
    stage_reports: list[dict[str, Any]] = []
    missing_images = 0
    caller_images_missing: list[str] = []
    container_plan = plan_container_requirements(
        cfg, caller=caller, downstream=downstream,
    )
    for block in container_plan.get("stages") or []:
        stage = str(block.get("stage") or caller)
        if stage.startswith("caller:"):
            role = "caller"
        elif stage.startswith("downstream:"):
            role = "downstream"
        else:
            role = "other"
        missing_here: list[str] = []
        for row in block.get("unique_images") or []:
            img = str(row.get("image") or "")
            name = f"{stage}:{row.get('image_key')}"
            out_row: dict[str, Any] = {
                "name": name,
                "stage": stage,
                "role": role,
                "image_key": row.get("image_key"),
                "image": img,
                "pull": row.get("pull"),
                "gpu": row.get("gpu"),
            }
            state = states.get(img) if img else None
            if state is None and img and img in present:
                state = "present" if present.get(img) else "missing"
            elif state is None and present and img and probe_images:
                state = "unprobed"
            elif state is None:
                state = "unprobed" if img else "unconfigured"
            out_row["state"] = state
            if state == "present":
                out_row["present"] = True
                out_row["status"] = "ok"
            elif state == "missing":
                out_row["present"] = False
                out_row["status"] = "MISSING"
                missing_images += 1
                missing_here.append(img)
                if role == "caller":
                    caller_images_missing.append(img)
            elif state == "installing":
                out_row["present"] = False
                out_row["status"] = "installing"
            elif state == "failed":
                out_row["present"] = False
                out_row["status"] = "failed"
                missing_here.append(img)
                if role == "caller":
                    caller_images_missing.append(img)
            elif state == "transport_error":
                out_row["present"] = False
                out_row["status"] = "transport_error"
                missing_here.append(img)
                if role == "caller":
                    caller_images_missing.append(img)
            elif state == "unconfigured":
                out_row["present"] = False
                out_row["status"] = "unconfigured"
                missing_images += 1
                missing_here.append(img or name)
                if role == "caller":
                    caller_images_missing.append(img or name)
            else:
                out_row["status"] = "unprobed"
            images.append(out_row)
        stage_reports.append({
            "stage": stage,
            "role": role,
            "ready": not missing_here,
            "missing_resources": missing_here,
            "blocks_caller": role == "caller" and bool(missing_here),
        })

    next_steps = _ensure_hints(cfg, used, params, present, build=build, states=states)
    hint_rgtdata_status: dict[str, Any] | None = None
    scprinter_cache_status: dict[str, Any] | None = None
    if "rgtdata" in used:
        hint_rgtdata_status = assess_hint_rgtdata(cfg, build, present=present if present else {})
    if "scprinter_data" in used:
        scprinter_cache_status = assess_scprinter_cache(
            cfg,
            cache_override=str(params.get("scprinter_data") or ""),
            present=present if present else {},
        )
    if missing_req:
        if caller_requires_peaks(info) and not peaks:
            next_steps.insert(0, {
                "tool": "plan_peaks_source / run_peak_calling",
                "reason": "peaks required — supply path or MACS2 prep",
            })
        for key in missing_req:
            if key not in ("peaks",):
                next_steps.append({"tool": "prepare_run extra=", "reason": f"missing required {key}"})

    blockers = [k for k in missing_req if k not in ("peaks",)]
    paths_missing = [r for r in path_checks if r.get("state") == "missing"]
    inaccessible = [r for r in path_checks if r.get("state") == "inaccessible"]
    transport_errors = [r for r in path_checks if r.get("state") == "transport_error"]
    for row in inaccessible:
        blockers.append(f"{row['label']} is not readable on the execution host: {row['path']}")
    for row in transport_errors:
        blockers.append(
            f"Could not check {row['label']} on the execution host: {row['path']}"
        )
    if bam and any(r["path"] == bam and r.get("state") == "missing" for r in path_checks):
        blockers.append("bam path not found on execution host")
    if peaks and any(r["path"] == peaks and r.get("state") == "missing" for r in path_checks):
        blockers.append("peaks path not found on execution host")
    if hint_rgtdata_status and not hint_rgtdata_status.get("ok"):
        for msg in hint_rgtdata_status.get("missing") or []:
            blockers.append(f"RGT-HINT rgtdata: {msg}")
    if scprinter_cache_status and not scprinter_cache_status.get("ok"):
        for msg in scprinter_cache_status.get("missing") or []:
            blockers.append(f"scPrinter cache: {msg}")
    deferred = set(input_plan.get("deferred") or [])
    if deferred:
        blockers = [item for item in blockers if item not in deferred]
        next_steps = [step for step in next_steps if _keeps_deferred_step(step, deferred)]
        source_missing = any(
            row.get("path") == source_path and row.get("state") == "missing"
            for row in path_checks
        )
        if input_plan.get("route") == "preprocess" and input_plan.get("recheck") and source_path and not source_missing:
            product = ", ".join(input_plan.get("deferred") or []) or "inputs"
            next_steps.insert(0, {
                "tool": "check_run_readiness",
                "reason": f"after preprocess, check again against this method's final format (phase=caller); product is {product}",
            })
            next_steps.insert(0, {
                "tool": str(input_plan.get("prep_tool") or "run_prep"),
                "reason": str(input_plan.get("prep_reason") or "finish preprocess for this assay first"),
            })
    elif input_plan.get("route") == "preprocess" and source_path:
        source_missing = any(
            row.get("path") == source_path and row.get("state") == "missing"
            for row in path_checks
        )
        if not source_missing:
            next_steps.insert(0, {
                "tool": str(input_plan.get("prep_tool") or "run_prepare_inputs"),
                "reason": str(input_plan.get("prep_reason") or "normalize to the calling input in prepare_run"),
            })
    elif input_plan.get("route") == "missing":
        blockers.append(str(input_plan.get("missing_reason") or "preprocessing input is missing"))
        next_steps.insert(0, {
            "tool": str(input_plan.get("prep_tool") or "plan_prep_chain"),
            "reason": str(input_plan.get("missing_reason") or "preprocessing input is missing"),
        })
    if input_plan.get("route") == "caller" and "peaks" in missing_req:
        blockers.append("peaks")
    chromosome_report = None
    try:
        from .chromosome_gate import check_local_inputs

        chromosome_report = check_local_inputs(
            genome=build,
            genome_confirmation="confirmed",
            bam=bam,
            peaks=peaks,
            fasta=fasta,
            chrom_sizes=sizes,
            caller=caller,
            caller_profile=info.get("chromosome_profile") if isinstance(info, dict) else None,
            require_reference=True,
        )
    except (OSError, ValueError):
        chromosome_report = None
    chromosome_ask = None
    if chromosome_report and chromosome_report.get("status") == "BLOCKED":
        from .chromosome_gate import execution_block

        chromosome_ask = execution_block(chromosome_report)
        reason = (chromosome_report.get("block_reasons") or ["chromosome compatibility failed"])[0]
        blockers.append(f"chromosome compatibility: {reason}")
    assay_ask = None
    if assay:
        canon = assay_family(assay)
        assays = {assay_family(a) for a in info.get("assays", [])}
        if assays and canon not in assays:
            assay_ask = {
                "needs_confirmation": True,
                "needs_input": ["caller", "assay"],
                "ask": (
                    f"Caller {caller} does not support assay {canon}. "
                    f"Listed assays: {sorted(assays)}. "
                    "Ask the user to choose another caller or another assay."
                ),
            }
            blockers.append(assay_ask["ask"])
    motif_ask = None
    motif_gaps = []
    if "motif_db" in used:
        motif_path = str(params.get("motif_db") or "")
        if not motif_path or any(
            row.get("path") == motif_path and row.get("state") == "missing" for row in path_checks
        ):
            motif_gaps.append("motif_db")
    if "fimo_root" in used:
        fimo_path = str(params.get("fimo_root") or "")
        if not fimo_path or any(
            row.get("path") == fimo_path and row.get("state") == "missing" for row in path_checks
        ):
            motif_gaps.append("fimo_root")
    if motif_gaps:
        motif_ask = {
            "needs_confirmation": True,
            "needs_input": motif_gaps,
            "ask": (
                "Missing " + ", ".join(motif_gaps) + ". "
                "Ask whether to run ensure_references, ensure_fimo, or FIMO cache staging, "
                "or ask the user to provide the path."
            ),
        }
    path_ask = None
    missing_user = [
        row for row in path_checks
        if row.get("state") == "missing" and str(row.get("label") or "").startswith("user.")
    ]
    if missing_user or (bam and any(r["path"] == bam and r.get("state") == "missing" for r in path_checks)):
        path_ask = {
            "needs_input": ["bam", "peaks"],
            "ask": "An input path is missing. Ask the user to provide the file.",
        }
    caller_blocked = bool(blockers or paths_missing or caller_images_missing)
    caller_ready = not caller_blocked
    downstream = [row for row in stage_reports if row["role"] == "downstream"]
    pipeline_ready = caller_ready and all(row["ready"] for row in downstream)
    outdir = str(params.get("outdir") or "")
    if outdir in _UNSPECIFIED_OUTPUTS:
        output_directory = {"status": "unspecified", "path": None, "present": None, "created": False}
    else:
        out_state = states.get(outdir) or ("present" if present.get(outdir) else "missing" if present else "unprobed")
        output_directory = {
            "status": out_state,
            "path": outdir,
            "present": out_state == "present",
            "created": False,
        }
    source_state = states.get(cfg.drivers_dir) or (
        "present" if present.get(cfg.drivers_dir) else "missing" if cfg.drivers_dir and present else "unprobed"
    )
    driver_bind = _driver_bind_status(cfg, source_state)
    unreachable = [
        row for row in [*path_checks, *images]
        if isinstance(row, dict) and row.get("state") == "transport_error"
    ]
    installing = [row for row in images if row.get("state") == "installing"]
    failed_pulls = [row for row in images if row.get("state") == "failed"]
    missing_pulls = [
        row for row in images
        if row.get("state") == "missing" and row.get("image_key")
    ]
    if unreachable:
        next_steps = [{
            "tool": "use_execution_host",
            "reason": (
                "The execution host is not connected, so these paths were not checked. "
                "The workflow cursor does not advance from an unchecked host."
            ),
        }]
    elif installing:
        names = ", ".join(
            str(row.get("image_key") or row.get("image") or "") for row in installing
        )
        next_steps = [
            step for step in next_steps if step.get("tool") != "pull_container_images"
        ]
        next_steps.insert(0, {
            "tool": "setup_health",
            "reason": f"{names} is installing on the execution host. The install continues if the connection drops; do not pull it again.",
        })
    elif failed_pulls:
        names = ", ".join(
            str(row.get("image_key") or row.get("image") or "") for row in failed_pulls
        )
        next_steps.insert(0, {
            "tool": "pull_container_images",
            "reason": f"{names} failed to install on the execution host. Read the .pull.log beside it, then retry that image.",
        })
    elif missing_pulls:
        keys = [str(row.get("image_key")) for row in missing_pulls if row.get("image_key")]
        next_steps.append({
            "tool": "pull_container_images",
            "reason": "these images are not on the execution host yet: " + ", ".join(keys),
            "image_keys": keys,
        })

    out: dict[str, Any] = {
        "ok": pipeline_ready,
        "caller": caller,
        "genome_build": build,
        "genome_fasta": fasta,
        "chrom_sizes": sizes,
        "assay": normalize_assay(assay) if assay else None,
        "input_phase": phase,
        "input_route": input_plan.get("route"),
        "caller_input_format": input_plan.get("accepted_format") or None,
        "caller_inputs_deferred": list(input_plan.get("deferred") or []),
        "required_inputs": req,
        "missing_required": missing_req,
        "placeholders_used": sorted(used),
        "warnings": warnings,
        "paths": path_checks,
        "images": images if probe_images else [],
        "container_requirements": container_plan if probe_images else None,
        "n_paths_missing": len(paths_missing),
        "n_images_missing": missing_images,
        "caller_ready": caller_ready,
        "pipeline_ready": pipeline_ready,
        "blocked_stages": [row["stage"] for row in stage_reports if not row["ready"]],
        "stage_resources": stage_reports,
        "input_availability": path_checks,
        "driver_source": {
            "path": cfg.drivers_dir,
            "state": source_state,
        },
        "container_bind": driver_bind,
        "container_destination": {
            "path": cfg.execution.drivers_mount,
            "checked": False,
            "visible": None,
        },
        "output_directory": output_directory,
        "next_steps": next_steps,
        "probed": bool(present),
        "workflow": [
            "check_run_readiness(caller, bam, peaks, assay, genome=...)",
            "plan_cut_shift / plan_tf_scope / plan_genome_scope / plan_method_config as needed",
            "ensure_* or ensure_references for any next_steps",
            "check_images() if container MISSING",
            "prepare_run → submit_job",
        ],
    }
    if chromosome_report:
        out["chromosome_compatibility"] = chromosome_report
    if chromosome_ask:
        out["needs_confirmation"] = True
        out["needs_input"] = list(dict.fromkeys([
            *(out.get("needs_input") or []),
            *(chromosome_ask.get("needs_input") or []),
        ]))
        out["ask"] = chromosome_ask.get("ask")
        out["next"] = chromosome_ask.get("next")
    if assay_ask:
        out["needs_confirmation"] = True
        out["needs_input"] = list(dict.fromkeys([
            *(out.get("needs_input") or []),
            *(assay_ask.get("needs_input") or []),
        ]))
        out["ask"] = assay_ask.get("ask")
    if motif_ask:
        out["needs_confirmation"] = True
        out["needs_input"] = list(dict.fromkeys([
            *(out.get("needs_input") or []),
            *(motif_ask.get("needs_input") or []),
        ]))
        out.setdefault("ask", motif_ask.get("ask"))
    if path_ask:
        out["needs_input"] = list(dict.fromkeys([
            *(out.get("needs_input") or []),
            *(path_ask.get("needs_input") or []),
        ]))
        out.setdefault("ask", path_ask.get("ask"))
    if hint_rgtdata_status is not None:
        out["hint_rgtdata"] = hint_rgtdata_status
    if scprinter_cache_status is not None:
        out["scprinter_cache"] = scprinter_cache_status
    return out


def downstream_stages_for_plan(plan: dict[str, Any] | None) -> list[str] | None:
    """Analysis stages this confirmed plan actually runs.

    ``None`` keeps the benchmark default, which includes evaluate and mpbs_peak.
    A plan that stopped at motif does not.
    """
    if not isinstance(plan, dict):
        return None
    stages = plan.get("stages")
    if not isinstance(stages, list):
        return None
    chosen: list[str] = []
    if "motif" in stages or "annotation" in stages:
        import sys
        from pathlib import Path

        lib = Path(__file__).resolve().parent.parent / "drivers" / "_lib"
        if str(lib) not in sys.path:
            sys.path.insert(0, str(lib))
        from motif_annotation import annotation_workflow

        for name in annotation_workflow(str(plan.get("caller") or "")):
            if name in {"annotation", "motif", "motif_import"}:
                chosen.append(name)
    for name in ("evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping"):
        if name in stages and name not in chosen:
            chosen.append(name)
    return chosen


# The shared drivers tree is published as a versioned snapshot. Its absence
# does not cancel an image download or the phases that follow that download.
# The caller is still not submitted until the directory exists.
_SETUP_DRIVER_LABELS = frozenset({
    "env.drivers_dir",
    "env.reference_cache_script",
})


def setup_gaps_follow_later_steps(report: dict[str, Any]) -> bool:
    """True when setup can continue because a later step fills each gap.

    Missing caller inputs, reference files, and container images are filled by
    pseudo-bulk, ``ensure_references``, and ``pull_container_images``. A missing
    shared drivers directory does not cancel that download. A missing precursor
    and a path the host could not read do stop setup.
    """
    if report.get("ok"):
        return True
    if report.get("input_route") == "missing":
        return False
    later_paths = {
        "bam", "peaks", "fragments", "fastq_r1", "fastq", "cram", "footprint_bed",
        "user.bam", "user.peaks", "user.fragments",
        "genome_fasta", "chrom_sizes", "motif_db", "blacklist",
    }
    for row in report.get("paths") or []:
        if not isinstance(row, dict):
            continue
        state = row.get("state")
        if state in {"inaccessible", "transport_error"}:
            return False
        label = str(row.get("label") or "")
        if state == "missing" and label not in later_paths and label not in _SETUP_DRIVER_LABELS:
            return False
    for row in report.get("images") or []:
        if isinstance(row, dict) and row.get("state") == "transport_error":
            return False
    return True
