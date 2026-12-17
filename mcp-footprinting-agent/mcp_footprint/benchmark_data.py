"""Resolve benchmark datasets to files on the *execution host*, fetching when asked.

The published comparison was run on four ENCODE libraries. Reproducing a number
that sits on the same axis means using those same files — a different alignment
of the same experiment is not the same input, and an AUPRC computed on it is not
comparable however carefully it was computed.

Each dataset therefore carries an accession and ENCODE's permanent download URL,
plus a `local` path that is only an optimisation for machines that already hold
the file. Existence checks, downloads, checksums, and peak decompression run on
the execution host. SSH mode sends them through the selected executor. Local
mode uses this machine. If the executor download fails, this machine
probes the same URL and transfers the file only when that probe succeeds.

Profiles:
  * main — ENCODE bulk libraries with ChIP GT (published AUPRC axis)
  * scbenchmark — BMMC pe_bulk cell types (GWAS / LDSC / g-chromVAR; no ChIP)
  * naked — SRA naked-DNA controls scored against main-profile K562 ChIP

The ground truth is the part that cannot be fetched: the ChIP BEDs, the FIMO tree
and the TF list are derived products, not ENCODE downloads. Where they are absent
this module says so plainly, because the failure mode otherwise is a run that
completes and reports scores against a different truth set.
"""

from __future__ import annotations

import gzip
import hashlib
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .download_catalog import catalog_md5, catalog_sha256
from .fs_owner import execution_mode
from .profiles import (
    dataset_profile,
    list_profile_dataset_names,
    naked_chip_key,
    synthesize_naked_spec,
    synthesize_scbenchmark_spec,
)

ExistsFn = Callable[[str], bool]

# Extra inputs resolved like bam/peaks (stored on ``Resolved.extra``).
EXTRA_INPUT_KEYS: tuple[str, ...] = (
    "fragments",
    "barcodes",
    "fastq_r1",
    "fastq_r2",
)


def _local_exists(path: str) -> bool:
    return bool(path) and Path(path).exists()


@dataclass
class Resolved:
    name: str
    assay: str
    sample: str
    profile: str = "main"
    bam: str = ""
    peaks: str = ""
    chip_bed: str = ""
    missing: list[str] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        if self.missing:
            return False
        prof = (self.profile or "main").lower()
        if prof == "scatac":
            return bool(self.extra.get("fragments") and self.peaks)
        if prof == "deaminase":
            has_reads = bool(
                self.bam
                or (self.extra.get("fastq_r1") and self.extra.get("fastq_r2"))
            )
            return has_reads
        if prof == "scbenchmark":
            if self.extra.get("fragments") and not self.bam:
                return True
            return bool(self.bam and self.peaks)
        if prof == "naked":
            return bool(self.bam and self.peaks)
        return bool(self.bam and self.peaks)

    def as_dict(self) -> dict[str, Any]:
        d = {"dataset": self.name, "assay": self.assay, "sample": self.sample,
             "profile": self.profile,
             "bam": self.bam, "peaks": self.peaks, "chip_bed": self.chip_bed,
             "missing": self.missing, "fetched": self.fetched, "notes": self.notes,
             "warnings": self.warnings,
             "ready": self.ok}
        if self.extra:
            d.update(self.extra)
        return d


