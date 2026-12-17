#!/usr/bin/env python3
"""Atomically download and safely unpack managed YETI-MCP reference assets."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def md5_digest(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def file_checksums(path: Path) -> dict[str, str]:
    """Both hashes in one pass over the file."""
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
            md5.update(block)
    return {"sha256": sha.hexdigest(), "md5": md5.hexdigest()}


def record_sidecars(
    path: Path, *, force: bool = False, sums: dict[str, str] | None = None,
) -> dict[str, str]:
    """Write ``<path>.md5`` / ``<path>.sha256`` beside a file; return the digests.

    Existing sidecars are kept unless ``force`` — the first record is the baseline
    later runs compare against, so a silent overwrite would defeat the comparison.
    Pass ``sums`` to reuse hashes that were just computed instead of re-reading.
    """
    sums = sums or file_checksums(path)
    for algo in ("md5", "sha256"):
        value = sums.get(algo)
        if not value:
            continue
        sidecar = path.with_name(path.name + f".{algo}")
        if force or not sidecar.is_file():
            sidecar.write_text(f"{value}  {path.name}\n")
    return sums


def recorded_sidecars(path: Path) -> dict[str, str]:
    """Checksums already recorded beside ``path`` (baseline for comparison)."""
    out: dict[str, str] = {}
    for algo in ("md5", "sha256"):
        sidecar = path.with_name(path.name + f".{algo}")
        if not sidecar.is_file():
            continue
        parts = sidecar.read_text(errors="replace").split()
        if parts:
            out[algo] = parts[0].strip().lower()
    return out


def _checksum_change(path: Path, recorded: dict[str, str], actual: dict[str, str]) -> str:
    """Message when a file no longer matches its recorded baseline, else ``""``."""
    changed = [
        algo for algo in ("md5", "sha256")
        if recorded.get(algo) and recorded[algo] != actual.get(algo)
    ]
    if not changed:
        return ""
    detail = ", ".join(f"{algo} {recorded[algo]} -> {actual[algo]}" for algo in changed)
    return f"{path.name} changed since it was recorded ({detail})"


def _install_extracted(extracted: Path, cache_dir: Path, *, force: bool) -> None:
    if force and cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    for child in extracted.iterdir():
        target = cache_dir / child.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(child), target)


def zenodo_download_url(url: str) -> str:
    """Append Zenodo access token for restricted records when configured."""
    if "zenodo.org/records/" not in url or "token=" in url:
        return url
    record_id = ""
    marker = "/records/"
    start = url.find(marker)
    if start >= 0:
        rest = url[start + len(marker):]
        record_id = rest.split("/", 1)[0]
    token = ""
    if record_id:
        token = os.environ.get(f"FOOTPRINT_ZENODO_TOKEN_{record_id}", "").strip()
    if not token:
        token = os.environ.get("FOOTPRINT_ZENODO_ACCESS_TOKEN", "").strip()
    if not token:
        return url
    join = "&" if "?" in url else "?"
    return f"{url}{join}token={token}"


def _write_download_progress(
    progress_file: Path | None,
    *,
    url: str,
    output: Path,
    status: str,
    pct: float | None,
    message: str,
    bytes_read: int = 0,
    total_bytes: int | None = None,
) -> None:
    if not progress_file:
        return
    progress_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "phase": "reference_download",
        "url": url,
        "output": str(output),
        "status": status,
        "pct": pct,
        "message": message,
        "bytes_read": bytes_read,
        "total_bytes": total_bytes,
        "updated_at": time.time(),
    }
    progress_file.write_text(json.dumps(payload, indent=2) + "\n")


def download(
    url: str,
    target: Path,
    attempts: int = 4,
    progress_file: Path | None = None,
) -> None:
    url = zenodo_download_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "YETI-MCP-reference-fetcher/1"})
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as source:
                total = source.length if hasattr(source, "length") else None
                if total is None:
                    total_hdr = source.headers.get("Content-Length")
                    if total_hdr and total_hdr.isdigit():
                        total = int(total_hdr)
                read = 0
                chunk = 1024 * 1024
                with target.open("wb") as sink:
                    while True:
                        block = source.read(chunk)
                        if not block:
                            break
                        sink.write(block)
                        read += len(block)
                        pct = None
                        if total and total > 0:
                            pct = min(99.0, 100.0 * read / total)
                        _write_download_progress(
                            progress_file,
                            url=url,
                            output=target,
                            status="in_progress",
                            pct=pct,
                            message=f"downloading ({read} bytes)",
                            bytes_read=read,
                            total_bytes=total,
                        )
            if target.stat().st_size == 0:
                raise RuntimeError("download returned an empty file")
            _write_download_progress(
                progress_file,
                url=url,
                output=target,
                status="done",
                pct=100.0,
                message="download complete",
                bytes_read=target.stat().st_size,
                total_bytes=target.stat().st_size,
            )
            return
        except Exception as exc:  # network failures vary across urllib backends
            last_error = exc
            target.unlink(missing_ok=True)
            _write_download_progress(
                progress_file,
                url=url,
                output=target,
                status="retry",
                pct=None,
                message=str(exc),
            )
            if attempt < attempts:
                time.sleep(attempt * 2)
    raise RuntimeError(f"download failed after {attempts} attempts: {last_error}")


def verify(path: Path, sha256: str = "", md5: str = "") -> dict[str, str]:
    """Hash a downloaded file and raise when a declared checksum does not match.

    When no checksum is declared the file is still hashed so callers can record
    what was fetched (md5 + sha256) for later re-verification.
    """
    actual = file_checksums(path)
    if sha256 and actual["sha256"].lower() != sha256.lower():
        raise RuntimeError(f"SHA-256 mismatch: expected {sha256}, got {actual['sha256']}")
    if md5 and actual["md5"].lower() != md5.lower():
        raise RuntimeError(f"MD5 mismatch: expected {md5}, got {actual['md5']}")
    return actual


def _declared_checksum(sha256: str, md5: str) -> bool:
    return bool((sha256 or "").strip() or (md5 or "").strip())


def _checksum_warning(url: str) -> str:
    return (
        f"no sha256/md5 declared for {url}; downloaded file was hashed and "
        "recorded, but not verified against a published checksum"
    )


def _recorded_source_matches(prior: dict, sha256: str, md5: str) -> bool:
    if sha256 and str(prior.get("sha256") or "").lower() != sha256.lower():
        return False
    if md5 and str(prior.get("md5") or "").lower() != md5.lower():
        return False
    return True


def _output_checksums_ok(output: Path, prior: dict) -> bool:
    """Re-verify a materialized file against the checksums recorded at download."""
    if not output.exists():
        return False
    expected = {
        "sha256": str(prior.get("output_sha256") or "").strip().lower(),
        "md5": str(prior.get("output_md5") or "").strip().lower(),
    }
    if not expected["sha256"] and not expected["md5"]:
        return True
    actual = file_checksums(output)
    if expected["sha256"] and actual["sha256"] != expected["sha256"]:
        return False
    if expected["md5"] and actual["md5"] != expected["md5"]:
        return False
    return True


def safe_tar(archive: Path, destination: Path) -> None:
    root = destination.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            resolved = (root / member.name).resolve()
            if resolved != root and root not in resolved.parents:
                raise RuntimeError(f"unsafe archive member: {member.name}")
        tf.extractall(root, filter="data")


def safe_zip(archive: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            resolved = (root / name).resolve()
            if resolved != root and root not in resolved.parents:
                raise RuntimeError(f"unsafe archive member: {name}")
        zf.extractall(root)


def fetch_file(
    url: str,
    output: Path,
    sha256: str,
    unpack: str,
    force: bool,
    progress_file: Path | None = None,
    md5: str = "",
    source_file: str | Path | None = None,
) -> dict:
    marker = output.with_name(output.name + ".source.json")
    declared = _declared_checksum(sha256, md5)
    if output.exists() and not force:
        if not declared:
            recorded = record_sidecars(output)
            return {"status": "present", "path": str(output),
                    "md5": recorded["md5"], "sha256": recorded["sha256"],
                    "checksum_warning": _checksum_warning(url)}
        try:
            metadata = json.loads(marker.read_text())
        except (OSError, ValueError):
            metadata = {}
        if (metadata.get("url") == url
                and _recorded_source_matches(metadata, sha256, md5)
                and _output_checksums_ok(output, metadata)):
            record_sidecars(output)
            return {"status": "present", "path": str(output), **metadata}
    output.parent.mkdir(parents=True, exist_ok=True)
    supplied = Path(source_file) if source_file else None
    with tempfile.TemporaryDirectory(prefix="yeti-reference-", dir=output.parent) as tmp:
        if supplied is not None:
            if not supplied.is_file():
                raise FileNotFoundError(f"local archive not found: {supplied}")
            archive = supplied
            actual = verify(archive, sha256, md5)
        else:
            archive = Path(tmp) / "download"
            download(url, archive, progress_file=progress_file)
            actual = verify(archive, sha256, md5)
        staged = Path(tmp) / output.name
        if unpack == "gzip":
            with gzip.open(archive, "rb") as source, staged.open("wb") as sink:
                shutil.copyfileobj(source, sink, length=1024 * 1024)
        elif unpack == "none":
            shutil.copyfile(archive, staged)
        else:
            raise ValueError(f"file asset unpack must be none or gzip, got {unpack}")
        os.replace(staged, output)
        materialized = file_checksums(output)
        marker.write_text(json.dumps({
            "url": url,
            "sha256": actual["sha256"],
            "md5": actual["md5"],
            "unpack": unpack,
            "output_sha256": materialized["sha256"],
            "output_md5": materialized["md5"],
        }, indent=2) + "\n")
    result = {"status": "downloaded", "path": str(output), "sha256": actual["sha256"],
              "md5": actual["md5"], "url": url}
    if not declared:
        result["checksum_warning"] = _checksum_warning(url)
    return result


def install_bundle(
    url: str,
    cache_dir: Path,
    sha256: str,
    force: bool,
    progress_file: Path | None = None,
    md5: str = "",
    source_archive: str | Path | None = None,
) -> dict:
    """Install a reference bundle into ``cache_dir``.

    ``source_archive`` points at a copy of the archive **already on the execution
    host**: it is verified (and its md5/sha256 recorded as sidecars), the network is
    not touched, and an already-populated ``cache_dir`` is adopted as-is.
    """
    declared = _declared_checksum(sha256, md5)
    marker = cache_dir / ".yeti-reference-bundle.json"
    src = Path(source_archive) if source_archive else None

    if src is not None:
        if not src.is_file():
            raise FileNotFoundError(f"local archive not found: {src}")
        prior = recorded_sidecars(src)
        actual = verify(src, sha256, md5)
        recorded = record_sidecars(src, sums=actual)
        source_ref = url or f"local:{src.name}"
        metadata = {
            "url": source_ref,
            "sha256": recorded["sha256"],
            "md5": recorded["md5"],
            "source": "local_archive",
            "source_path": str(src),
            "output_sha256": actual["sha256"],
            "output_md5": actual["md5"],
        }
        populated = cache_dir.is_dir() and any(cache_dir.iterdir())
        if populated and not force:
            # Files are already staged on the host: record provenance, do not re-extract.
            marker.write_text(json.dumps(metadata, indent=2) + "\n")
            result = {"status": "present_recorded", "path": str(cache_dir), **metadata}
        else:
            cache_dir.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="yeti-bundle-", dir=cache_dir.parent) as tmp:
                extracted = Path(tmp) / "extracted"
                extracted.mkdir()
                if zipfile.is_zipfile(src):
                    safe_zip(src, extracted)
                elif tarfile.is_tarfile(src):
                    safe_tar(src, extracted)
                else:
                    raise RuntimeError("reference bundle must be a tar archive or zip")
                _install_extracted(extracted, cache_dir, force=force)
            marker.write_text(json.dumps(metadata, indent=2) + "\n")
            result = {"status": "installed", "path": str(cache_dir), **metadata}
        change = _checksum_change(src, prior, recorded)
        if change:
            result["checksum_changed"] = change
        if not declared:
            result["checksum_warning"] = _checksum_warning(str(src))
        return result

    if marker.is_file() and not force:
        try:
            prior = json.loads(marker.read_text())
        except (OSError, ValueError):
            prior = {}
        if prior.get("url") == url and _recorded_source_matches(prior, sha256, md5):
            return {"status": "present", "path": str(cache_dir), **prior}
    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="yeti-bundle-", dir=cache_dir.parent) as tmp:
        archive = Path(tmp) / "bundle"
        extracted = Path(tmp) / "extracted"
        extracted.mkdir()
        download(url, archive, progress_file=progress_file)
        actual = verify(archive, sha256, md5)
        if zipfile.is_zipfile(archive):
            safe_zip(archive, extracted)
        elif tarfile.is_tarfile(archive):
            safe_tar(archive, extracted)
        else:
            raise RuntimeError("reference bundle must be a tar archive or zip")
        _install_extracted(extracted, cache_dir, force=force)
        metadata = {"url": url, "sha256": actual["sha256"], "md5": actual["md5"]}
        marker.write_text(json.dumps(metadata, indent=2) + "\n")
    result = {"status": "installed", "path": str(cache_dir), **metadata}
    if not declared:
        result["checksum_warning"] = _checksum_warning(url)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("fetch")
    one.add_argument("--url", required=True)
    one.add_argument("--output", type=Path, required=True)
    one.add_argument("--sha256", default="")
    one.add_argument("--md5", default="")
    one.add_argument("--unpack", choices=("none", "gzip"), default="none")
    one.add_argument("--force", action="store_true")
    one.add_argument("--progress-file", type=Path, default=None)
    one.add_argument("--source-file", type=Path, default=None)
    bundle = sub.add_parser("bundle")
    bundle.add_argument("--url", default="")
    bundle.add_argument("--cache-dir", type=Path, required=True)
    bundle.add_argument("--sha256", default="")
    bundle.add_argument("--md5", default="")
    bundle.add_argument("--source-archive", type=Path, default=None)
    bundle.add_argument("--force", action="store_true")
    bundle.add_argument("--progress-file", type=Path, default=None)
    rec = sub.add_parser("record")
    rec.add_argument("--path", type=Path, required=True)
    rec.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.command == "fetch":
        result = fetch_file(
            args.url, args.output, args.sha256, args.unpack, args.force,
            progress_file=args.progress_file, md5=args.md5,
            source_file=args.source_file,
        )
    elif args.command == "record":
        if not args.path.is_file():
            raise FileNotFoundError(f"not a file: {args.path}")
        prior = recorded_sidecars(args.path)
        sums = record_sidecars(args.path, force=args.force)
        result = {"status": "recorded", "path": str(args.path), **sums}
        change = _checksum_change(args.path, prior, sums)
        if change:
            result["checksum_changed"] = change
        result["sidecars"] = sorted(
            str(args.path.with_name(args.path.name + f".{algo}"))
            for algo in ("md5", "sha256")
        )
    else:
        result = install_bundle(
            args.url, args.cache_dir, args.sha256, args.force,
            progress_file=args.progress_file, md5=args.md5,
            source_archive=args.source_archive,
        )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
