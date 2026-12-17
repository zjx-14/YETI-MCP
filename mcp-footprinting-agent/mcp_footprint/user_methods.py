"""User-provided footprint methods (callers) and their container images.

The shipped registry (``registry/tools.yaml``) is not the only source of
callers. A user can drop a complete, runnable method — container spec plus
command template(s) — into one or more overlay YAML files, and point at their
own images through a separate image manifest. Both are merged over the shipped
registry at load time.

The contract a user method MUST satisfy is the same one every shipped caller
satisfies (see ``drivers/README.md``):

1. It declares the standard inputs (``bam``, optionally ``peaks``).
2. Its command template(s) write the primary BED to ``{outdir}/footprints.bed``
   (``outputs.footprints: footprints.bed``).
3. Every ``{placeholder}`` it uses is one the renderer can supply.
4. It names a container image for the active runtime (inline, or via the user
   image manifest).

This module only *describes* and *validates* user methods. It does not run
them; the existing executor renders the same registry entries for shipped and
user methods alike.

Files
-----
``registry/user_tools.yaml`` (override: ``FOOTPRINT_MCP_USER_REGISTRY``)
    Method overlay: one YAML mapping ``{method_name: <entry>}``. Entries use the
    exact schema of ``registry/tools.yaml``. A name that already exists in the
    shipped registry is overridden by the user entry.

``registry/user_images.yaml`` (override: ``FOOTPRINT_MCP_USER_IMAGES``)
    Image manifest: ``aliases`` (registry ref -> ref present on this host) and
    ``images`` (named containers a method can reference with
    ``container: {from_manifest: <name>}``), plus an optional ``docker_mirror``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from .config import Config
from .registry import load_registry

_ORIGIN_SHIPPED = "shipped"
_ORIGIN_USER = "user"

_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

# Registry template placeholders that select the active runtime's image spec.
_RUNTIMES = ("apptainer", "docker")


# --------------------------------------------------------------------------
# Paths and manifest
# --------------------------------------------------------------------------
def user_registry_paths(cfg: Config) -> list[Path]:
    """Overlay files/dirs, in order. Missing files are skipped by the loader."""
    return list(getattr(cfg, "user_registry_paths", []) or [])


def user_images_path(cfg: Config) -> Path | None:
    return getattr(cfg, "user_images_path", None)


def _iter_registry_files(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.iterdir()
                      if p.suffix in (".yaml", ".yml") and p.is_file())
    if path.is_file():
        return [path]
    return []


def load_user_images(cfg: Config) -> dict[str, Any]:
    """The user image manifest already parsed by :func:`config.load_config`."""
    return dict(getattr(cfg, "user_images", {}) or {})


# --------------------------------------------------------------------------
# Container spec normalisation
# --------------------------------------------------------------------------
def _sif_filename(ref: str) -> str:
    """A predictable local .sif name for a pull ref."""
    tail = ref.rstrip("/").rsplit("/", 1)[-1]
    tail = re.sub(r"[:@].*$", "", tail) or "user_method"
    return f"{tail}.sif"


def normalize_container(container: Any, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    """Expand the container shorthand a user is allowed to write.

    Accepted forms::

        container: {apptainer: {sif: tool.sif, pull: "docker://org/tool:tag"},
                    docker: {image: "org/tool:tag"}}
        container: {from_manifest: MyTool}      # look up manifest.images.MyTool
        container: "org/tool:tag"                # docker ref + a derived .sif pull
        container: "/abs/path/tool.sif"          # local Apptainer image
    """
    manifest = manifest or {}
    if isinstance(container, str):
        ref = container.strip()
        if not ref:
            return {}
        if ref.startswith("/") or ref.endswith(".sif"):
            return {"apptainer": {"sif": ref, "pull": ""}}
        pull = ref if "://" in ref else f"docker://{ref}"
        image = ref.split("://", 1)[-1]
        return {
            "apptainer": {"sif": _sif_filename(image), "pull": pull},
            "docker": {"image": image},
        }
    if not isinstance(container, dict):
        return {}
    if "from_manifest" in container:
        name = str(container.get("from_manifest") or "")
        template = (manifest.get("images") or {}).get(name)
        if not isinstance(template, dict):
            return {"_missing_manifest_image": name}
        merged = {k: v for k, v in template.items()}
        # Entry-level keys (binds/compute/…) win over the manifest template.
        for key, value in container.items():
            if key != "from_manifest":
                merged[key] = value
        return merged
    return dict(container)


# --------------------------------------------------------------------------
# Loading the effective registry
# --------------------------------------------------------------------------
def load_effective_registry(cfg: Config) -> dict[str, dict[str, Any]]:
    """Shipped registry plus every user overlay, each entry tagged ``origin``."""
    manifest = load_user_images(cfg)
    merged: dict[str, dict[str, Any]] = {}
    for name, entry in load_registry(cfg.registry_path).items():
        if isinstance(entry, dict):
            merged[name] = {**entry, "origin": _ORIGIN_SHIPPED}

    for path in user_registry_paths(cfg):
        for file in _iter_registry_files(path):
            data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError(
                    f"user registry must be a mapping of method -> entry: {file}")
            for name, entry in data.items():
                if not isinstance(entry, dict):
                    raise ValueError(f"user method {name!r} in {file} must be a mapping")
                clean = {k: v for k, v in entry.items() if k != "origin"}
                clean = _normalize_entry(clean, manifest)
                clean["origin"] = _ORIGIN_USER
                clean["source_file"] = str(file)
                merged[str(name)] = clean
    return merged


def _normalize_entry(entry: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    out = dict(entry)
    container = out.get("container")
    if container is not None or "from_manifest" in out:
        resolved = normalize_container(container if container is not None
                                       else {"from_manifest": out.pop("from_manifest")},
                                       manifest)
        if resolved:
            out["container"] = resolved
    return out


def normalized_method_entry(cfg: Config, entry: Any) -> dict[str, Any]:
    """Expand a user entry's container shorthand for validation/preview."""
    clean = {k: v for k, v in (entry or {}).items()
             if k not in ("origin", "source_file")}
    container = clean.get("container")
    if container is not None or "from_manifest" in clean:
        resolved = normalize_container(
            clean.get("container") if clean.get("container") is not None
            else {"from_manifest": clean.pop("from_manifest")},
            load_user_images(cfg),
        )
        if resolved:
            clean["container"] = resolved
    return clean


