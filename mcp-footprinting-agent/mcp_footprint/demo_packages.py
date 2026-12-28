"""Fixed Zenodo packages for the minimal demo usability path.

These are the published archives under ``demo/minimal/resources/manifest.yaml``.
MCP tools and ``setup_resources.py`` share this module. Package and scenario
names are fixed enums so an agent can call them without inventing URLs.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import tarfile
import time
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any

import yaml

from .config import REPO_ROOT, config_workdir
from .download_route import (
    ROUTE_DIRECT,
    DownloadRouteError,
    accept_staged,
    fetch_with_timing,
    host_is_remote,
    load_receipt,
    probe_url,
    relayable,
    resolve_blocked_download,
    write_receipt,
)
from .mcp_resources import ResourceError, install_resource, load_resource_manifest

# Public names exposed by MCP tools. ``bulk`` maps to manifest ``example_dataset``.
PACKAGE_NAMES = ("mini_reference", "bulk", "scatac", "bmmc", "fimo_chr19")
SCENARIO_NAMES = ("bulk", "scatac", "bmmc", "singlecell")

SCENARIO_PACKAGES: dict[str, tuple[str, ...]] = {
    "bulk": ("mini_reference", "bulk", "fimo_chr19"),
    "scatac": ("mini_reference", "scatac", "fimo_chr19"),
    "bmmc": ("mini_reference", "bmmc", "fimo_chr19"),
    "singlecell": ("mini_reference", "scatac", "bmmc", "fimo_chr19"),
}

_MANIFEST_NAME = {
    "mini_reference": "mini_reference",
    "bulk": "example_dataset",
    "scatac": "scatac",
    "bmmc": "bmmc",
    "fimo_chr19": "fimo_chr19",
}

_FIMO_TFS = (
    ("CTCF", "MA0139.2"),
    ("CEBPB", "MA0466.4"),
    ("BCL11A", "MA2324.1"),
)

# Motif annotation uses the three TFs in the published chr19 FIMO package.
# The mini MEME file contains more entries; it is not this demo's TF list.
DEMO_TF_NAMES = tuple(name for name, _accession in _FIMO_TFS)


def declared_objective_genome(objective: dict[str, Any] | None) -> dict[str, Any]:
    """Genome written on the demo objective. An omission is not hg38.

    ``human`` and ``mouse`` are not assemblies. A package file's ``genomes``
    list is archive metadata and is not read here.
    """
    from .genome_refs import explicit_genome_build

    raw = ""
    if isinstance(objective, dict):
        raw = str(objective.get("genome") or "").strip()
    if not raw:
        return {"genome": None, "genome_status": "unresolved", "source": "unspecified"}
    build = explicit_genome_build(raw)
    if not build:
        return {
            "genome": None,
            "genome_status": "unresolved",
            "source": "unrecognized",
            "token": raw,
        }
    return {"genome": build, "genome_status": "confirmed", "source": "objective"}


def declared_objective_assay(objective: dict[str, Any] | None) -> dict[str, Any]:
    """Assay written on the demo objective. An omission is not ATAC-seq."""
    raw = ""
    if isinstance(objective, dict):
        raw = str(objective.get("assay") or "").strip()
    if not raw or raw.startswith("{"):
        return {"assay": None, "assay_status": "unresolved", "source": "unspecified"}
    return {"assay": raw, "assay_status": "confirmed", "source": "objective"}


def demo_reference_defaults() -> dict[str, Any]:
    """Data and config paths every demo scenario uses.

    Paths are relative to the confirmed work directory. The caller reads the
    chr19 package: ``genome.fa`` and ``jaspar2026_mini.meme``. Annotation uses
    the chr19 FIMO package and its three TFs (CTCF, CEBPB, BCL11A), not a
    genome-wide FIMO tree or the site-wide JASPAR CORE file.
    """
    return {
        "package": "mini_reference",
        "genome_fasta": "demo/reference/genome.fa",
        "chrom_sizes": "demo/reference/genome.sizes",
        "motif_db": "demo/reference/motifs/jaspar2026_mini.meme",
        "motif_db_meme": "demo/reference/motifs/jaspar2026_mini.meme",
        "motif_db_transfac": "demo/reference/motifs/jaspar2026_tf3.transfac",
        "fimo_root": "demo/resources/fimo_chr19",
        "motif_count": 3,
        "tf_list": "demo/reference/motifs/tf_list.txt",
        "tfs": list(DEMO_TF_NAMES),
        "replaces": [
            "genome_fasta", "chrom_sizes", "motif_db", "motif_db_meme",
            "motif_db_transfac", "fimo_root", "tf_list",
        ],
    }


def demo_tf_list_text() -> str:
    """One demo TF name per line: CTCF, CEBPB, BCL11A."""
    return "".join(f"{name}\n" for name in DEMO_TF_NAMES)


def demo_transfac_text() -> str:
    """TRANSFAC ID/AC blocks for the three chr19 FIMO TFs."""
    return "".join(
        f"ID {name}\nAC {accession}\n//\n" for name, accession in _FIMO_TFS
    )


def plan_uses_demo_reference(plan: dict[str, Any] | None) -> bool:
    """True when this plan is a published demo and should use its reference."""
    body = plan if isinstance(plan, dict) else {}
    if str(body.get("demo_scenario") or "").strip():
        return True
    demo = body.get("demo")
    if isinstance(demo, dict) and str(demo.get("scenario") or "").strip():
        return True
    packages = body.get("demo_packages") or []
    if isinstance(demo, dict) and not packages:
        packages = demo.get("packages") or []
    for item in packages:
        name = item.get("package") if isinstance(item, dict) else item
        if str(name or "") == "mini_reference":
            return True
    return False


def unpacked_demo_reference(runs_root: str) -> dict[str, str]:
    """Host paths inside an unpacked mini_reference package."""
    root = str(runs_root or "").rstrip("/")
    base = f"{root}/demo/reference"
    return {
        "genome_fasta": f"{base}/genome.fa",
        "chrom_sizes": f"{base}/genome.sizes",
        "motif_db_meme": f"{base}/motifs/jaspar2026_mini.meme",
        "motif_db_transfac": f"{base}/motifs/jaspar2026_tf3.transfac",
        "tf_list": f"{base}/motifs/tf_list.txt",
        "fimo_root": f"{root}/demo/resources/fimo_chr19",
    }


def _assign_reference_assets(cfg: Any, assigned: dict[str, str]) -> None:
    assets = getattr(cfg, "reference_assets", None)
    if not isinstance(assets, dict):
        return
    for key, path in assigned.items():
        row = assets.get(key)
        if isinstance(row, dict):
            row["path"] = path
        else:
            assets[key] = {"path": path}


def apply_demo_reference_defaults(cfg: Any, runs_root: str | None = None) -> bool:
    """Point this config at the demo reference. Does not require the files yet.

    The progress job unpacks ``mini_reference`` before it submits the caller.
    The caller script is written first, so the paths have to be the demo
    default rather than whatever the site file names.
    """
    root = str(runs_root or getattr(cfg, "runs_root", "") or "").rstrip("/")
    if not root.startswith("/"):
        return False
    paths = unpacked_demo_reference(root)
    meme = paths["motif_db_meme"]
    cfg.genome_fasta = paths["genome_fasta"]
    cfg.chrom_sizes = paths["chrom_sizes"]
    cfg.motif_db = meme
    cfg.motif_db_meme = meme
    cfg.motif_db_transfac = paths["motif_db_transfac"]
    cfg.fimo_root = paths["fimo_root"]
    cfg.tf_list = paths["tf_list"]
    cache = getattr(cfg, "benchmark_fimo_cache", None)
    if isinstance(cache, dict):
        cache["default_root"] = paths["fimo_root"]
    _assign_reference_assets(cfg, {
        "genome_fasta": paths["genome_fasta"],
        "chrom_sizes": paths["chrom_sizes"],
        "motif_db": meme,
        "motif_db_meme": meme,
        "motif_db_transfac": paths["motif_db_transfac"],
        "fimo_root": paths["fimo_root"],
        "tf_list": paths["tf_list"],
    })
    return True


def apply_unpacked_demo_reference(cfg: Any, present: dict[str, bool]) -> bool:
    """Use the chr19 package when those files are already on the execution host.

    Genome and the mini MEME are one package. The chr19 FIMO tree and the
    three-TF TRANSFAC replace a genome-wide FIMO cache and JASPAR CORE file
    when those demo files are already on the host. A demo plan applies the
    same paths before unpack via ``apply_demo_reference_defaults``.
    """
    paths = unpacked_demo_reference(getattr(cfg, "runs_root", ""))
    genome = paths["genome_fasta"]
    sizes = paths["chrom_sizes"]
    if not genome.startswith("/") or not present.get(genome) or not present.get(sizes):
        return False
    cfg.genome_fasta = genome
    cfg.chrom_sizes = sizes
    assigned = {"genome_fasta": genome, "chrom_sizes": sizes}
    meme = paths["motif_db_meme"]
    if present.get(meme):
        cfg.motif_db = meme
        cfg.motif_db_meme = meme
        assigned["motif_db"] = meme
        assigned["motif_db_meme"] = meme
    tf_list = paths["tf_list"]
    if present.get(tf_list):
        cfg.tf_list = tf_list
        assigned["tf_list"] = tf_list
    transfac = paths["motif_db_transfac"]
    if present.get(transfac):
        cfg.motif_db_transfac = transfac
        assigned["motif_db_transfac"] = transfac
    fimo = paths["fimo_root"]
    if present.get(fimo):
        cfg.fimo_root = fimo
        cache = getattr(cfg, "benchmark_fimo_cache", None)
        if isinstance(cache, dict):
            cache["default_root"] = fimo
        assigned["fimo_root"] = fimo
    _assign_reference_assets(cfg, assigned)
    return True

# Files the published single-cell archives always unpack. GM12878 is one cell
# line, so scATAC has a barcode whitelist and no cell-type table. BMMC ships
# the barcode-to-type table and the class table for Ery, Mono, and HSC.
_SCENARIO_DATA: dict[str, dict[str, Any]] = {
    "scatac": {
        "mode": "library",
        "directory": "data/scatac",
        "fragments": "fragments.tsv.gz",
        "barcodes": "barcodes.txt",
        "cell_type_metadata": None,
        "note": (
            "GM12878 is one cell line, and the package has no cell-type table. "
            "Library mode uses this barcodes.txt. Do not switch to merge-all, and do not ask for a whitelist."
        ),
    },
    "bmmc": {
        "mode": "by-celltype",
        "directory": "data/bmmc",
        "fragments": "fragments.tsv.gz",
        "barcode_map": "barcode_map.tsv",
        "cell_class": "cell_class.tsv",
        "cell_types": ["Ery", "Mono", "HSC"],
        "cell_classes": {
            "Ery": "erythroid",
            "Mono": "myeloid",
            "HSC": "progenitor",
        },
        "min_cells": 1,
        "note": (
            "The cell-type table is in the package. by-celltype uses barcode_map.tsv and cell_class.tsv. "
            "The types are Ery, Mono, and HSC. Do not ask how to aggregate."
        ),
    },
}

# The scenario selected for a plan estimate. Missing packages download first
# with confirm_download=True. A full install waits for plan confirmation.
_CALL_DEMO: ContextVar[dict[str, Any] | None] = ContextVar("yeti_call_demo", default=None)
_DEMO_BOUND: ContextVar[bool] = ContextVar("yeti_call_demo_bound", default=False)


class DemoPackageError(RuntimeError):
    """Raised when a demo package cannot be resolved or installed."""


def demo_state_root() -> Path:
    """Host directory for demo downloads and unpacked trees. Not the checkout."""
    from .config import host_state_dir

    return host_state_dir("demo")


def writable_demo_root(catalog: Path, *, create: bool = False) -> Path:
    """Where a demo package may be downloaded.

    A catalog inside the checkout is read-only. Its downloads go to
    ``demo_state_root``. A catalog that is already outside the checkout,
    such as a test directory, is used as its own destination.
    """
    from .config import ConfigLoadError, outside_checkout

    try:
        resolved = outside_checkout(catalog, what="the demo directory")
    except ConfigLoadError:
        resolved = demo_state_root()
    if create:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def resolve_demo_root(explicit: str | Path | None = None) -> Path:
    """Locate ``demo/minimal`` from an explicit path, workdir, or the repo layout."""
    if explicit is not None:
        root = Path(explicit).expanduser().resolve()
        if (root / "resources" / "manifest.yaml").is_file():
            return root
        raise DemoPackageError(f"demo root has no resources/manifest.yaml: {root}")
    workdir = config_workdir()
    if (workdir / "resources" / "manifest.yaml").is_file():
        return workdir.resolve()
    candidate = REPO_ROOT.parent / "demo" / "minimal"
    if (candidate / "resources" / "manifest.yaml").is_file():
        return candidate.resolve()
    raise DemoPackageError(
        "demo/minimal was not found. Set FOOTPRINT_MCP_WORKDIR to that directory "
        "or open the YETI-MCP checkout that contains demo/minimal."
    )


def load_demo_manifest(demo_root: Path | None = None) -> dict[str, Any]:
    root = resolve_demo_root(demo_root)
    path = root / "resources" / "manifest.yaml"
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("resources"), list):
        raise DemoPackageError(f"invalid demo manifest: {path}")
    return loaded


def _resource_rows(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(row["name"]): row for row in manifest["resources"]}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _response_is_html(path: Path) -> bool:
    with path.open("rb") as handle:
        prefix = handle.read(512).lstrip().lower()
    return prefix.startswith(b"<") or b"<!doctype html" in prefix or b"<html" in prefix


def _safe_extract(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(archive, "r:*") as tar:
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if target != root and root not in target.parents:
                raise DemoPackageError(f"unsafe archive member: {member.name}")
            if member.issym() or member.islnk():
                raise DemoPackageError(f"archive member is a link: {member.name}")
        tar.extractall(root)


def _place_tree(demo_root: Path, archive: Path, destination: Path, top_name: str) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    staging = demo_root / "logs" / f"extract-{top_name}"
    if staging.exists():
        shutil.rmtree(staging)
    _safe_extract(archive, staging)
    extracted = staging / top_name
    if not extracted.is_dir():
        raise DemoPackageError(f"{archive.name} does not contain {top_name}/")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(extracted), str(destination))
    shutil.rmtree(staging, ignore_errors=True)


def _merge_tree(demo_root: Path, archive: Path, destination: Path, top_name: str) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    staging = demo_root / "logs" / f"extract-{top_name}"
    if staging.exists():
        shutil.rmtree(staging)
    _safe_extract(archive, staging)
    extracted = staging / top_name
    if not extracted.is_dir():
        raise DemoPackageError(f"{archive.name} does not contain {top_name}/")
    for child in extracted.iterdir():
        target = destination / child.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(child), str(target))
    shutil.rmtree(staging, ignore_errors=True)


def _relay_from_receipt(
    demo_root: Path,
    resource: dict[str, Any],
    cache: Path,
    kind: str,
    host: Any = None,
    *,
    staged_anyway: bool = False,
) -> dict[str, Any]:
    """Same blocked-download decision as the main workflow, for this package."""
    dest = cache / resource["destination"]
    if dest.exists() and _response_is_html(dest):
        dest.unlink()
    try:
        if staged_anyway and not host_is_remote(host):
            return accept_staged(
                demo_root,
                filename=str(resource["filename"]),
                sha256=str(resource["sha256"]),
                nbytes=int(resource["bytes"]),
                dest=dest,
                kind=kind,
            )
        return resolve_blocked_download(
            kind=kind,
            url=str(resource["source"]),
            dest=dest,
            host=host,
            nbytes=int(resource["bytes"]),
            sha256=str(resource["sha256"]),
            filename=str(resource["filename"]),
            demo_root=demo_root,
        )
    except DownloadRouteError as exc:
        if exc.kind == "not_relayable":
            raise DemoPackageError(
                f"direct download failed ({kind}): {resource['source']}. This error cannot be switched to a control-machine transfer."
            ) from exc
        if exc.kind == "checksum" or "the file is not at" in str(exc):
            raise DemoPackageError(f"direct download failed ({kind}). {exc}") from exc
        raise DemoPackageError(
            f"direct download failed ({kind}): {resource['source']}. "
            f"There is no usable control-machine transfer record ({exc})."
        ) from exc


def _remember_direct(
    demo_root: Path,
    resource: dict[str, Any],
    seconds: float,
    estimate: Any,
    note: str,
) -> None:
    try:
        current = load_receipt(demo_root)
    except DownloadRouteError:
        current = {}
    files = dict(current.get("files") or {})
    files[str(resource["filename"])] = {
        "route": ROUTE_DIRECT,
        "bytes": int(resource["bytes"]),
        "sha256": str(resource["sha256"]).lower(),
        "source": resource["source"],
        "download_seconds": round(seconds, 3),
        "download_eta_seconds": None if estimate is None else round(float(estimate), 3),
        "transfer_seconds": 0.0,
        "transfer_eta_seconds": 0.0,
        "note": note,
    }
    write_receipt(demo_root / "logs" / "download_route.json", files)


def _download_archive(demo_root: Path, resource: dict[str, Any], cache: Path) -> dict[str, Any]:
    wrapper = demo_root / "logs" / f"{resource['name']}.manifest.yaml"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(yaml.safe_dump({"resources": [resource]}), encoding="utf-8")
    socket.setdefaulttimeout(45)
    started = time.perf_counter()
    probe = probe_url(str(resource["source"]))
    if not probe["ok"]:
        kind = str(probe["kind"])
        if relayable(kind):
            return _relay_from_receipt(demo_root, resource, cache, kind)
        raise DemoPackageError(
            f"direct download failed ({kind}): {resource['source']}. This error cannot be switched to a control-machine transfer."
        )
    timing: dict[str, Any] = {}

    def _fetch(url: str, dest: Path) -> None:
        timing.update(fetch_with_timing(
            url,
            dest,
            int(resource["bytes"]),
            log=lambda message: print(message, flush=True),
        ))

    try:
        parsed = load_resource_manifest(wrapper)
        result = install_resource(parsed[0], cache, fetch=_fetch)
    except (ResourceError, OSError, TimeoutError, Exception) as exc:
        partial = (cache / resource["destination"]).with_name(resource["filename"] + ".partial")
        if partial.is_file() and _response_is_html(partial):
            partial.unlink()
        kind = "timeout" if "timed out" in str(exc).lower() or "timeout" in str(exc).lower() else "download_failed"
        try:
            return _relay_from_receipt(demo_root, resource, cache, kind, staged_anyway=True)
        except DemoPackageError as relay_error:
            raise DemoPackageError(
                f"direct download failed ({kind}): {exc}. {relay_error}"
            ) from exc
    downloaded = Path(result.path)
    if _response_is_html(downloaded):
        downloaded.unlink()
        raise DemoPackageError(
            f"{resource['source']} returned an HTML page, not an archive."
        )
    if result.reused:
        return {
            "path": downloaded,
            "reused": True,
            "seconds": time.perf_counter() - started,
            "route": ROUTE_DIRECT,
            "note": f"{resource['filename']}: the execution host already has a file that passed the checksum, so it was not downloaded again.",
            "download_seconds": 0.0,
            "download_eta_seconds": 0.0,
            "transfer_seconds": 0.0,
            "transfer_eta_seconds": 0.0,
        }
    seconds = float(timing.get("download_seconds", time.perf_counter() - started))
    estimate = timing.get("download_eta_seconds")
    eta_text = f", estimate {float(estimate):.1f}s" if isinstance(estimate, (int, float)) else ""
    note = f"{resource['filename']}: downloaded directly on the execution host in {seconds:.1f}s{eta_text}."
    _remember_direct(demo_root, resource, seconds, estimate, note)
    return {
        "path": downloaded,
        "reused": result.reused,
        "seconds": seconds,
        "route": ROUTE_DIRECT,
        "note": note,
        "download_seconds": seconds,
        "download_eta_seconds": estimate,
        "transfer_seconds": 0.0,
        "transfer_eta_seconds": 0.0,
    }


def ensure_demo_motif_files(destination: Path) -> None:
    """Write the published demo TF list and TRANSFAC when the archive omitted them."""
    motifs = destination / "motifs"
    motifs.mkdir(parents=True, exist_ok=True)
    tf_list = motifs / "tf_list.txt"
    transfac = motifs / "jaspar2026_tf3.transfac"
    if not tf_list.is_file() or tf_list.stat().st_size == 0:
        tf_list.write_text(demo_tf_list_text(), encoding="utf-8")
    if not transfac.is_file() or transfac.stat().st_size == 0:
        transfac.write_text(demo_transfac_text(), encoding="utf-8")


def _validate_reference(destination: Path) -> dict[str, Any]:
    manifest_path = destination / "manifest.json"
    if not manifest_path.is_file():
        raise DemoPackageError(f"{destination} has no manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in manifest.get("files") or []:
        path = destination / str(item["path"])
        if not path.is_file():
            raise DemoPackageError(f"missing packaged file {path}")
        if _sha256_file(path) != item["sha256"]:
            raise DemoPackageError(f"checksum mismatch for {path}")
    for required in ("genome.fa", "genome.fa.fai", "genome.sizes"):
        if not (destination / required).is_file():
            raise DemoPackageError(f"Mini Reference is missing {required}")
    return manifest


def _validate_bulk(destination: Path, demo_root: Path) -> dict[str, Any]:
    manifest_path = destination / "manifest.json"
    if not manifest_path.is_file():
        raise DemoPackageError(f"{destination} has no manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in manifest.get("files") or []:
        path = destination / str(item["path"])
        if not path.is_file():
            raise DemoPackageError(f"missing packaged file {path}")
        if _sha256_file(path) != item["sha256"]:
            raise DemoPackageError(f"checksum mismatch for {path}")
    bams = list(destination.glob("*.bam"))
    peaks = list(destination.glob("*.narrowPeak")) + list(destination.glob("*.bed"))
    if len(bams) != 1:
        raise DemoPackageError(f"expected one BAM in the dataset, found {len(bams)}")
    if not peaks:
        raise DemoPackageError("dataset has no narrowPeak file")
    ref = json.loads((demo_root / "reference" / "manifest.json").read_text(encoding="utf-8"))
    region = manifest.get("region") or {}
    ref_region = ref["regions"][0]
    if region.get("chrom") != ref_region.get("chrom"):
        raise DemoPackageError("dataset chromosome does not match the Mini Reference")
    if region.get("start_0based") != ref_region.get("start_0based"):
        raise DemoPackageError("dataset window does not match the Mini Reference")
    return manifest


def _package_ready(demo_root: Path, package: str, resource: dict[str, Any]) -> bool:
    if package == "mini_reference":
        destination = demo_root / "reference"
        if not (destination / "manifest.json").is_file():
            return False
        try:
            current = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return False
        if current.get("mini_reference_version") != resource["version"]:
            return False
        try:
            _validate_reference(destination)
        except DemoPackageError:
            return False
        return True
    if package == "bulk":
        destination = demo_root / "data"
        if not (destination / "manifest.json").is_file():
            return False
        try:
            current = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return False
        if current.get("dataset_version") != resource["version"]:
            return False
        try:
            _validate_bulk(destination, demo_root)
        except DemoPackageError:
            return False
        return True
    destination = demo_root / str(resource["extract_to"])
    if package == "fimo_chr19":
        return all(
            (destination / name / accession / "fimo.tsv").is_file()
            for name, accession in _FIMO_TFS
        )
    return (destination / "manifest.json").is_file()


def package_status(demo_root: Path | None = None) -> dict[str, Any]:
    catalog = resolve_demo_root(demo_root)
    root = writable_demo_root(catalog)
    manifest = load_demo_manifest(catalog)
    rows = _resource_rows(manifest)
    from .demo_remote import execution_binding, ready_map, remote_demo_layout

    bound = execution_binding()
    remote_rows = {name: rows[_MANIFEST_NAME[name]] for name in PACKAGE_NAMES}
    remote_ready = ready_map(bound[0], bound[1], remote_rows) if bound else {}
    packages = []
    for package in PACKAGE_NAMES:
        resource = rows[_MANIFEST_NAME[package]]
        if bound:
            extract_to = remote_demo_layout(bound[1], package, resource)["destination"]
            ready = bool(remote_ready.get(package))
        else:
            extract_to = (
                "reference" if package == "mini_reference"
                else "data" if package == "bulk"
                else str(resource.get("extract_to") or "")
            )
            ready = _package_ready(root, package, resource)
        packages.append({
            "package": package,
            "manifest_name": resource["name"],
            "version": resource["version"],
            "bytes": int(resource["bytes"]),
            "sha256": resource["sha256"],
            "source": resource["source"],
            "ready": ready,
            "extract_to": extract_to,
        })
    publication = manifest.get("publication") or {}
    return {
        "ok": True,
        "demo_root": f"{bound[1]}/demo" if bound else str(catalog),
        "state_root": f"{bound[1]}/demo" if bound else str(root),
        "packages": packages,
        "scenarios": {
            name: {"packages": list(pkgs)}
            for name, pkgs in SCENARIO_PACKAGES.items()
        },
        "publication": publication,
    }


def install_demo_package(
    package: str,
    *,
    demo_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Download and unpack one fixed demo package. Names: see PACKAGE_NAMES."""
    name = str(package or "").strip()
    if name not in PACKAGE_NAMES:
        return {
            "ok": False,
            "error": f"unknown package {package!r}; choose from {', '.join(PACKAGE_NAMES)}",
        }
    catalog = resolve_demo_root(demo_root)
    manifest = load_demo_manifest(catalog)
    resource = _resource_rows(manifest)[_MANIFEST_NAME[name]]
    from .demo_remote import execution_binding, install_on_execution_host

    bound = execution_binding()
    if bound is not None:
        try:
            return install_on_execution_host(
                bound[0], bound[1], name, resource, catalog, force=force,
            )
        except DemoPackageError as exc:
            return {
                "ok": False,
                "package": name,
                "error": str(exc),
                "demo_root": f"{bound[1]}/demo",
            }
    root = writable_demo_root(catalog, create=True)
    cache = root / "download-cache"
    cache.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    if not force and _package_ready(root, name, resource):
        return {
            "ok": True,
            "package": name,
            "reused": True,
            "demo_root": str(root),
            "bytes": int(resource["bytes"]),
            "sha256": resource["sha256"],
            "source": resource["source"],
            "seconds": round(time.perf_counter() - started, 3),
        }
    try:
        fetched = _download_archive(root, resource, cache)
        path = Path(fetched["path"])
        reused = bool(fetched["reused"])
        seconds = float(fetched["seconds"])
        digest = _sha256_file(path)
        if digest != resource["sha256"]:
            raise DemoPackageError(
                f"{name} sha256 does not match the manifest after download"
            )
        if path.stat().st_size > 800 * 1024 * 1024:
            raise DemoPackageError(
                f"{name} is larger than 800 MiB; refusing an unexpected full reference"
            )
        if name == "mini_reference":
            destination = root / "reference"
            _place_tree(root, path, destination, "mini_reference")
            ensure_demo_motif_files(destination)
            inner = _validate_reference(destination)
            if inner.get("mini_reference_version") != resource["version"]:
                raise DemoPackageError("Mini Reference version does not match the demo manifest")
        elif name == "bulk":
            if not (root / "reference" / "manifest.json").is_file():
                raise DemoPackageError(
                    "install mini_reference before bulk so the dataset window can be checked"
                )
            destination = root / "data"
            _merge_tree(root, path, destination, "dataset")
            _validate_bulk(destination, root)
        else:
            destination = root / str(resource["extract_to"])
            _place_tree(root, path, destination, str(resource["top_name"]))
            if not _package_ready(root, name, resource):
                raise DemoPackageError(f"{name} archive did not produce {destination}")
    except DemoPackageError as exc:
        return {"ok": False, "package": name, "error": str(exc), "demo_root": str(root)}
    return {
        "ok": True,
        "package": name,
        "reused": reused,
        "anonymous_download": not reused,
        "demo_root": str(root),
        "bytes": path.stat().st_size,
        "sha256": digest,
        "source": resource["source"],
        "seconds": round(seconds, 3),
        "route": fetched["route"],
        "note": fetched["note"],
        "download_seconds": fetched["download_seconds"],
        "download_eta_seconds": fetched["download_eta_seconds"],
        "transfer_seconds": fetched["transfer_seconds"],
        "transfer_eta_seconds": fetched["transfer_eta_seconds"],
        "extract_to": str(destination),
    }