def _fetch_options(cfg, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw = getattr(cfg, "benchmark_fetch", None) or {}
    if not isinstance(raw, dict):
        raw = {}
    opts = {
        "verify_md5": bool(raw.get("verify_md5", True)),
        "decompress_peaks": bool(raw.get("decompress_peaks", True)),
    }
    if overrides:
        for key in ("verify_md5", "decompress_peaks"):
            if key in overrides and overrides[key] is not None:
                opts[key] = bool(overrides[key])
    return opts


def _cache_basename(acc: str, url: str) -> str:
    """Filename under ``benchmark_data_dir`` (must match ENCODE/SRA basename)."""
    fname = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    acc_base = acc.rsplit("/", 1)[-1] if acc else ""
    if acc_base.endswith(("_R1", "_R2")) and not acc_base.endswith(".gz"):
        return f"{acc_base}.fastq.gz"
    if fname and acc_base and (fname == acc_base or acc_base.endswith(fname)):
        return acc_base if len(acc_base) >= len(fname) else fname
    if acc_base and "." in acc_base and (
        acc_base.endswith(".gz")
        or acc_base.endswith(".bed")
        or ".tsv" in acc_base
        or ".fastq" in acc_base
    ):
        return acc_base
    if fname.endswith(".bed.gz"):
        return f"{acc_base}.bed.gz" if acc_base else fname
    if fname.endswith(".fastq.gz"):
        return fname if acc_base and acc_base in fname else (
            f"{acc_base}.fastq.gz" if acc_base else fname
        )
    suf = Path(fname).suffix if fname else ".dat"
    if acc_base and suf and acc_base.endswith(suf):
        return acc_base
    return f"{acc_base}{suf}" if acc_base else (fname or "download.dat")


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _sidecar_checksums(path: Path) -> dict[str, str]:
    """Checksums already recorded beside ``path`` as ``<path>.md5`` / ``.sha256``."""
    out: dict[str, str] = {}
    for algo in ("md5", "sha256"):
        sidecar = path.with_name(path.name + f".{algo}")
        if not sidecar.is_file():
            continue
        parts = sidecar.read_text(errors="replace").split()
        if parts:
            out[algo] = parts[0].strip().lower()
    return out


def _record_local_checksums(path: Path, *, record: bool = True) -> dict[str, str]:
    """md5+sha256 of a local file; writes sidecars when ``record`` (never overwriting)."""
    sums = {"md5": _file_md5(path), "sha256": _file_sha256(path)}
    if record:
        from .runtime_guard import checkpoint_execution, note_completed
        for algo, value in sums.items():
            sidecar = path.with_name(path.name + f".{algo}")
            if not sidecar.is_file():
                checkpoint_execution("benchmark_checksum")
                sidecar.write_text(f"{value}  {path.name}\n")
                note_completed({
                    "action": "benchmark_checksum",
                    "command": str(sidecar),
                    "ok": True,
                })
    return sums


def _expected_md5(spec: dict[str, Any]) -> str:
    declared = str(spec.get("md5") or spec.get("checksum") or "").strip().lower()
    if declared:
        return declared
    return catalog_md5(spec.get("url"))


def _expected_sha256(spec: dict[str, Any]) -> str:
    declared = str(spec.get("sha256") or "").strip().lower()
    if declared:
        return declared
    return catalog_sha256(spec.get("url"))


def _checksum_warning(spec: Any) -> str:
    """Warn when a downloadable entry declares no md5/sha256 to verify against."""
    if not isinstance(spec, dict):
        return ""
    if _expected_md5(spec) or _expected_sha256(spec):
        return ""
    label = spec.get("accession") or spec.get("url")
    if not label:
        return ""
    return (
        f"no md5/sha256 declared for {label}; verified by size only where "
        "expected_bytes is set"
    )


def _expected_bytes(spec: dict[str, Any]) -> int | None:
    raw = spec.get("expected_bytes") or spec.get("size_bytes") or spec.get("bytes")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _verify_file_integrity(
    path: Path, spec: dict[str, Any], *, cfg, fetch_opts: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    if not path.is_file():
        return False, f"missing file for integrity check: {path}"
    expected_size = _expected_bytes(spec)
    if expected_size is not None:
        actual_size = path.stat().st_size
        if actual_size != expected_size:
            return False, (
                f"size mismatch for {path.name}: expected {expected_size} bytes, "
                f"got {actual_size}"
            )
    if not _fetch_options(cfg, fetch_opts)["verify_md5"]:
        return True, ""
    expected = _expected_md5(spec)
    if expected and len(expected) == 32:
        actual = _file_md5(path)
        if actual != expected:
            return False, (
                f"md5 mismatch for {path.name}: expected {expected}, got {actual}"
            )
    expected_sha = _expected_sha256(spec)
    if expected_sha and len(expected_sha) == 64:
        actual_sha = _file_sha256(path)
        if actual_sha != expected_sha:
            return False, (
                f"sha256 mismatch for {path.name}: expected {expected_sha}, "
                f"got {actual_sha}"
            )
    return True, ""


def _verify_file_md5(
    path: Path, spec: dict[str, Any], *, cfg, fetch_opts: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    return _verify_file_integrity(path, spec, cfg=cfg, fetch_opts=fetch_opts)


def _decompress_peaks_bed_gz(
    gz_path: str, *, cfg, out: Resolved, fetch_opts: Mapping[str, Any] | None = None,
) -> str:
    """If enabled, return plain `.bed` path alongside a fetched `.bed.gz`."""
    if not gz_path.endswith(".bed.gz"):
        return gz_path
    if not _fetch_options(cfg, fetch_opts)["decompress_peaks"]:
        return gz_path
    src = Path(gz_path)
    dest = src.with_suffix("")  # .bed.gz -> .bed
    if dest.is_file() and dest.stat().st_size > 0:
        return str(dest)
    if not src.is_file():
        return gz_path
    from .runtime_guard import checkpoint_execution, note_completed
    checkpoint_execution("benchmark_decompress")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(src, "rb") as gz_in, dest.open("wb") as raw_out:
        shutil.copyfileobj(gz_in, raw_out)
    note_completed({
        "action": "benchmark_decompress",
        "command": str(dest),
        "ok": True,
    })
    out.fetched.append(f"peaks: decompressed {src.name} -> {dest.name}")
    return str(dest)


def _download(url: str, dest: Path, timeout: int = 3600) -> tuple[bool, str]:
    """Fetch to a temporary name and rename, so an interrupted download is never
    mistaken for a complete file on the next run."""
    from .execution_entry import auxiliary_process_block
    from .runtime_guard import checkpoint_execution, note_completed

    blocked = auxiliary_process_block("reference_fetch", source=url)
    if blocked:
        return False, blocked
    checkpoint_execution("benchmark_download")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tool = "curl" if shutil.which("curl") else ("wget" if shutil.which("wget") else "")
    if not tool:
        return False, "neither curl nor wget is available to fetch benchmark data"
    cmd = ([ "curl", "-fSL", "--retry", "3", "-o", str(tmp), url] if tool == "curl"
           else ["wget", "-q", "--tries=3", "-O", str(tmp), url])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        return False, f"timed out fetching {url}"
    if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return False, f"{tool} failed for {url}: {(r.stderr or '').strip()}"
    note_completed({"action": "benchmark_download", "command": str(tmp), "ok": True})
    checkpoint_execution("benchmark_download")
    tmp.rename(dest)
    note_completed({"action": "benchmark_download", "command": str(dest), "ok": True})
    return True, str(dest)


def _workflow_remote(cfg) -> bool:
    return execution_mode(cfg) == "ssh"


def _executor_id(executor) -> str:
    from .executor import remote_executor_id

    return remote_executor_id(getattr(executor, "cfg", None))


def _remote_stopped(detail: str) -> bool:
    """A probe or transfer failed. Do not continue on this machine."""
    text = detail.lower()
    return "no local" in text or "executor_id" in text


def execution_exists_map(cfg, executor, paths: list[str]) -> tuple[dict[str, bool], str]:
    """Exist checks for benchmark paths on the host that owns them.

    SSH mode uses the executor's probe. A transport failure is returned as text
    and does not become a local ``Path.exists`` result.
    """
    if not _workflow_remote(cfg):
        if executor is not None and callable(getattr(executor, "paths_exist", None)):
            return dict(executor.paths_exist(paths)), ""
        return {path: bool(path) and Path(path).exists() for path in paths}, ""
    eid = _executor_id(executor) if executor is not None else ""
    if not eid:
        return {}, (
            "SSH mode requires execution.executor_id to check benchmark paths. "
            "No local stat."
        )
    probed = executor.probe_paths(paths)
    details = [
        item.detail for item in probed.values() if getattr(item, "state", "") == "transport_error"
    ]
    if details:
        return {}, str(details[0])
    return {path: item.state == "present" for path, item in probed.items()}, ""


def _download_remote(
    executor, url: str, dest: str, timeout: int = 3600, *,
    nbytes: int = 0, sha256: str = "", md5: str = "",
) -> tuple[bool, str, str]:
    """Download on the executor, or via the controller when that host is blocked.

    Returns ``(ok, path_or_error, note)``. The note is set when the file was
    transferred from this machine.
    """
    from .download_route import DownloadRouteError, classify_failure, resolve_blocked_download

    eid = _executor_id(executor)
    if not eid:
        return False, (
            "SSH mode requires execution.executor_id before a benchmark download. "
            "No local download."
        ), ""
    from .demo_remote import resume_curl_shell
    from .net_proxy import system_proxy_shell

    parent = str(Path(dest).parent)
    part = dest + ".part"
    part_q = shlex.quote(part)
    url_q = shlex.quote(url)
    script = system_proxy_shell() + (
        f"mkdir -p {shlex.quote(parent)}\n"
        "if command -v curl >/dev/null 2>&1; then\n"
        f"{resume_curl_shell(part_q, url_q)}"
        "elif command -v wget >/dev/null 2>&1; then\n"
        "attempt=1\n"
        "while [ \"$attempt\" -le 8 ]; do\n"
        f"  if wget -q --tries=3 -c -O {part_q} {url_q}; then\n"
        "    break\n"
        "  fi\n"
        "  attempt=$((attempt+1))\n"
        "  sleep 5\n"
        "done\n"
        "test \"$attempt\" -le 8\n"
        "else\n"
        "echo 'neither curl nor wget is available on the selected executor' >&2\n"
        "exit 127\n"
        "fi\n"
        f"test -s {part_q} && mv -f {part_q} {shlex.quote(dest)}\n"
    )
    result = executor.run(script, timeout=timeout)
    if result.ok:
        return True, dest, ""
    detail = (result.stderr or result.stdout or "download failed").strip()
    kind = classify_failure(None, detail, detail)
    try:
        placed = resolve_blocked_download(
            kind=kind, url=url, dest=dest, host=executor,
            nbytes=nbytes, sha256=sha256, md5=md5, timeout=timeout,
        )
    except DownloadRouteError as exc:
        return False, (
            f"benchmark download failed on executor {eid}: {detail}. {exc} "
            "No local download."
        ), ""
    return True, dest, str(placed.get("note") or "")


def _verify_remote(
    executor, path: str, spec: dict[str, Any], *, cfg,
    fetch_opts: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    eid = _executor_id(executor)
    if not eid:
        return False, (
            "SSH mode requires execution.executor_id to verify a benchmark file. "
            "No local checksum."
        )
    sizes = executor.paths_byte_size([path]) or {}
    size = sizes.get(path)
    name = Path(path).name
    if size is None:
        return False, f"missing file for integrity check on executor {eid}: {path}"
    expected_size = _expected_bytes(spec)
    if expected_size is not None and int(size) != expected_size:
        return False, (
            f"size mismatch for {name} on executor {eid}: "
            f"expected {expected_size} bytes, got {size}"
        )
    if not _fetch_options(cfg, fetch_opts)["verify_md5"]:
        return True, ""
    expected = _expected_md5(spec)
    if expected and len(expected) == 32:
        actual = executor.file_md5(path)
        if not actual:
            return False, f"could not read md5 for {name} on executor {eid}. No local checksum."
        if actual != expected:
            return False, (
                f"md5 mismatch for {name} on executor {eid}: expected {expected}, got {actual}"
            )
    expected_sha = _expected_sha256(spec)
    if expected_sha and len(expected_sha) == 64:
        actual = executor.file_sha256(path)
        if not actual:
            return False, (
                f"could not read sha256 for {name} on executor {eid}. No local checksum."
            )
        if actual != expected_sha:
            return False, (
                f"sha256 mismatch for {name} on executor {eid}: "
                f"expected {expected_sha}, got {actual}"
            )
    return True, ""


def _decompress_remote(executor, gz_path: str, out: Resolved) -> str:
    eid = _executor_id(executor)
    if not eid:
        out.notes.append(
            "SSH mode requires execution.executor_id to decompress peaks. No local extract."
        )
        return ""
    dest = str(Path(gz_path).with_suffix(""))
    sizes = executor.paths_byte_size([dest]) or {}
    if sizes.get(dest):
        return dest
    partial = dest + ".partial"
    script = (
        f"gzip -dc {shlex.quote(gz_path)} > {shlex.quote(partial)} && "
        f"test -s {shlex.quote(partial)} && "
        f"mv -f {shlex.quote(partial)} {shlex.quote(dest)}"
    )
    result = executor.run(script, timeout=3600)
    if not result.ok:
        executor.run(f"rm -f {shlex.quote(partial)}", timeout=60)
        out.notes.append(
            f"peak decompress failed on executor {eid}: "
            f"{(result.stderr or 'gzip failed').strip()}. No local extract."
        )
        return ""
    out.fetched.append(f"peaks: decompressed {Path(gz_path).name} -> {Path(dest).name}")
    return dest


def _drop_cached(path: Path, *, remote: bool, executor) -> None:
    if remote and executor is not None:
        executor.run(f"rm -f {shlex.quote(str(path))}", timeout=60)
        return
    path.unlink(missing_ok=True)


def _resolve_file(spec: Any, data_dir: Path | None, *, fetch: bool,
                  label: str, out: Resolved, exists: ExistsFn, cfg,
                  fetch_opts: Mapping[str, Any] | None = None,
                  executor=None) -> str:
    """A dataset file is either a plain path or {accession,url,local,md5}."""
    if isinstance(spec, str):
        return spec if (spec and exists(spec)) else ""
    if not isinstance(spec, dict):
        return ""

    def _note_gap() -> None:
        warn = _checksum_warning(spec)
        if warn and warn not in out.warnings:
            out.warnings.append(warn)

    remote = _workflow_remote(cfg)

    def _present(path: str) -> bool:
        if exists(path):
            return True
        if remote:
            return False
        return Path(path).is_file()

    def _check(path: str) -> tuple[bool, str]:
        if remote:
            if executor is None:
                return False, (
                    "SSH mode requires the selected executor to verify a benchmark file. "
                    "No local checksum."
                )
            return _verify_remote(executor, path, spec, cfg=cfg, fetch_opts=fetch_opts)
        return _verify_file_md5(Path(path), spec, cfg=cfg, fetch_opts=fetch_opts)

    def _expand_peaks(path: str) -> str:
        if label != "peaks" or not path.endswith(".bed.gz"):
            return path
        if not _fetch_options(cfg, fetch_opts)["decompress_peaks"]:
            return path
        plain = str(Path(path).with_suffix(""))
        if exists(plain) or (not remote and Path(plain).is_file()):
            return plain
        if remote:
            if executor is None:
                out.notes.append(
                    "SSH mode requires the selected executor to decompress peaks. "
                    "No local extract."
                )
                return ""
            return _decompress_remote(executor, path, out)
        return _decompress_peaks_bed_gz(path, cfg=cfg, out=out, fetch_opts=fetch_opts)

    def _keep_or_refetch(path: str, *, unchanged: str) -> str | None:
        """Return a path, ``''`` to stop, or None to download on this same executor."""
        ok, err = _check(path)
        if ok:
            expanded = _expand_peaks(path)
            if label == "peaks" and path.endswith(".bed.gz") and not expanded:
                return ""
            _note_gap()
            return expanded
        out.notes.append(err)
        if not fetch or _remote_stopped(err):
            if not fetch and unchanged:
                out.missing.append(unchanged)
            return ""
        return None

    local = spec.get("local") or ""
    if local and _present(local):
        if isinstance(spec, dict):
            decided = _keep_or_refetch(local, unchanged="")
            if decided is not None:
                return decided
        else:
            _note_gap()
            return local

    acc, url = spec.get("accession") or "", spec.get("url") or ""
    if not acc and url:
        acc = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or label
    if data_dir and (acc or url):
        cached = data_dir / _cache_basename(acc, url or "")
        cached_s = str(cached)
        if _present(cached_s):
            decided = _keep_or_refetch(
                cached_s,
                unchanged=(
                    f"{label} ({cached.name}) failed checksum verification; "
                    "the cached file was left unchanged"
                ),
            )
            if decided is not None:
                return decided
        if fetch and url:
            note = ""
            if remote:
                ok, msg, note = _download_remote(
                    executor, url, cached_s,
                    nbytes=_expected_bytes(spec) or 0,
                    sha256=_expected_sha256(spec),
                    md5=_expected_md5(spec),
                )
            else:
                ok, msg = _download(url, cached)
            if note:
                out.notes.append(note)
            if ok:
                ok_md5, err = _check(cached_s)
                if not ok_md5:
                    if not _remote_stopped(err):
                        _drop_cached(cached, remote=remote, executor=executor)
                    out.notes.append(err)
                    return ""
                out.fetched.append(f"{label}: {acc} -> {cached}")
                path = _expand_peaks(cached_s)
                if not path:
                    return ""
                _note_gap()
                return path
            out.notes.append(msg)
            return ""

    if not fetch:
        # Keep the declared local path in notes so HPC agents can see the target.
        hint = f" (expected at {local})" if local else ""
        out.missing.append(
            f"{label} ({acc or 'no accession'}) not present on execution host{hint}; "
            f"call with fetch=True to download it" + (f" from {url}" if url else ""))
    elif not data_dir:
        out.missing.append(
            f"{label}: nothing to fetch into — set benchmark_data_dir in the config")
    else:
        out.missing.append(f"{label} ({acc}) could not be obtained")
    return ""


def _lookup_spec(cfg, name: str) -> dict[str, Any] | None:
    datasets = getattr(cfg, "benchmark_datasets", {}) or {}
    if name in datasets and isinstance(datasets[name], dict):
        return dict(datasets[name])
    syn = synthesize_scbenchmark_spec(cfg, name)
    if syn:
        return syn
    return synthesize_naked_spec(cfg, name)


def _cached_path_for_entry(entry: dict[str, Any], data_dir: Path | None) -> list[str]:
    paths: list[str] = []
    local = entry.get("local") or ""
    if local:
        paths.append(local)
    acc, url = entry.get("accession") or "", entry.get("url") or ""
    if not acc and url:
        acc = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    if data_dir and (acc or url):
        gz = data_dir / _cache_basename(acc, url or "")
        paths.append(str(gz))
        if str(gz).endswith(".bed.gz"):
            paths.append(str(gz.with_suffix("")))
    return paths


def _candidate_paths(spec: dict[str, Any], data_dir: Path | None) -> list[str]:
    """Paths that resolve_dataset may need to probe for one dataset."""
    paths: list[str] = []
    for key in ("bam", "bam_r2", "peaks", *EXTRA_INPUT_KEYS):
        entry = spec.get(key)
        if isinstance(entry, str) and entry:
            paths.append(entry)
        elif isinstance(entry, dict):
            paths.extend(_cached_path_for_entry(entry, data_dir))
    return paths


def resolve_dataset(cfg, name: str, *, fetch: bool = False,
                    exists: ExistsFn | Mapping[str, bool] | None = None,
                    fetch_opts: Mapping[str, Any] | None = None,
                    executor=None) -> Resolved:
    """Resolve one dataset.

    ``exists`` is either a callable ``path -> bool`` probed on the *execution*
    host, a precomputed ``{path: bool}`` map (from a batched probe), or ``None``
    (falls back to local ``Path.exists`` — only appropriate in unit tests / local
    mode where the MCP host *is* the exec host).

    SSH mode downloads, checks, and decompresses through ``executor``. Local
    mode keeps the local file operations even if an executor is passed.
    """
    from .fs_owner import bind_exists

    exists_fn = bind_exists(cfg, exists)

    spec = _lookup_spec(cfg, name)
    if not spec:
        datasets = getattr(cfg, "benchmark_datasets", {}) or {}
        known = list_profile_dataset_names(cfg)
        r = Resolved(name=name, assay="", sample="", profile="main")
        r.missing.append(
            f"unknown dataset '{name}'; known: "
            f"{', '.join(known) or ', '.join(sorted(datasets)) or 'none'}")
        return r

    data_dir = Path(cfg.benchmark_data_dir) if getattr(cfg, "benchmark_data_dir", "") else None
    profile = dataset_profile(spec)
    out = Resolved(
        name=name, assay=spec.get("assay", ""), sample=spec.get("sample", name),
        profile=profile)
    remote = _workflow_remote(cfg)
    if not remote:
        executor = None
    elif executor is not None and _executor_id(executor):
        out.extra["executor_id"] = _executor_id(executor)
    if spec.get("replicate"):
        out.extra["replicate"] = spec["replicate"]
    if spec.get("cell_type"):
        out.extra["cell_type"] = spec["cell_type"]

    out.bam = _resolve_file(spec.get("bam"), data_dir, fetch=fetch, label="bam",
                            out=out, exists=exists_fn, cfg=cfg, fetch_opts=fetch_opts,
                            executor=executor)
    out.peaks = _resolve_file(spec.get("peaks"), data_dir, fetch=fetch, label="peaks",
                              out=out, exists=exists_fn, cfg=cfg, fetch_opts=fetch_opts,
                              executor=executor)
    bam_r2 = _resolve_file(spec.get("bam_r2"), data_dir, fetch=fetch, label="bam_r2",
                           out=out, exists=exists_fn, cfg=cfg, fetch_opts=fetch_opts,
                           executor=executor)
    if bam_r2:
        out.extra["bam_r2"] = bam_r2
    for key in EXTRA_INPUT_KEYS:
        path = _resolve_file(
            spec.get(key), data_dir, fetch=fetch, label=key,
            out=out, exists=exists_fn, cfg=cfg, fetch_opts=fetch_opts,
            executor=executor,
        )
        if path:
            out.extra[key] = path
    if spec.get("source_portal"):
        out.extra["source_portal"] = spec.get("source_portal")
    if spec.get("obtain_note"):
        out.extra["obtain_note"] = spec.get("obtain_note")
    if spec.get("post_process"):
        out.extra["post_process"] = spec.get("post_process")

    # Ground truth: keyed by cell type into references.chip_bed, or a direct path.
    # scbenchmark has none; naked defaults to K562 when chip_bed omitted.
    key = spec.get("chip_bed")
    if key is None and profile == "naked":
        key = naked_chip_key(out.assay)
    elif key is None:
        key = ""
    chip_map = getattr(cfg, "chip_bed_map", {}) or {}
    cand = chip_map.get(key, key) if key else ""
    if cand and exists_fn(cand):
        out.chip_bed = cand
    elif cand:
        out.notes.append(
            f"ChIP ground truth for {key} is not present at {cand}. Callers will "
            f"still run and can be compared to each other, but AUPRC against the "
            f"published numbers needs this file — it is a derived product, not an "
            f"ENCODE download, so it cannot be fetched automatically yet.")
    elif profile == "scbenchmark":
        out.notes.append(
            "scbenchmark profile: no ChIP AUPRC; use run_gwas / LDSC / g-chromVAR.")
    return out


def collect_probe_paths(cfg, profile: str | None = None) -> list[str]:
    """Every path ``dataset_table`` / ground-truth probes may need on the exec host."""
    data_dir = Path(cfg.benchmark_data_dir) if getattr(cfg, "benchmark_data_dir", "") else None
    paths: list[str] = []
    for name in list_profile_dataset_names(cfg, profile):
        spec = _lookup_spec(cfg, name) or {}
        paths.extend(_candidate_paths(spec, data_dir))
        key = spec.get("chip_bed")
        if key is None and dataset_profile(spec) == "naked":
            key = naked_chip_key(spec.get("assay", ""))
        chip_map = getattr(cfg, "chip_bed_map", {}) or {}
        cand = chip_map.get(key, key) if key else ""
        if cand:
            paths.append(str(cand))
    # Always include the full chip map + FIMO/TF list so ground_truth_present is accurate.
    for p in (getattr(cfg, "chip_bed_map", {}) or {}).values():
        if p:
            paths.append(str(p))
    from .fimo_staging import canonical_fimo_root, sorted_cache_dir

    for extra in (
        getattr(cfg, "fimo_root", "") or "",
        canonical_fimo_root(cfg),
        getattr(cfg, "tf_list", "") or "",
    ):
        if extra:
            paths.append(str(extra))
            sc = sorted_cache_dir(str(extra))
            if sc:
                paths.append(sc)
    # de-dupe preserve order
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _download_urls_from_spec(spec: dict[str, Any]) -> dict[str, str]:
    urls: dict[str, str] = {}
    for key in ("bam", "bam_r2", "peaks", *EXTRA_INPUT_KEYS):
        entry = spec.get(key)
        if isinstance(entry, dict):
            url = str(entry.get("url") or "").strip()
            if url:
                urls[key] = url
    return urls


def dataset_table(cfg, profile: str | None = None, *,
                  exists: ExistsFn | Mapping[str, bool] | None = None) -> list[dict[str, Any]]:
    """Every dataset with what is present and what would have to be fetched."""
    rows = []
    for name in list_profile_dataset_names(cfg, profile):
        r = resolve_dataset(cfg, name, fetch=False, exists=exists)
        spec = _lookup_spec(cfg, name) or {}
        accs = {
            k: (v.get("accession") if isinstance(v, dict) else None)
            for k, v in spec.items()
            if k in ("bam", "bam_r2", "peaks", *EXTRA_INPUT_KEYS)
        }
        rows.append({
            **r.as_dict(),
            "accessions": accs,
            "download_urls": _download_urls_from_spec(spec),
        })
    return rows