def user_method_names(cfg: Config) -> list[str]:
    return sorted(name for name, entry in load_effective_registry(cfg).items()
                  if entry.get("origin") == _ORIGIN_USER)


# --------------------------------------------------------------------------
# Standard-contract validation
# --------------------------------------------------------------------------
def validate_method_entry(
    name: str,
    entry: Any,
    *,
    known_placeholders: set[str],
    runtimes: tuple[str, ...] = _RUNTIMES,
) -> list[str]:
    """Return contract violations. Empty list means the method is runnable.

    ``known_placeholders`` is ``runs.KNOWN_PLACEHOLDERS`` — passed in rather than
    imported so this module stays free of an import cycle with the renderer.
    """
    problems: list[str] = []
    if not str(name or "").strip():
        problems.append("method name is empty")
    if not isinstance(entry, dict):
        return [f"{name}: entry must be a mapping"]

    task = entry.get("task") or []
    if isinstance(task, str):
        task = [task]
    if "footprinting" not in [str(t).lower() for t in task]:
        problems.append(f"{name}: task must include 'footprinting' (got {task!r})")

    assays = entry.get("assays") or []
    if isinstance(assays, str):
        assays = [assays]
    if not [a for a in assays if str(a).strip()]:
        problems.append(f"{name}: assays must list at least one assay")

    inputs = entry.get("inputs") or {}
    required = [str(k) for k in (inputs.get("required") or [])]
    if "bam" not in required:
        problems.append(
            f"{name}: inputs.required must contain 'bam' (the standard input); "
            f"got {required or 'nothing'}")

    outputs = entry.get("outputs") or {}
    footprints = str(outputs.get("footprints") or "").strip()
    if not footprints:
        problems.append(f"{name}: outputs.footprints is required "
                        "(the primary BED, relative to {outdir})")
    elif footprints != "footprints.bed":
        problems.append(
            f"{name}: outputs.footprints must be 'footprints.bed' so the standard "
            f"downstream (motif/evaluate) can find it; got {footprints!r}")

    container = entry.get("container")
    if isinstance(container, dict) and container.get("_missing_manifest_image"):
        problems.append(
            f"{name}: container.from_manifest references unknown image "
            f"{container['_missing_manifest_image']!r} — add it under registry/user_images.yaml")
    else:
        if not container:
            problems.append(f"{name}: container is required (an image or a from_manifest name)")
        elif isinstance(container, dict):
            present = [rt for rt in runtimes if container.get(rt)]
            if not present:
                problems.append(
                    f"{name}: container must define at least one of "
                    f"{', '.join(runtimes)} (or use from_manifest)")
            else:
                for rt in present:
                    spec = container.get(rt) or {}
                    key = "sif" if rt == "apptainer" else "image"
                    if not str(spec.get(key) or "").strip():
                        problems.append(f"{name}: container.{rt}.{key} is empty")

    commands = entry.get("commands")
    if not isinstance(commands, list) or not commands:
        problems.append(f"{name}: commands must be a non-empty list of shell templates")
    else:
        used: set[str] = set()
        for i, c in enumerate(commands, start=1):
            text = c.get("run", "") if isinstance(c, dict) else str(c)
            if not str(text).strip():
                problems.append(f"{name}: commands[{i}] is empty")
            used |= set(_PLACEHOLDER_RE.findall(str(text)))
        unknown = sorted(used - set(known_placeholders))
        if unknown:
            problems.append(
                f"{name}: unknown placeholder(s) "
                f"{', '.join('{%s}' % u for u in unknown)} — the renderer cannot "
                "supply these, so they render literally and the driver treats them "
                "as missing input")

    return problems