def _size_label(nbytes: int) -> str:
    if nbytes >= 1024 ** 3:
        return f"{nbytes / 1024 ** 3:.1f} GiB"
    if nbytes >= 1024 ** 2:
        return f"{nbytes / 1024 ** 2:.1f} MiB"
    return f"{nbytes / 1024:.0f} KiB"


def _chroms_from_region(region: str) -> str:
    head = str(region or "").split(":", 1)[0].strip()
    return head


def bind_call_demo() -> tuple[Token[dict[str, Any] | None], Token[bool]] | None:
    """Keep a demo selected inside this call. A nested call keeps the same one."""
    if _DEMO_BOUND.get():
        return None
    return (_CALL_DEMO.set(_CALL_DEMO.get()), _DEMO_BOUND.set(True))


def reset_call_demo(token: tuple[Token[dict[str, Any] | None], Token[bool]] | None) -> None:
    if token is None:
        return
    demo_token, bound_token = token
    _DEMO_BOUND.reset(bound_token)
    _CALL_DEMO.reset(demo_token)


def clear_demo_compute() -> None:
    """Drop the scenario selected for this call."""
    _CALL_DEMO.set(None)


def active_demo_compute() -> dict[str, Any] | None:
    """Demo workload for this call.

    A scenario stored on the current ``request_plan`` is used when this call
    did not select one. An earlier process's ``.active-demo.json`` is not read.
    """
    current = _CALL_DEMO.get()
    if isinstance(current, dict) and current.get("scenario"):
        return dict(current)
    try:
        from .request_plan import current_request_plan

        plan = current_request_plan()
    except Exception:
        plan = None
    scenario = ""
    if isinstance(plan, dict):
        demo = plan.get("demo")
        if isinstance(demo, dict):
            scenario = str(demo.get("scenario") or "")
        if not scenario:
            scenario = str(plan.get("demo_scenario") or "")
    if not scenario:
        return None
    try:
        return demo_compute(scenario)
    except DemoPackageError:
        return None


