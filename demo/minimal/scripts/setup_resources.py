#!/usr/bin/env python3
"""Install the demo Mini Reference and example datasets, and check the host.

Caller images and caller-specific references are not installed here. The run
asks recommend_caller and then executes that plan's setup steps.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
AGENT = REPO / "mcp-footprinting-agent"


def host_demo_state() -> Path:
    """Downloads and unpacked demo trees. Not the checkout."""
    raw = os.environ.get("YETI_HOST_STATE_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".cache" / "yeti-mcp"
    state = (base / "demo").resolve()
    checkout = REPO.resolve()
    if state == checkout or checkout in state.parents:
        raise SystemExit("demo state must stay outside the YETI-MCP checkout")
    return state
MIN_MEM_BYTES = 16 * 1024 ** 3
MIN_DISK_BYTES = 25 * 1024 ** 3
MIN_CPUS = 4


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_manifest(*, require_resources: bool) -> dict:
    path = ROOT / "resources" / "manifest.yaml"
    if not path.is_file():
        if require_resources:
            fail(f"missing {path}. The developer builder has not produced a manifest.")
        return {}
    loaded = yaml.safe_load(path.read_text()) or {}
    if require_resources and not loaded.get("resources"):
        fail("demo manifest has no resources list")
    return loaded


def memory_bytes() -> int:
    if Path("/proc/meminfo").is_file():
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) * 1024
        return total  # type: ignore[name-defined]
    try:
        return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
    except (OSError, subprocess.CalledProcessError):
        return 0


def find_apptainer() -> str:
    found = shutil.which("apptainer")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "apptainer"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    fail(
        "Apptainer was not found on PATH or at ~/.local/bin/apptainer. "
        "Install Apptainer first. This demo does not install it."
    )
    return ""


def check_environment() -> dict:
    system = platform.system()
    machine = platform.machine()
    if system != "Linux":
        fail(f"this demo runs on Linux. This host is {system}.")
    if machine not in {"x86_64", "amd64"}:
        fail(
            f"pinned images are linux/amd64. This host is {machine}. "
            "The setup does not emulate another architecture."
        )
    apptainer = find_apptainer()
    version = subprocess.check_output([apptainer, "--version"], text=True).strip()
    cpus = os.cpu_count() or 0
    mem = memory_bytes()
    disk = shutil.disk_usage(ROOT).free
    if cpus < MIN_CPUS:
        fail(f"need at least {MIN_CPUS} CPUs, found {cpus}")
    if mem and mem < MIN_MEM_BYTES:
        fail(f"need at least 16 GiB of memory, found {mem / 1024 ** 3:.1f} GiB")
    if disk < MIN_DISK_BYTES:
        fail(f"need at least 25 GiB free under {ROOT}, found {disk / 1024 ** 3:.1f} GiB")
    print(f"host {system} {machine}, {cpus} CPUs, {mem / 1024 ** 3:.1f} GiB RAM, {disk / 1024 ** 3:.1f} GiB free")
    print(f"apptainer {version} ({apptainer})")
    return {
        "system": system,
        "machine": machine,
        "cpus": cpus,
        "memory_bytes": mem,
        "disk_free_bytes": disk,
        "apptainer": version,
        "apptainer_path": apptainer,
    }


def response_is_html(path: Path) -> bool:
    """True when a download is an HTML page rather than the expected archive."""
    with path.open("rb") as handle:
        prefix = handle.read(512).lstrip().lower()
    return prefix.startswith(b"<") or b"<!doctype html" in prefix or b"<html" in prefix


def reject_html_payload(path: Path, source: str) -> None:
    if not path.is_file() or not response_is_html(path):
        return
    path.unlink()
    fail(
        f"{source} returned an HTML login page, not an archive. "
        "The response was discarded and nothing was extracted."
    )


def local_archive_override() -> bool:
    return os.environ.get("YETI_DEMO_ALLOW_LOCAL_ARCHIVE") == "1"


def safe_extract(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(archive, "r:*") as tar:
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if target != root and root not in target.parents:
                fail(f"unsafe archive member: {member.name}")
            if member.issym() or member.islnk():
                fail(f"archive member is a link: {member.name}")
        tar.extractall(root)


def download_or_reuse(resource: dict, cache: Path) -> tuple[Path, bool, float]:
    sys.path.insert(0, str(AGENT))
    from mcp_footprint.mcp_resources import install_resource, load_resource_manifest

    # load_resource_manifest wants the whole file. Filter to this one row so a
    # failure in one resource does not hide the other, and so image rows are
    # not parsed as downloadable resources.
    wrapper = host_demo_state() / "logs" / f"{resource['name']}.manifest.yaml"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(yaml.safe_dump({"resources": [resource]}))
    # A login page can arrive as HTTP 200. Reject it before any extraction.
    # The local dist/ copy is not a substitute for that URL.
    socket.setdefaulttimeout(45)
    started = time.perf_counter()
    partial = (cache / resource["destination"]).with_name(resource["filename"] + ".partial")
    print(f"downloading {resource['name']} {resource['version']} from {resource['source']}")
    try:
        manifest = load_resource_manifest(wrapper)
        result = install_resource(manifest[0], cache)
    except Exception as exc:
        print(f"URL download failed for {resource['name']}: {exc}")
        reject_html_payload(partial, resource["source"])
        if not local_archive_override():
            fail(
                f"could not download {resource['source']}. "
                "Refusing to substitute the checked-out dist file. "
                "Set YETI_DEMO_ALLOW_LOCAL_ARCHIVE=1 only for a developer diagnostic."
            )
        local = ROOT / "dist" / resource["filename"]
        if not local.is_file():
            fail(f"local diagnostic archive is absent: {local}")
        digest = sha256_file(local)
        if digest != str(resource["sha256"]).lower():
            fail(f"{local} sha256 {digest} does not match the manifest")
        dest = cache / resource["destination"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and response_is_html(dest):
            dest.unlink()
        if not dest.exists() or sha256_file(dest) != digest:
            shutil.copyfile(local, dest)
        print(
            "WARNING: used the checked-out archive because "
            "YETI_DEMO_ALLOW_LOCAL_ARCHIVE=1. This is not an anonymous download."
        )
        return dest, True, time.perf_counter() - started
    downloaded = Path(result.path)
    reject_html_payload(downloaded, resource["source"])
    print(f"downloaded {resource['name']} ({downloaded.stat().st_size} bytes)")
    return downloaded, result.reused, time.perf_counter() - started


def validate_tree(archive_root: Path, kind: str) -> dict:
    manifest_path = archive_root / "manifest.json"
    if not manifest_path.is_file():
        fail(f"{archive_root} has no manifest.json")
    manifest = json.loads(manifest_path.read_text())
    for item in manifest.get("files") or []:
        path = archive_root / str(item["path"])
        if not path.is_file():
            fail(f"missing packaged file {path}")
        digest = sha256_file(path)
        if digest != item["sha256"]:
            fail(f"checksum mismatch for {path}")
    if kind == "reference":
        fasta = archive_root / "genome.fa"
        fai = archive_root / "genome.fa.fai"
        sizes = archive_root / "genome.sizes"
        if not fasta.is_file() or not fai.is_file() or not sizes.is_file():
            fail("Mini Reference is missing genome.fa, genome.fa.fai, or genome.sizes")
        if manifest.get("sequence_coverage") == "window_with_n_padding":
            if "N padding" not in json.dumps(manifest):
                fail("Mini Reference manifest does not describe the N-padded coordinates")
        elif manifest.get("sequence_coverage") == "complete_chromosome":
            region = (manifest.get("regions") or [{}])[0]
            if region.get("start_0based") != 0 or region.get("end_0based") != region.get("length"):
                fail("complete-chromosome reference does not cover the full chromosome")
            if "N padding" in str(region.get("outside_region")):
                fail("complete-chromosome reference still describes N padding")
        else:
            fail("Mini Reference manifest has no sequence_coverage")
        region = (manifest.get("regions") or [{}])[0]
        if region.get("chrom") != "chr19":
            fail("Mini Reference chromosome is not chr19")
    if kind == "dataset":
        bams = list(archive_root.glob("*.bam"))
        if len(bams) != 1:
            fail(f"expected one BAM in the dataset, found {len(bams)}")
        bam = bams[0]
        # BAM is BGZF. The BAM\x01 magic is the first uncompressed bytes.
        with gzip.open(bam, "rb") as handle:
            magic = handle.read(4)
        if magic != b"BAM\x01":
            fail(f"{bam} is not a BAM")
        index = Path(str(bam) + ".bai")
        if not index.is_file():
            fail(f"missing BAM index {index}")
        with index.open("rb") as handle:
            index_magic = handle.read(4)
        if index_magic != b"BAI\x01":
            fail(f"{index} is not a BAM index")
        peaks = list(archive_root.glob("*.narrowPeak"))
        if not peaks:
            fail("dataset has no narrowPeak file")
        with peaks[0].open() as handle:
            first = handle.readline().split("\t")
        if len(first) < 3 or first[0] != "chr19":
            fail("example peaks do not start on chr19")
    return manifest



def place_tree(archive: Path, destination: Path, top_name: str) -> Path:
    if destination.exists():
        shutil.rmtree(destination)
    staging = host_demo_state() / "logs" / f"extract-{top_name}"
    if staging.exists():
        shutil.rmtree(staging)
    safe_extract(archive, staging)
    extracted = staging / top_name
    if not extracted.is_dir():
        fail(f"{archive} does not contain {top_name}/")
    shutil.move(str(extracted), str(destination))
    shutil.rmtree(staging, ignore_errors=True)
    return destination


def merge_tree(archive: Path, destination: Path, top_name: str) -> Path:
    """Unpack one archive member tree into an existing directory without removing siblings."""
    destination.mkdir(parents=True, exist_ok=True)
    staging = host_demo_state() / "logs" / f"extract-{top_name}"
    if staging.exists():
        shutil.rmtree(staging)
    safe_extract(archive, staging)
    extracted = staging / top_name
    if not extracted.is_dir():
        fail(f"{archive} does not contain {top_name}/")
    for child in extracted.iterdir():
        target = destination / child.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(child), str(target))
    shutil.rmtree(staging, ignore_errors=True)
    return destination


def already_valid(destination: Path, kind: str, expected_version: str) -> bool:
    manifest_path = destination / "manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        current = json.loads(manifest_path.read_text())
    except json.JSONDecodeError:
        return False
    version_key = "mini_reference_version" if kind == "reference" else "dataset_version"
    if current.get(version_key) != expected_version:
        return False
    try:
        validate_tree(destination, kind)
    except SystemExit:
        return False
    return True


def singlecell_ready(resource: dict) -> bool:
    destination = ROOT / str(resource["extract_to"])
    if resource["name"] == "fimo_chr19":
        return all(
            (destination / name / accession / "fimo.tsv").is_file()
            for name, accession in (
                ("CTCF", "MA0139.2"),
                ("CEBPB", "MA0466.4"),
                ("BCL11A", "MA2324.1"),
            )
        )
    return (destination / "manifest.json").is_file()


def _record_demo_stage(summary: dict, result: dict) -> None:
    name = str(result.get("package") or "")
    summary["stages"][name] = {
        key: result[key]
        for key in (
            "reused",
            "anonymous_download",
            "seconds",
            "bytes",
            "sha256",
            "source",
            "route",
            "note",
            "download_seconds",
            "download_eta_seconds",
            "transfer_seconds",
            "transfer_eta_seconds",
        )
        if key in result
    }
    if result.get("note"):
        print(result["note"])
    elif result.get("reused"):
        print(f"{name} already present, not downloading again")
    else:
        print(f"{name} ready ({result.get('bytes')} bytes, {result.get('seconds')}s)")


def install_mini_reference(manifest: dict, cache: Path, summary: dict) -> None:
    del cache
    sys.path.insert(0, str(AGENT))
    from mcp_footprint.demo_packages import install_demo_package

    result = install_demo_package("mini_reference", demo_root=ROOT)
    if not result.get("ok"):
        fail(str(result.get("error") or "mini_reference install failed"))
    _record_demo_stage(summary, result)


def install_example_dataset(manifest: dict, cache: Path, summary: dict) -> None:
    """Bulk GM12878 ATAC only. Does not remove data/scatac or data/bmmc."""
    del manifest, cache
    sys.path.insert(0, str(AGENT))
    from mcp_footprint.demo_packages import install_demo_package

    result = install_demo_package("bulk", demo_root=ROOT)
    if not result.get("ok"):
        fail(str(result.get("error") or "bulk install failed"))
    _record_demo_stage(summary, result)


def install_singlecell_resources(
    manifest: dict,
    cache: Path,
    summary: dict,
    names: set[str] | None = None,
) -> None:
    del manifest, cache
    sys.path.insert(0, str(AGENT))
    from mcp_footprint.demo_packages import install_demo_package

    wanted = names or {"scatac", "bmmc", "fimo_chr19"}
    for name in ("scatac", "bmmc", "fimo_chr19"):
        if name not in wanted:
            continue
        result = install_demo_package(name, demo_root=ROOT)
        if not result.get("ok"):
            fail(str(result.get("error") or f"{name} install failed"))
        _record_demo_stage(summary, result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=("all", "archives"), default="all")
    args = parser.parse_args()
    started = time.perf_counter()
    env_started = time.perf_counter()
    host = check_environment()
    env_seconds = time.perf_counter() - env_started
    manifest = load_manifest(require_resources=True)
    summary: dict = {"host": host, "stages": {}}
    summary["caller_images"] = "planned_setup"
    if args.only in {"all", "archives"}:
        sys.path.insert(0, str(AGENT))
        cache = host_demo_state() / "download-cache"
        cache.mkdir(parents=True, exist_ok=True)
        install_mini_reference(manifest, cache, summary)
    summary["stages"]["environment_seconds"] = round(env_seconds, 3)
    summary["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    summary["ok"] = True
    state_logs = host_demo_state() / "logs"
    state_logs.mkdir(parents=True, exist_ok=True)
    (state_logs / "setup_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"setup finished in {summary['elapsed_seconds']:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