def contract_template() -> str:
    """A documented starter entry shown to users by the register tool."""
    return (
        "task: [footprinting]\n"
        "assays: [ATAC-seq, DNase-seq]\n"
        "strategy: motif-agnostic          # or motif-informed\n"
        "compute: cpu                      # cpu | gpu\n"
        "maturity: experimental\n"
        "in_ranking: false                 # user methods are never auto-recommended\n"
        "notes: \"One-line description.\"\n"
        "container:                        # or: {from_manifest: <name>}\n"
        "  docker: {image: \"org/tool:tag\"}\n"
        "  apptainer: {sif: tool.sif, pull: \"docker://org/tool:tag\"}\n"
        "inputs: {required: [bam, peaks], optional: [genome, assay]}\n"
        "outputs: {footprints: footprints.bed}\n"
        "commands:\n"
        "  - \"bash {drivers}/_lib/run_prepare_inputs.sh --bam {bam} --peaks {peaks} "
        "--ref-fasta {genome_fasta} --outdir {outdir} --sample {sample} --assay {assay} "
        "--macs-genome {genome_size}\"\n"
        "  - \"<your entrypoint> --bam {bam} --peaks {peaks} --outdir {outdir} --threads {threads}\"\n"
        "  - \"bash {drivers}/_lib/finalize_outputs.py --outdir {outdir} --caller <name>\"\n"
    )


# --------------------------------------------------------------------------
# Registration (write / remove)
# --------------------------------------------------------------------------
def primary_user_registry_path(cfg: Config) -> Path:
    """Where ``register_custom_method`` writes. Prefers a ``.yaml`` file path."""
    paths = user_registry_paths(cfg)
    if not paths:
        return Path(cfg.registry_path).parent / "user_tools.yaml"
    for p in paths:
        if p.suffix in (".yaml", ".yml"):
            return p
    # A directory-only config: drop a conventional file inside it.
    return paths[0] / "user_tools.yaml"