def demo_compute(
    scenario: str,
    demo_root: Path | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Work this demo scenario actually runs, for time estimates.

    Chromosome and archive sizes come from the published manifest. Every demo
    annotates the three TFs in the chr19 FIMO package.
    A package that is already unpacked contributes no further download.
    """
    name = str(scenario or "").strip()
    if name not in SCENARIO_PACKAGES:
        raise DemoPackageError(
            f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIO_NAMES)}"
        )
    root = resolve_demo_root(demo_root)
    manifest = load_demo_manifest(root)
    rows = _resource_rows(manifest)
    objective = manifest.get("objective") if isinstance(manifest.get("objective"), dict) else {}
    declared = declared_objective_genome(objective)
    packages = SCENARIO_PACKAGES[name]
    n_tfs = len(_FIMO_TFS)
    if name == "bulk":
        assay = str(objective.get("assay") or "").strip()
        if not assay:
            raise DemoPackageError(
                "bulk demo manifest has no objective.assay. ATAC-seq was not assumed."
            )
        cell_line = str(objective.get("cell_line") or "GM12878")
        n_libraries = 1
    elif name == "bmmc":
        assay = "scATAC"
        cell_line = ""
        n_libraries = 3
    else:
        assay = "scATAC"
        cell_line = "GM12878" if name == "scatac" else ""
        n_libraries = 1
    library = _published_library(root, name)
    rows_ready = status["packages"] if status is not None else package_status(root)["packages"]
    ready = {
        row["package"]: bool(row["ready"])
        for row in rows_ready
    }
    downloads: list[dict[str, Any]] = []
    downloads.append({
        "tool": "ensure_references",
        "bytes": 0,
        "note": "the chr19 reference uses the mini_reference package; the full genome is not downloaded",
    })
    for package in packages:
        resource = rows[_MANIFEST_NAME[package]]
        nbytes = 0 if ready.get(package) else int(resource["bytes"])
        downloads.append({
            "tool": "prepare_demo",
            "id": package,
            "bytes": nbytes,
            "url": str(resource.get("source") or ""),
            "note": (
                f"{package} is already on the execution host; do not download"
                if nbytes == 0
                else f"{package}，{_size_label(int(resource['bytes']))}"
            ),
        })
    return {
        "scenario": name,
        "assay": assay,
        "genome": declared["genome"],
        "genome_status": declared["genome_status"],
        "chroms": _chroms_from_region(str(objective.get("region") or "")),
        "n_tfs": n_tfs,
        "n_libraries": n_libraries,
        "n_reads": library.get("n_reads"),
        "n_fragments": library.get("n_fragments"),
        "n_barcodes": library.get("n_barcodes"),
        "cell_line": cell_line,
        "packages": list(packages),
        "downloads": downloads,
        **({"library_scale": _bulk_read_scale(root)} if name == "bulk" else {}),
    }


def _installed_bulk_manifest(catalog: Path) -> Path | None:
    """Manifest of the unpacked bulk dataset, in the catalog or the host install."""
    direct = catalog / "data" / "manifest.json"
    if direct.is_file():
        return direct
    installed = writable_demo_root(catalog) / "data" / "manifest.json"
    if installed.is_file():
        return installed
    return None


def _bulk_read_scale(root: Path) -> dict[str, Any]:
    """Read count for the official bulk demo.

    The count is ``read_counts.mapped_reads`` in the unpacked dataset
    manifest. The packager stores the number of non-unmapped alignment
    records in the chr19 BAM slice, and the official demo runner passes
    that field as ``n_reads``. It is not divided by 2 and it is not
    inferred from file size. A missing package stays missing; no other
    library's count is substituted.
    """
    relative = "data/manifest.json"
    record: dict[str, Any] = {
        "status": "missing",
        "unit": "reads",
        "n_reads": None,
        "path": relative,
        "field": "read_counts.mapped_reads",
        "counting_method": "non_unmapped_alignment_records_in_chr19_slice",
    }
    path = _installed_bulk_manifest(root)
    if path is None:
        record["note"] = (
            "The bulk dataset is not unpacked. "
            f"{relative} {record['field']} is required before a reads-scaled "
            "resource prediction. Do not substitute a published core value."
        )
        return record
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        record["status"] = "unreadable"
        record["note"] = f"{relative} could not be read: {exc}"
        return record
    counts = loaded.get("read_counts") if isinstance(loaded.get("read_counts"), dict) else {}
    value = counts.get("mapped_reads")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        record["note"] = (
            f"{relative} has no positive {record['field']}. "
            "Pass that count; do not guess it from BAM bytes or alignments divided by 2."
        )
        return record
    record["status"] = "present"
    record["resolved_path"] = str(path)
    record["n_reads"] = int(value)
    records = counts.get("records")
    if isinstance(records, (int, float)) and not isinstance(records, bool):
        record["records"] = int(records)
    record["note"] = (
        "n_reads is read_counts.mapped_reads from the unpacked bulk dataset manifest."
    )
    return record


def _published_library(root: Path, scenario: str) -> dict[str, int]:
    """Library scale already fixed for a demo scenario.

    Single-cell counts are the published chr19 slices. Bulk reads come
    only from the unpacked dataset manifest.
    """
    if scenario == "bulk":
        scale = _bulk_read_scale(root)
        count = scale.get("n_reads")
        if isinstance(count, int) and count > 0:
            return {"n_reads": count}
        return {}
    path = root / "resources" / "singlecell_provenance.yaml"
    if not path.is_file():
        return {}
    try:
        import yaml
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    datasets = loaded.get("datasets") if isinstance(loaded.get("datasets"), dict) else {}
    row = datasets.get(scenario) if isinstance(datasets.get(scenario), dict) else {}
    out: dict[str, int] = {}
    for key in ("n_reads", "n_fragments", "n_barcodes"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) > 0:
            out[key] = int(value)
    return out


def _recommend_caller_counts(recommend: dict[str, Any], compute: dict[str, Any]) -> dict[str, Any]:
    """Keep a determined library count on the recommend_caller payload."""
    out = dict(recommend)
    for key in ("n_reads", "n_fragments", "n_barcodes", "n_tfs"):
        if out.get(key) in (None, "") and compute.get(key):
            out[key] = compute[key]
    return out


_BULK_DATASET_FILES = {
    "bam": "ENCFF415FEC.chr19.bam",
    "bai": "ENCFF415FEC.chr19.bam.bai",
    "peaks": "ENCFF346CZA.chr19.narrowPeak",
}
_DEMO_PATH_KEYS = (
    "bam", "bai", "peaks", "manifest",
    "fragments", "barcodes", "barcode_map", "cell_class",
    "genome_fasta", "chrom_sizes", "motif_db", "motif_db_meme",
    "motif_db_transfac", "tf_list", "fimo_root",
)
_DEMO_SCALAR_KEYS = (
    "pre_shifted", "peaks_source", "chroms", "region", "cell_line",
    "max_motifs", "n_reads", "n_fragments", "n_barcodes", "n_tfs",
    "scatac_mode", "cell_types", "min_cells", "assay", "genome",
)


def _blank_demo_value(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _demo_runs_root(runs_root: str = "") -> str:
    from .demo_remote import execution_binding

    bound = execution_binding()
    if bound is not None:
        return str(bound[1]).rstrip("/")
    root = str(runs_root or "").rstrip("/")
    if root.startswith("/"):
        return root
    try:
        from .config import load_config

        return str(load_config().runs_root or "").rstrip("/")
    except Exception:
        return ""


def _join_demo(root: str, value: Any) -> Any:
    text = str(value or "").strip()
    if not text or text.startswith("/") or not str(root or "").startswith("/"):
        return value
    return f"{str(root).rstrip('/')}/{text.lstrip('/')}"


def bulk_dataset_filenames() -> dict[str, str]:
    """Filenames of the published bulk chr19 BAM, index, and peaks.

    ``data/manifest.json`` wins when the package is unpacked. Otherwise the
    names are the v2 dataset files shipped in that package.
    """
    names = dict(_BULK_DATASET_FILES)
    candidates: list[Path] = []
    try:
        candidates.append(resolve_demo_root() / "data" / "manifest.json")
    except DemoPackageError:
        pass
    candidates.append(
        Path.home() / ".cache" / "yeti-mcp" / "clean-state" / "demo" / "data" / "manifest.json"
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for item in body.get("files") or []:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("path") or "").strip()
            filename = Path(rel).name
            if not filename:
                continue
            if filename.endswith(".bam.bai") or filename.endswith(".bai"):
                names["bai"] = filename
            elif filename.endswith(".bam"):
                names["bam"] = filename
            elif filename.endswith(".narrowPeak") or filename.endswith(".bed"):
                names["peaks"] = filename
        break
    return names


def demo_declared_inputs(scenario: str, *, runs_root: str = "") -> dict[str, Any]:
    """Preset paths and processing fields for one published demo scenario.

    Paths are absolute under the execution work directory when that directory
    is known. A missing package does not invent a different dataset.
    """
    name = str(scenario or "").strip()
    if name not in {"bulk", "scatac", "bmmc"}:
        return {}
    root = _demo_runs_root(runs_root)
    if root.startswith("/"):
        ref = unpacked_demo_reference(root)
    else:
        ref = {
            "genome_fasta": "demo/reference/genome.fa",
            "chrom_sizes": "demo/reference/genome.sizes",
            "motif_db_meme": "demo/reference/motifs/jaspar2026_mini.meme",
            "motif_db_transfac": "demo/reference/motifs/jaspar2026_tf3.transfac",
            "tf_list": "demo/reference/motifs/tf_list.txt",
            "fimo_root": "demo/resources/fimo_chr19",
        }
    meme = ref["motif_db_meme"]
    try:
        objective = load_demo_manifest().get("objective") or {}
    except DemoPackageError:
        objective = {}
    if not isinstance(objective, dict):
        objective = {}
    region = str(objective.get("region") or "chr19:0-58617616")
    out: dict[str, Any] = {
        "genome_fasta": ref["genome_fasta"],
        "chrom_sizes": ref["chrom_sizes"],
        "motif_db": meme,
        "motif_db_meme": meme,
        "motif_db_transfac": ref["motif_db_transfac"],
        "tf_list": ref["tf_list"],
        "fimo_root": ref["fimo_root"],
        "region": region,
        "chroms": _chroms_from_region(region),
        "max_motifs": len(_FIMO_TFS),
        "n_tfs": len(_FIMO_TFS),
    }
    if name == "bulk":
        files = bulk_dataset_filenames()
        data = f"{root}/demo/data" if root.startswith("/") else "demo/data"
        out["bam"] = f"{data}/{files['bam']}"
        out["bai"] = f"{data}/{files['bai']}"
        out["peaks"] = f"{data}/{files['peaks']}"
        out["manifest"] = f"{data}/manifest.json"
        out["pre_shifted"] = str(objective.get("pre_shifted") or "0")
        out["peaks_source"] = "supply"
        out["cell_line"] = str(objective.get("cell_line") or "GM12878")
    else:
        try:
            defaults = scenario_defaults(name) or {}
        except DemoPackageError:
            defaults = {}
        for key in ("fragments", "barcodes", "barcode_map", "cell_class", "cell_types", "min_cells"):
            if not _blank_demo_value(defaults.get(key)):
                out[key] = defaults[key]
        if defaults.get("mode"):
            out["scatac_mode"] = defaults["mode"]
        out["pre_shifted"] = "4/-5"
        out["peaks_source"] = "macs2"
        if name == "scatac":
            out["cell_line"] = "GM12878"
    catalog: Path | None
    try:
        catalog = resolve_demo_root()
    except DemoPackageError:
        catalog = None
    if catalog is not None:
        if name == "bulk":
            count = _bulk_read_scale(catalog).get("n_reads")
            if isinstance(count, int) and count > 0:
                out["n_reads"] = count
        else:
            for key, value in _published_library(catalog, name).items():
                out[key] = value
    return out


def declared_demo_inputs(plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Declared demo inputs for this plan. A value already stored wins."""
    if isinstance(plan, dict):
        body: dict[str, Any] | None = plan
    else:
        from .request_plan import current_request_plan

        current = current_request_plan()
        body = current if isinstance(current, dict) else None
        if not isinstance(body, dict) or not str(body.get("demo_scenario") or "").strip():
            from .context_manager import bound_resolution, load_confirmed_plan

            handle = str((bound_resolution() or {}).get("context_handle") or "").strip()
            saved = load_confirmed_plan(handle) if handle else None
            if isinstance(saved, dict):
                body = saved
    if not isinstance(body, dict):
        return {}
    scenario = str(body.get("demo_scenario") or "").strip()
    if not scenario:
        demo = body.get("demo") if isinstance(body.get("demo"), dict) else {}
        scenario = str(demo.get("scenario") or "").strip()
    if scenario not in {"bulk", "scatac", "bmmc"}:
        return {}
    try:
        from .config import load_config

        root = str(load_config().runs_root or "")
    except Exception:
        root = ""
    merged: dict[str, Any] = dict(demo_declared_inputs(scenario, runs_root=root))
    user = body.get("user_inputs") if isinstance(body.get("user_inputs"), dict) else {}
    paths = user.get("paths") if isinstance(user.get("paths"), dict) else {}
    params = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
    direct = body.get("direct_inputs") if isinstance(body.get("direct_inputs"), dict) else {}
    for key in _DEMO_SCALAR_KEYS:
        if not _blank_demo_value(user.get(key)):
            merged[key] = user[key]
        elif not _blank_demo_value(body.get(key)):
            merged[key] = body[key]
    for source in (params, direct, paths):
        for key, value in source.items():
            if key in {"source", "directory"} or _blank_demo_value(value):
                continue
            merged[key] = value
    if str(body.get("genome_status") or "") == "confirmed" and body.get("genome"):
        merged["genome"] = body["genome"]
    if body.get("assay"):
        merged["assay"] = body["assay"]
    root = _demo_runs_root(root)
    for key in _DEMO_PATH_KEYS:
        if key in merged:
            merged[key] = _join_demo(root, merged[key])
    return {key: value for key, value in merged.items() if not _blank_demo_value(value)}


def apply_declared_demo_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Copy the demo preset onto a plan that does not already name those inputs."""
    if not isinstance(plan, dict) or not str(plan.get("demo_scenario") or "").strip():
        return plan
    declared = declared_demo_inputs(plan)
    if not declared:
        return plan
    body = dict(plan)
    user = dict(body.get("user_inputs") or {}) if isinstance(body.get("user_inputs"), dict) else {}
    paths = dict(user.get("paths") or {})
    sources = dict(user.get("sources") or {})
    for key in _DEMO_PATH_KEYS:
        if _blank_demo_value(paths.get(key)) and not _blank_demo_value(declared.get(key)):
            paths[key] = declared[key]
            sources.setdefault(f"paths.{key}", "demo_preset")
    for key in _DEMO_SCALAR_KEYS:
        if _blank_demo_value(user.get(key)) and not _blank_demo_value(declared.get(key)):
            user[key] = declared[key]
            sources.setdefault(key, "demo_preset")
    user["paths"] = paths
    user["sources"] = sources
    body["user_inputs"] = user
    params = dict(body.get("parameters") or {}) if isinstance(body.get("parameters"), dict) else {}
    for key, value in declared.items():
        if _blank_demo_value(params.get(key)):
            params[key] = value
    body["parameters"] = params
    if not body.get("preparation"):
        bam = str(paths.get("bam") or "").strip()
        peaks = str(paths.get("peaks") or "").strip()
        direct = dict(body.get("direct_inputs") or {}) if isinstance(body.get("direct_inputs"), dict) else {}
        if bam and peaks and (_blank_demo_value(direct.get("bam")) or direct.get("source") == "package_manifest"):
            direct = {
                "source": "demo_preset" if sources.get("paths.bam") == "demo_preset" else "plan",
                "bam": bam,
                "peaks": peaks,
            }
            if paths.get("bai"):
                direct["bai"] = paths["bai"]
            if paths.get("manifest"):
                direct["manifest"] = paths["manifest"]
            body["direct_inputs"] = direct
    return body


def remember_demo_scenario(
    scenario: str,
    demo_root: Path | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep this scenario's workload for later steps of this call."""
    demo = demo_compute(scenario, demo_root=demo_root, status=status)
    _CALL_DEMO.set(demo)
    return dict(demo)


def prepare_demo(
    scenario: str,
    *,
    demo_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Install the fixed package set for one demo scenario."""
    name = str(scenario or "").strip()
    if name not in SCENARIO_PACKAGES:
        return {
            "ok": False,
            "error": f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIO_NAMES)}",
        }
    try:
        compute = remember_demo_scenario(name, demo_root=demo_root)
    except DemoPackageError as exc:
        return {"ok": False, "scenario": name, "error": str(exc)}
    packages = SCENARIO_PACKAGES[name]
    from .demo_remote import execution_binding, prepare_packages_on_host

    bound = execution_binding()
    if bound is not None:
        catalog = resolve_demo_root(demo_root)
        return prepare_packages_on_host(
            bound[0], bound[1], name, list(packages), catalog, compute,
        )
    stages: list[dict[str, Any]] = []
    for package in packages:
        result = install_demo_package(package, demo_root=demo_root, force=force)
        stages.append(result)
        if result.get("in_progress"):
            return {
                "ok": True,
                "in_progress": True,
                "scenario": name,
                "packages": list(packages),
                "defaults": scenario_defaults(name, demo_root),
                "stages": stages,
                "compute": compute,
                "package": result.get("package"),
                "summary": result.get("summary") or f"{result.get('package')} is downloading on the execution host",
        "next": (
            "This package keeps downloading on the execution host after this call returns. "
            "Call demo_download_health for the two progress bars. "
            "Do not start another prepare_demo for it. "
            "The confirmed plan continues after the package is unpacked."
        ),
            }
        if not result.get("ok"):
            return {
                "ok": False,
                "scenario": name,
                "packages": list(packages),
                "defaults": scenario_defaults(name, demo_root),
                "stages": stages,
                "compute": compute,
                "error": result.get("error"),
            }
    status = package_status(demo_root)
    return {
        "ok": True,
        "scenario": name,
        "packages": list(packages),
        "defaults": scenario_defaults(name, demo_root),
        "compute": compute,
        "stages": stages,
        "demo_root": status["demo_root"],
        "ready": {
            row["package"]: row["ready"]
            for row in status["packages"]
            if row["package"] in packages
        },
        "next": (
            "These packages belong to the confirmed plan. Continue the remaining "
            "setup_steps. Pass defaults to run_scatac_pseudobulk when this "
            "scenario has them."
        ),
    }


def demo_download_health(scenario: str | None = None) -> dict[str, Any]:
    """Byte progress of the scenario packages on the execution host.

    Does not download. An omitted scenario uses the one recorded by
    ``prepare_demo``. The Overall progress bar is the sum of those package sizes.
    """
    from .demo_remote import (
        build_demo_download_report,
        classify_download,
        execution_binding,
        probe_install_files,
        ready_map,
        remote_demo_layout,
    )

    name = str(scenario or "").strip()
    if not name:
        active = active_demo_compute() or {}
        name = str(active.get("scenario") or "").strip()
    if not name:
        try:
            from .request_plan import current_request_plan

            name = str((current_request_plan() or {}).get("demo_scenario") or "").strip()
        except Exception:
            name = ""
    if name and name not in SCENARIO_PACKAGES:
        return {
            "ok": False,
            "measured": False,
            "error": f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIO_NAMES)}",
        }
    packages = SCENARIO_PACKAGES[name] if name else PACKAGE_NAMES
    try:
        root = resolve_demo_root()
        manifest = load_demo_manifest(root)
    except DemoPackageError as exc:
        return {"ok": False, "measured": False, "scenario": name or None, "error": str(exc)}
    rows = _resource_rows(manifest)
    selected = {package: rows[_MANIFEST_NAME[package]] for package in packages}
    bound = execution_binding()
    if bound is None:
        return {
            "ok": False,
            "measured": False,
            "scenario": name or None,
            "error": "No SSH execution host is bound, so the demo cache on the workdir cannot be read.",
        }
    ex, runs_root = bound
    probed = probe_install_files(ex, runs_root, selected)
    if not probed.get("ok"):
        return {
            "ok": False,
            "measured": False,
            "scenario": name or None,
            "error": probed.get("error") or "install progress probe failed",
        }
    ready = ready_map(ex, runs_root, selected)
    observed = {
        str(row.get("package")): row
        for row in probed.get("packages") or []
        if isinstance(row, dict)
    }
    classified = []
    for package in packages:
        resource = selected[package]
        layout = remote_demo_layout(runs_root, package, resource)
        classified.append(classify_download(
            observed.get(package) or {},
            ready=bool(ready.get(package)),
            expected=int(resource["bytes"]),
            package=package,
            filename=str(resource["filename"]),
            version=str(resource.get("version") or ""),
            part_path=layout["archive"] + ".part",
            destination=layout["destination"],
        ))
    if not name:
        active_rows = [row for row in classified if row["state"] != "absent"]
        if active_rows:
            classified = active_rows
    report = build_demo_download_report(
        classified,
        scenario=name or None,
        plan_order=_confirmed_plan_order(ex),
        setup_started=bool(probed.get("setup_progress_present")),
    )
    report["ok"] = True
    report["demo_root"] = f"{runs_root}/demo"
    report["cache"] = f"{runs_root}/_demo_cache"
    return report


def _confirmed_plan_order(ex: Any) -> str:
    """Phase order of the confirmed plan. Empty when this process has no plan."""
    try:
        from .config import load_config
        from .request_plan import current_request_plan
        from .workflow_progress import confirmed_plan_order, load_plan_for_workflow

        plan = current_request_plan() or {}
        if not (plan.get("goal") or plan.get("stages")):
            plan = load_plan_for_workflow(load_config(), ex) or {}
        if not (plan.get("goal") or plan.get("stages") or plan.get("confirmed")):
            return ""
        return confirmed_plan_order(plan)
    except Exception:
        return ""


def _setup_progress_doc(out: dict[str, Any]) -> dict[str, Any]:
    progress = out.get("progress")
    if isinstance(progress, dict) and (progress.get("steps") or progress.get("orchestrated")):
        return progress
    setup = out.get("setup")
    if isinstance(setup, dict) and isinstance(setup.get("progress"), dict):
        return setup["progress"]
    return {}


def _another_setup_step_is_running(progress: dict[str, Any]) -> bool:
    """True when a setup step other than the demo download is the active step."""
    for key in ("orchestrated", "steps"):
        for row in progress.get(key) or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("tool") or "") == "prepare_demo":
                continue
            if str(row.get("status") or "").lower() == "in_progress":
                return True
    return False


def _demo_packages_unfinished(demo: dict[str, Any]) -> bool:
    packages = demo.get("packages")
    if not isinstance(packages, list) or not packages:
        return False
    return any(
        isinstance(row, dict) and str(row.get("state") or "") != "ready"
        for row in packages
    )


def overlay_demo_download(out: dict[str, Any], *, setup_started: bool) -> None:
    """Keep the package overall while a demo package is still unfinished.

    Bytes already unpacked stay on that overall. A setup progress file does
    not replace it with a 0% confirmed-plan bar. The plan bar returns when
    another setup step is running, or when every package is unpacked.
    """
    try:
        demo = demo_download_health()
    except Exception as exc:
        out["demo_download"] = {"ok": False, "measured": False, "error": str(exc)}
        return
    out["demo_download"] = demo
    if not demo.get("ok") or not demo.get("measured"):
        return
    unfinished = _demo_packages_unfinished(demo)
    if setup_started and (not unfinished or _another_setup_step_is_running(_setup_progress_doc(out))):
        return
    out["bars"] = demo.get("bars") or {}
    prior = str(out.get("note") or "").strip()
    note = str(demo.get("note") or "").strip()
    out["note"] = f"{note} {prior}".strip()
    out["summary"] = str(demo.get("summary") or (out.get("bars") or {}).get("text") or "").strip()
    out["plan"] = demo.get("plan")


def scenario_defaults(name: str, demo_root: Path | None = None) -> dict[str, Any] | None:
    """Shipped aggregation inputs for one demo scenario.

    Paths point at the unpacked package. A remote executor uses the workdir
    copy; otherwise they are under the demo root. The files are part of the
    published archive even when that directory is not unpacked yet.
    """
    spec = _SCENARIO_DATA.get(str(name or "").strip())
    if spec is None:
        return None
    catalog = resolve_demo_root(demo_root)
    root = writable_demo_root(catalog)
    from .demo_remote import execution_binding

    bound = execution_binding()
    base = (
        f"{str(bound[1]).rstrip('/')}/demo/{spec['directory']}"
        if bound is not None
        else str(root / spec["directory"])
    )
    defaults: dict[str, Any] = {"mode": spec["mode"], "directory": base}
    for key in ("fragments", "barcodes", "barcode_map", "cell_class"):
        filename = spec.get(key)
        if isinstance(filename, str) and filename:
            defaults[key] = f"{base}/{filename}"
    for key in ("cell_type_metadata", "cell_types", "cell_classes", "min_cells", "note"):
        if key in spec:
            defaults[key] = spec[key]
    defaults["reference"] = demo_reference_defaults()
    return defaults


def _present_inputs(root: Path, directory: str, *patterns: str) -> dict[str, Any]:
    folder = root / directory
    found = {
        pattern: sorted(str(path) for path in folder.glob(pattern) if path.is_file())
        for pattern in patterns
    }
    return {
        "directory": directory,
        "ready": folder.is_dir() and any(found.values()),
        "files": found,
    }


def demo_configuration(
    demo_root: Path | None = None,
    status: dict[str, Any] | None = None,
    only: str | None = None,
) -> dict[str, Any]:
    """Questionnaire answers already fixed by the shipped demo manifest.

    Asking to run the demo selects this configuration. Scenario and motif
    family stay open only when the user did not name them.
    """
    root = resolve_demo_root(demo_root)
    if status is None:
        status = package_status(root)
    manifest = load_demo_manifest(root)
    objective = manifest.get("objective") if isinstance(manifest.get("objective"), dict) else {}
    declared = declared_objective_genome(objective)
    genome = declared["genome"]
    preference = str(objective.get("goal") or "balanced")
    shared_plan = {
        "input_mode": "call_with_registry",
        "data_source": "user_paths",
        "genome": genome,
        "genome_status": declared["genome_status"],
        "goal": "footprint_motif",
    }
    from .demo_remote import execution_binding, present_inputs

    bound = execution_binding()

    def inputs(directory: str, *patterns: str) -> dict[str, Any]:
        skipped = (
            (only == "bulk" and directory != "data")
            or (only == "scatac" and directory != "data/scatac")
            or (only == "bmmc" and directory != "data/bmmc")
            or only == "singlecell"
        )
        if skipped:
            return {"directory": directory, "ready": False, "files": {}, "skipped": True}
        if bound is None:
            return _present_inputs(root, directory, *patterns)
        return present_inputs(bound[0], f"{bound[1]}/demo/{directory}", *patterns)

    declared_assay = declared_objective_assay(objective)
    if declared["genome_status"] == "confirmed":
        genome_line = " The objective already names the genome. Do not rewrite it."
    else:
        genome_line = " The objective does not name a genome. Ask the user. Do not fill in hg38."
    if declared_assay["assay_status"] == "confirmed":
        assay_line = " The objective already names the assay. Do not ask again."
    else:
        assay_line = (
            " The objective does not name an assay. For bulk, ask the user. Do not fill in ATAC-seq."
            " The scatac and bmmc scenarios are still scATAC-seq."
        )
    return {
        "ok": True,
        "selected_by": (
            "The user asking to run the demo selects this configuration. "
            "Do not call prompt_input_mode, prompt_data_provenance, or "
            "prompt_fixed_choice to ask input mode, data source, analysis "
            "goal, or recommendation preference again."
            + (
                " Assay is on the objective; do not ask it again."
                if declared_assay["assay_status"] == "confirmed"
                else " Objective has no assay. Ask the user. ATAC-seq was not assumed."
            )
        ),
        "instruction_zh": (
            "When the user asks to run the demo, use the same entry as the main workflow: plan_request(scenario=<scenario>). "
            "The plan reads the recorded configuration and package status. Do not call list_demo_packages on its own before plan_request."
            + assay_line
            + genome_line
            + (
                " When the user has not named them, ask for "
                + ", ".join(
                    (["assay"] if declared_assay["assay_status"] != "confirmed" else [])
                    + (["genome"] if declared["genome_status"] != "confirmed" else [])
                    + ["scenario (bulk, scatac, or bmmc)", "method category (motif-agnostic or motif-informed)"]
                )
                + "."
            )
            + " After the plan returns, call recommend_caller with plan.demo.recommend_caller. "
            "Pass n_reads, n_fragments, and n_barcodes unchanged. "
            "Core time and peak memory are the estimates for this library. "
            "Return to the same plan_request with suggested_caller. "
            "If packages are missing, download them first with prepare_demo and confirm_download=True. "
            "That download does not confirm the plan. A full install waits for plan_request(confirm=True). "
            "The scatac and bmmc defaults are aggregation inputs already in the package: "
            "scatac uses library and barcodes.txt and has no cell-type table; "
            "bmmc uses by-celltype, barcode_map.tsv, cell_class.tsv, and Ery, Mono, and HSC. "
            "Pass those paths to run_scatac_pseudobulk. Do not ask the aggregation again and do not switch it to merge-all. "
            "Calling uses the chr19 genome and jaspar2026_mini.meme in the reference, not the full site database. "
            "The submit mode and work directory are not in this configuration. Ask when execution.decided is false. Do not write local. "
            "Do not ask the user to name a script."
        ),
        "shared": {
            **shared_plan,
            "analysis_goal": "footprint_motif",
            "recommendation_preference": preference,
            "compute": str(objective.get("compute") or "cpu"),
            "gpu_available": bool(objective.get("gpu_available")),
            "region": str(objective.get("region") or "chr19:0-58617616"),
            "reference": demo_reference_defaults(),
            "excluded": [
                "footprint_evaluate",
                "gwas_ldsc",
                "gwas_gchromvar",
                "gwas_full",
            ],
        },
        "open_choices": ["scenario", "method_category"],
        "method_category_note": (
            "motif-agnostic and motif-informed are method categories, "
            "not motif families. Pass the chosen id as recommend_caller strategy."
        ),
        "motif_strategies": [
            {
                "id": "motif-agnostic",
                "label_zh": "motif-agnostic",
                "recorded_caller": "DNase2TF",
            },
            {
                "id": "motif-informed",
                "label_zh": "motif-informed",
                "recorded_caller": "TOBIAS",
            },
        ],
        "caller_rule": (
            "Pass recommendation_preference as recommend_caller goal. "
            "Use suggested_caller. The recorded_caller values are the published "
            "leaders for this demo; bulk stops when the live recommendation differs, "
            "and a single-cell scenario uses the live recommendation."
        ),
        "scenarios": {
            "bulk": {
                "label_zh": "Bulk GM12878 ATAC-seq, chr19",
                "assay": declared_assay["assay"],
                "assay_status": declared_assay["assay_status"],
                "cell_line": str(objective.get("cell_line") or "GM12878"),
                "pre_shifted": str(objective.get("pre_shifted") or "0"),
                "max_motifs": len(_FIMO_TFS),
                "motifs": list(DEMO_TF_NAMES),
                "peaks_source": "supply",
                "reference": demo_reference_defaults(),
                "packages": list(SCENARIO_PACKAGES["bulk"]),
                "inputs": inputs("data", "*.bam", "*.narrowPeak"),
                "plan_request": shared_plan,
                "compute": (
                    demo_compute("bulk", root, status=status)
                    if declared_assay["assay"]
                    else {
                        "assay_status": "unresolved",
                        "ask": "objective.assay is required. ATAC-seq was not assumed.",
                    }
                ),
                "recommend_caller": {
                    **(
                        {"assay": declared_assay["assay"]}
                        if declared_assay["assay"]
                        else {}
                    ),
                    "goal": preference,
                    "compute": str(objective.get("compute") or "cpu"),
                    "gpu_available": False,
                    "cell_line": str(objective.get("cell_line") or "GM12878"),
                },
            },
            "scatac": {
                "label_zh": "GM12878 scATAC-seq, chr19, one library pseudo-bulk",
                "assay": "scATAC",
                "cell_line": "GM12878",
                "pre_shifted": "4/-5",
                "peaks_source": "macs2",
                "max_motifs": len(_FIMO_TFS),
                "motifs": list(DEMO_TF_NAMES),
                "reference": demo_reference_defaults(),
                "packages": list(SCENARIO_PACKAGES["scatac"]),
                "defaults": scenario_defaults("scatac", root),
                "inputs": inputs("data/scatac", "*.txt", "*.tsv", "*.tsv.gz"),
                "plan_request": {**shared_plan, "assay": "scATAC"},
                "compute": demo_compute("scatac", root, status=status),
                "recommend_caller": {
                    "assay": "scATAC",
                    "goal": preference,
                    "compute": "cpu",
                    "gpu_available": False,
                    "cell_line": "GM12878",
                    **_published_library(root, "scatac"),
                },
            },
            "bmmc": {
                "label_zh": "BMMC scATAC-seq, chr19, cell types Ery, Mono, and HSC",
                "assay": "scATAC",
                "cell_line": "",
                "cell_types": ["Ery", "Mono", "HSC"],
                "pre_shifted": "4/-5",
                "peaks_source": "macs2",
                "max_motifs": len(_FIMO_TFS),
                "motifs": list(DEMO_TF_NAMES),
                "reference": demo_reference_defaults(),
                "packages": list(SCENARIO_PACKAGES["bmmc"]),
                "defaults": scenario_defaults("bmmc", root),
                "inputs": inputs("data/bmmc", "*.tsv", "*.tsv.gz"),
                "plan_request": {**shared_plan, "assay": "scATAC"},
                "compute": demo_compute("bmmc", root, status=status),
                "recommend_caller": {
                    "assay": "scATAC",
                    "goal": preference,
                    "compute": "cpu",
                    "gpu_available": False,
                    **_published_library(root, "bmmc"),
                },
            },
        },
    }


def load_plan_demo(scenario: str, demo_root: Path | None = None) -> dict[str, Any]:
    """Read one published demo for ``plan_request``. Does not install packages."""
    name = str(scenario or "").strip()
    if name not in SCENARIO_NAMES:
        raise DemoPackageError(
            f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIO_NAMES)}"
        )
    root = resolve_demo_root(demo_root)
    status = package_status(root)
    compute = remember_demo_scenario(name, demo_root=root, status=status)
    cfg = demo_configuration(root, status=status, only=name)
    if name == "singlecell":
        preference = str(cfg["shared"]["recommendation_preference"])
        block = {
            "assay": "scATAC",
            "cell_line": "",
            "packages": list(SCENARIO_PACKAGES["singlecell"]),
            "plan_request": {
                "input_mode": "call_with_registry",
                "data_source": "user_paths",
                "genome": cfg["shared"]["genome"],
                "goal": "footprint_motif",
                "assay": "scATAC",
            },
            "defaults": {
                "scatac": scenario_defaults("scatac", root),
                "bmmc": scenario_defaults("bmmc", root),
            },
            "recommend_caller": {
                "assay": "scATAC",
                "goal": preference,
                "compute": "cpu",
                "gpu_available": False,
            },
        }
    else:
        block = cfg["scenarios"][name]
    wanted = {str(package) for package in (compute.get("packages") or [])}
    packages = [row for row in status["packages"] if row["package"] in wanted]
    published = {
        key: value
        for key, value in block.items()
        if key not in {"inputs", "compute"}
    }
    return {
        "scenario": name,
        "packages": packages,
        "configuration": {
            "shared": cfg["shared"],
            "scenario": published,
            "open_choices": ["method_category"],
            "method_category_note": cfg["method_category_note"],
        },
        "recommend_caller": _recommend_caller_counts(block["recommend_caller"], compute),
        "compute": compute,
        "defaults": block.get("defaults"),
    }