def _load_overlay_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def write_user_method(
    cfg: Config,
    name: str,
    entry: dict[str, Any],
    *,
    overwrite: bool = False,
) -> Path:
    """Validate and persist one user method. Returns the file written."""
    from .runs import KNOWN_PLACEHOLDERS

    key = str(name or "").strip()
    clean = normalized_method_entry(cfg, entry)

    problems = validate_method_entry(key, clean, known_placeholders=KNOWN_PLACEHOLDERS)
    if problems:
        raise ValueError("; ".join(problems))

    dest = primary_user_registry_path(cfg)
    existing = _load_overlay_file(dest)
    if key in existing and not overwrite:
        raise KeyError(
            f"user method {key!r} already exists in {dest}; pass overwrite=True to replace it")

    shipped = load_registry(cfg.registry_path)
    if key in shipped and not overwrite:
        raise KeyError(
            f"{key!r} is a shipped caller name; pass overwrite=True to override it "
            "(shipped registry is never modified — the override lives in the overlay)")

    existing[key] = clean
    dest.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(existing, sort_keys=False, allow_unicode=True, width=1000)
    dest.write_text(
        "# User-provided footprint methods (merged over registry/tools.yaml).\n"
        "# Generated by register_custom_method; hand-editing is supported.\n"
        "# Validate with validate_custom_method / check_registry after editing.\n"
        f"{body}",
        encoding="utf-8",
    )
    return dest


def remove_user_method(cfg: Config, name: str) -> Path:
    """Delete a user method from its overlay file. Shipped callers are refused."""
    key = str(name or "").strip()
    for path in user_registry_paths(cfg):
        for file in _iter_registry_files(path):
            data = _load_overlay_file(file)
            if key not in data:
                continue
            del data[key]
            body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000)
            file.write_text(
                "# User-provided footprint methods (merged over registry/tools.yaml).\n"
                "# Generated by register_custom_method; hand-editing is supported.\n"
                f"{body}",
                encoding="utf-8",
            )
            return file
    if key in load_registry(cfg.registry_path):
        raise KeyError(f"{key!r} is a shipped caller and cannot be removed")
    raise KeyError(f"no user method named {key!r}")


# --------------------------------------------------------------------------
# Method-config integration
# --------------------------------------------------------------------------
def register_custom_method_config(cfg: Config) -> dict[str, Any]:
    """Teach ``method_config`` about user callers and any declared knobs.

    A user method with no ``method_knobs`` resolves to an empty parameter set, so
    it needs no confirmation. A method may still declare knobs explicitly.
    """
    from . import method_config as mc

    registry = load_effective_registry(cfg)
    names: list[str] = []
    knobs: dict[str, list[dict[str, Any]]] = {}
    for name, entry in registry.items():
        if entry.get("origin") != _ORIGIN_USER:
            continue
        names.append(name)
        declared = entry.get("method_knobs")
        if isinstance(declared, list):
            knobs[name] = [k for k in declared if isinstance(k, dict)]
    mc.register_known_callers(names)
    mc.register_method_knobs(knobs)
    return {"custom_callers": sorted(names), "callers_with_knobs": sorted(knobs)}


def user_method_status(cfg: Config) -> dict[str, Any]:
    """Paths, counts, and per-entry contract problems for the user overlay."""
    from .runs import KNOWN_PLACEHOLDERS

    files = [str(p) for p in user_registry_paths(cfg)]
    groups: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for path in user_registry_paths(cfg):
        for file in _iter_registry_files(path):
            data = _load_overlay_file(file)
            groups.append({"file": str(file), "methods": sorted(data)})
            for name in data:
                seen[str(name)] = str(file)
    problems: list[str] = []
    for name, file in sorted(seen.items()):
        entry = _load_overlay_file(Path(file)).get(name)
        normalized = normalized_method_entry(cfg, entry)
        problems += validate_method_entry(name, normalized,
                                          known_placeholders=KNOWN_PLACEHOLDERS)
    return {
        "user_registry_paths": files,
        "user_images_manifest": str(user_images_path(cfg)) if user_images_path(cfg) else "",
        "files": groups,
        "methods": sorted(seen),
        "problems": problems,
        "ok": not problems,
    }
