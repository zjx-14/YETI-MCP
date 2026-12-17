"""Choose a direct download or a controller download plus transfer.

Demo packages and the main workflow share this decision. The execution host
tries the URL first. If that download fails, this machine probes the same URL.
A successful probe is downloaded here and transferred to the execution host.
If this machine cannot fetch it either, the executor failure stands. When the
blocked host is this process, an already recorded controller transfer is
accepted instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

RECEIPT_NAME = "download_route.json"
ROUTE_DIRECT = "direct"
ROUTE_RELAY = "controller_download_then_transfer"
_SAMPLE_BYTES = 1024 * 1024
_RELAYABLE = {
    "zenodo_network_block", "http_403", "dns", "timeout", "html_payload", "connect", "tls",
}


class DownloadRouteError(RuntimeError):
    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def classify_failure(status: int | None, body: str, error: str) -> str:
    text = f"{body or ''}\n{error or ''}".lower()
    if "unusual traffic" in text:
        return "zenodo_network_block"
    if (
        "could not resolve" in text
        or "name or service not known" in text
        or "nodename nor servname" in text
        or "temporary failure in name resolution" in text
    ):
        return "dns"
    if "certificate verify failed" in text or "certificate_verify_failed" in text:
        return "tls"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if (
        "no route to host" in text
        or "connection refused" in text
        or "network is unreachable" in text
        or "failed to connect" in text
    ):
        return "connect"
    coded = re.search(r"returned error:\s*(\d+)|http error\s*(\d+)", text)
    if coded and status is None:
        status = int(coded.group(1) or coded.group(2))
    if status == 403 or "403 forbidden" in text:
        return "http_403"
    if status == 404:
        return "http_404"
    stripped = (body or "").lstrip().lower()
    if stripped.startswith("<") or "<html" in stripped or "<!doctype html" in stripped:
        return "html_payload"
    if status in (200, 206):
        return "ok"
    if status is None:
        return "download_failed"
    return f"http_{status}"


def direct_ok(status: int | None, content_type: str, body: str) -> bool:
    if "html" in (content_type or "").lower():
        return False
    return classify_failure(status, body, "") == "ok"


def eta_seconds(total_bytes: int, sample_bytes: int, sample_seconds: float) -> float | None:
    if total_bytes <= 0 or sample_bytes <= 0 or sample_seconds <= 0:
        return None
    return total_bytes * sample_seconds / sample_bytes


def relayable(kind: str) -> bool:
    return kind in _RELAYABLE


def _ssl_context() -> ssl.SSLContext:
    """Trust store for downloads. certifi includes roots missing from the system bundle."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _curl_probe(url: str, timeout: float) -> dict[str, Any] | None:
    """One-byte connectivity probe. Not a download and not a science execution."""
    from .execution_entry import auxiliary_process_block, finish_auxiliary

    blocked = auxiliary_process_block("connectivity_probe", source=url)
    if blocked:
        return None
    try:
        proc = subprocess.run(
            [
                "curl", "-sI", "-A", "yeti-mcp-demo", "-r", "0-0",
                "--max-time", str(int(timeout)),
                "-o", "/dev/null", "-w", "%{http_code}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        finish_auxiliary("connectivity_probe", "FAILED")
        return None
    finish_auxiliary("connectivity_probe", "SUCCESS" if (proc.stdout or "").strip() in {"200", "206"} else "FAILED")
    code = (proc.stdout or "").strip()
    if code not in {"200", "206"}:
        return None
    return {
        "ok": True,
        "status": int(code),
        "content_type": "application/octet-stream",
        "body": "",
        "error": "",
        "kind": "ok",
        "route": "curl",
    }


def _curl_download(url: str, dest: Path, timeout: float) -> bool:
    """Download a file. The URL is the input source; this is not a connectivity probe."""
    from .execution_entry import auxiliary_process_block, finish_auxiliary

    blocked = auxiliary_process_block("science_input", source=url)
    if blocked:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [
                "curl", "-fsSL", "-A", "yeti-mcp-demo",
                "--max-time", str(int(timeout)),
                "-o", str(dest), url,
            ],
            capture_output=True,
            timeout=timeout + 5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        finish_auxiliary("science_input", "FAILED")
        return False
    ok = proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
    finish_auxiliary("science_input", "SUCCESS" if ok else "FAILED")
    return ok


def probe_url(url: str, timeout: float = 20) -> dict[str, Any]:
    """Read one byte. A block is a status, not an exception."""
    request = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "yeti-mcp-demo"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=_ssl_context()) as response:
            status = int(getattr(response, "status", 200))
            content_type = response.headers.get("Content-Type", "")
            body = response.read(512).decode("utf-8", "replace")
            error = ""
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        body = exc.read(800).decode("utf-8", "replace")
        error = str(exc)
    except Exception as exc:
        status = None
        content_type = ""
        body = ""
        error = str(exc)
    kind = "ok" if direct_ok(status, content_type, body) else classify_failure(status, body, error)
    if kind == "tls":
        curled = _curl_probe(url, timeout)
        if curled is not None:
            return curled
    return {
        "ok": kind == "ok",
        "status": status,
        "content_type": content_type,
        "body": body,
        "error": error,
        "kind": kind,
    }


def receipt_path(demo_root: Path) -> Path:
    return demo_root / "logs" / RECEIPT_NAME


def load_receipt(demo_root: Path) -> dict[str, Any]:
    path = receipt_path(demo_root)
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise DownloadRouteError("download route receipt is not a JSON object", kind="receipt")
    return loaded


def entry_for(receipt: dict[str, Any], filename: str) -> dict[str, Any] | None:
    files = receipt.get("files")
    if not isinstance(files, dict):
        return None
    entry = files.get(filename)
    return entry if isinstance(entry, dict) else None


def validate_relay_entry(entry: dict[str, Any], *, filename: str, sha256: str, nbytes: int) -> None:
    if entry.get("route") != ROUTE_RELAY:
        raise DownloadRouteError(f"{filename} receipt is not a controller transfer", kind="receipt")
    if str(entry.get("sha256") or "").lower() != sha256.lower():
        raise DownloadRouteError(f"{filename} receipt sha256 does not match the manifest", kind="checksum")
    if int(entry.get("bytes") or -1) != int(nbytes):
        raise DownloadRouteError(f"{filename} receipt size does not match the manifest", kind="checksum")
    for key in ("download_seconds", "download_eta_seconds", "transfer_seconds", "transfer_eta_seconds"):
        value = entry.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise DownloadRouteError(f"{filename} receipt is missing {key}", kind="receipt")
    note = str(entry.get("note") or "").strip()
    if not note:
        raise DownloadRouteError(f"{filename} receipt has no note", kind="receipt")


def note_text(
    *,
    filename: str,
    kind: str,
    download_seconds: float,
    download_eta_seconds: float,
    transfer_seconds: float,
    transfer_eta_seconds: float,
) -> str:
    return (
        f"{filename}: the execution host cannot download this directly ({kind}). "
        f"Downloaded on the control machine and transferred. "
        f"Download {download_seconds:.1f}s, estimate {download_eta_seconds:.1f}s; "
        f"transfer {transfer_seconds:.1f}s, estimate {transfer_eta_seconds:.1f}s."
    )


def _html(body: bytes) -> bool:
    prefix = body.lstrip().lower()
    return prefix.startswith(b"<") or b"<html" in prefix or b"<!doctype html" in prefix


def fetch_with_timing(
    url: str,
    dest: Path,
    total_bytes: int,
    *,
    timeout: float = 600,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Download ``url`` to ``dest``. Estimate from the first sample, then finish."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".partial")
    if partial.exists():
        partial.unlink()
    sample_n = min(_SAMPLE_BYTES, total_bytes) if total_bytes > 0 else _SAMPLE_BYTES
    request = urllib.request.Request(
        url,
        headers={"Range": f"bytes=0-{sample_n - 1}", "User-Agent": "yeti-mcp-demo"},
    )
    started = time.perf_counter()
    try:
        response = urllib.request.urlopen(request, timeout=timeout, context=_ssl_context())
    except urllib.error.HTTPError as exc:
        body = exc.read(800).decode("utf-8", "replace")
        kind = classify_failure(int(exc.code), body, str(exc))
        raise DownloadRouteError(
            f"download failed: {url} HTTP {exc.code} ({kind})",
            kind=kind,
        ) from exc
    except Exception as exc:
        kind = classify_failure(None, "", str(exc))
        if kind == "tls" and _curl_download(url, partial, timeout):
            partial.replace(dest)
            elapsed = time.perf_counter() - started
            return {
                "download_seconds": round(elapsed, 3),
                "download_eta_seconds": round(elapsed, 3),
                "bytes": dest.stat().st_size,
                "route": "curl",
            }
        raise DownloadRouteError(f"download failed: {url} ({kind}) {exc}", kind=kind) from exc
    try:
        status = int(getattr(response, "status", 200))
        content_type = response.headers.get("Content-Type", "")
        sample = response.read(sample_n)
        sample_seconds = time.perf_counter() - started
        if status not in (200, 206) or "html" in content_type.lower() or _html(sample):
            body = sample[:800].decode("utf-8", "replace")
            kind = classify_failure(status, body, content_type)
            raise DownloadRouteError(f"download failed: {url} ({kind})", kind=kind)
        estimate = eta_seconds(total_bytes, len(sample), sample_seconds)
        label = dest.name[:-8] if dest.name.endswith(".partial") else dest.name
        if log is not None and estimate is not None:
            log(
                f"estimated download {label} {estimate:.1f}s "
                f"(first {len(sample)} bytes took {sample_seconds:.2f}s, {total_bytes} bytes total)"
            )
        with partial.open("wb") as handle:
            handle.write(sample)
            if status != 206:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
    finally:
        response.close()
    if status == 206 and (total_bytes <= 0 or partial.stat().st_size < total_bytes):
        rest = urllib.request.Request(
            url,
            headers={"Range": f"bytes={partial.stat().st_size}-", "User-Agent": "yeti-mcp-demo"},
        )
        try:
            follow = urllib.request.urlopen(rest, timeout=timeout, context=_ssl_context())
        except Exception as exc:
            kind = classify_failure(None, "", str(exc))
            partial.unlink(missing_ok=True)
            raise DownloadRouteError(f"download failed: {url} ({kind}) {exc}", kind=kind) from exc
        try:
            with follow, partial.open("ab") as handle:
                while True:
                    chunk = follow.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
        finally:
            follow.close()
    download_seconds = time.perf_counter() - started
    size = partial.stat().st_size
    if total_bytes > 0 and size != total_bytes:
        partial.unlink(missing_ok=True)
        raise DownloadRouteError(
            f"{dest.name} size {size}, manifest says {total_bytes}",
            kind="checksum",
        )
    partial.replace(dest)
    return {
        "download_seconds": round(download_seconds, 3),
        "download_eta_seconds": round(estimate if estimate is not None else download_seconds, 3),
        "bytes": dest.stat().st_size,
    }


def write_receipt(path: Path, files: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"route_policy": "direct_else_controller_transfer", "files": files}
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def install_relay_file(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.is_symlink():
        raise DownloadRouteError(f"refusing to install through a symlink: {dest}", kind="receipt")
    shutil.copyfile(source, dest)


def with_zenodo_token(url: str) -> str:
    """Append a configured Zenodo token. The stored source URL stays unchanged."""
    if "zenodo.org/records/" not in url or "token=" in url:
        return url
    marker = "/records/"
    start = url.find(marker)
    record_id = url[start + len(marker):].split("/", 1)[0] if start >= 0 else ""
    token = ""
    if record_id:
        token = os.environ.get(f"FOOTPRINT_ZENODO_TOKEN_{record_id}", "").strip()
    if not token:
        token = os.environ.get("FOOTPRINT_ZENODO_ACCESS_TOKEN", "").strip()
    if not token:
        return url
    join = "&" if "?" in url else "?"
    return f"{url}{join}token={token}"


def host_is_remote(host: Any) -> bool:
    cfg = getattr(host, "cfg", None)
    return str(getattr(cfg, "mode", "") or "").strip().lower() == "ssh"


def _verify_hashes(path: Path, sha256: str, md5: str) -> None:
    if not sha256 and not md5:
        return
    sha = hashlib.sha256()
    digest_md5 = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
            digest_md5.update(block)
    if sha256 and sha.hexdigest() != sha256.lower():
        path.unlink(missing_ok=True)
        raise DownloadRouteError(f"{path.name} sha256 does not match the manifest; deleted and not transferred.", kind="checksum")
    if md5 and digest_md5.hexdigest() != md5.lower():
        path.unlink(missing_ok=True)
        raise DownloadRouteError(f"{path.name} md5 does not match the manifest; deleted and not transferred.", kind="checksum")


def accept_staged(
    demo_root: Path,
    *,
    filename: str,
    sha256: str,
    nbytes: int,
    dest: Path,
    kind: str,
) -> dict[str, Any]:
    """Install a file the controller already transferred into ``demo_root/dist``."""
    receipt = load_receipt(demo_root)
    entry = entry_for(receipt, filename)
    if entry is None:
        raise DownloadRouteError(f"{filename} has no controller transfer receipt", kind="receipt")
    validate_relay_entry(entry, filename=filename, sha256=sha256, nbytes=nbytes)
    local = demo_root / "dist" / filename
    if not local.is_file():
        raise DownloadRouteError(
            f"a transfer record exists, but the file is not at {local}",
            kind="receipt",
        )
    digest = hashlib.sha256()
    with local.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != sha256.lower():
        raise DownloadRouteError(f"{local} sha256 does not match the manifest; stopped", kind="checksum")
    if dest.exists() and dest.is_symlink():
        raise DownloadRouteError(f"refusing to install through a symlink: {dest}", kind="receipt")
    install_relay_file(local, dest)
    return {
        "path": dest,
        "reused": False,
        "seconds": float(entry["download_seconds"]) + float(entry["transfer_seconds"]),
        "route": ROUTE_RELAY,
        "note": str(entry.get("note") or note_text(
            filename=filename,
            kind=kind,
            download_seconds=float(entry["download_seconds"]),
            download_eta_seconds=float(entry["download_eta_seconds"]),
            transfer_seconds=float(entry["transfer_seconds"]),
            transfer_eta_seconds=float(entry["transfer_eta_seconds"]),
        )),
        "download_seconds": float(entry["download_seconds"]),
        "download_eta_seconds": float(entry["download_eta_seconds"]),
        "transfer_seconds": float(entry["transfer_seconds"]),
        "transfer_eta_seconds": float(entry["transfer_eta_seconds"]),
    }


def deliver_via_controller(
    url: str,
    dest: str | Path,
    host: Any,
    *,
    kind: str,
    nbytes: int = 0,
    sha256: str = "",
    md5: str = "",
    timeout: int = 3600,
    log: Callable[[str], None] | None = None,
    receipt_root: Path | None = None,
) -> dict[str, Any]:
    """Download ``url`` on this machine and send it to ``dest`` on ``host``.

    The probe decides. A failed probe does not transfer. A successful probe
    downloads here and then requires a channel to the execution host.
    """
    if not host_is_remote(host):
        raise DownloadRouteError("a control-machine transfer needs a remote execution host.", kind="transfer")
    remote = str(dest)
    filename = Path(remote).name
    fetch_url = with_zenodo_token(url)
    probe = probe_url(fetch_url)
    if not probe["ok"]:
        raise DownloadRouteError(
            f"the execution host cannot download this directly ({kind}). The control machine cannot either ({probe['kind']}).",
            kind=str(probe["kind"]),
        )
    if not callable(getattr(host, "send_file", None)):
        raise DownloadRouteError("the execution host cannot download this directly, and there is no channel to copy it there.", kind="transfer")
    tmp_root = Path(tempfile.mkdtemp(prefix="yeti-controller-"))
    try:
        local = tmp_root / filename
        timing = fetch_with_timing(
            fetch_url, local, int(nbytes or 0), timeout=timeout, log=log,
        )
        _verify_hashes(local, sha256, md5)
        started = time.perf_counter()
        sent = host.send_file(str(local), remote, timeout=timeout)
        transfer_seconds = time.perf_counter() - started
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if not getattr(sent, "ok", False):
        detail = getattr(sent, "stderr", "") or getattr(sent, "stdout", "") or "transfer failed"
        raise DownloadRouteError(f"copy to the execution host failed: {detail}", kind="transfer")
    download_seconds = float(timing["download_seconds"])
    download_eta = float(timing["download_eta_seconds"])
    note = note_text(
        filename=filename,
        kind=kind,
        download_seconds=download_seconds,
        download_eta_seconds=download_eta,
        transfer_seconds=transfer_seconds,
        transfer_eta_seconds=transfer_seconds,
    )
    entry = {
        "route": ROUTE_RELAY,
        "reason": kind,
        "bytes": int(timing["bytes"]),
        "sha256": (sha256 or "").lower(),
        "md5": (md5 or "").lower(),
        "source": url,
        "download_seconds": round(download_seconds, 3),
        "download_eta_seconds": round(download_eta, 3),
        "transfer_seconds": round(transfer_seconds, 3),
        "transfer_eta_seconds": round(transfer_seconds, 3),
        "note": note,
        "path": remote,
    }
    if receipt_root is not None:
        try:
            current = load_receipt(receipt_root)
        except DownloadRouteError:
            current = {}
        files = dict(current.get("files") or {})
        files[filename] = entry
        write_receipt(receipt_root / "logs" / RECEIPT_NAME, files)
    return entry


def resolve_blocked_download(
    *,
    kind: str,
    url: str,
    dest: str | Path,
    host: Any = None,
    nbytes: int = 0,
    sha256: str = "",
    md5: str = "",
    filename: str = "",
    demo_root: Path | None = None,
    timeout: int = 3600,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Shared fallback after the execution host cannot fetch ``url`` itself.

    A remote host is retried from this machine. ``deliver_via_controller``
    probes first and transfers only when this machine can read the URL.
    This process, when it is the blocked host, accepts a recorded transfer
    for a relayable failure.
    """
    if host_is_remote(host):
        return deliver_via_controller(
            url, dest, host,
            kind=kind, nbytes=nbytes, sha256=sha256, md5=md5,
            timeout=timeout, log=log, receipt_root=demo_root,
        )
    if not relayable(kind):
        raise DownloadRouteError("this error cannot be switched to a control-machine transfer.", kind="not_relayable")
    if demo_root is None:
        raise DownloadRouteError(
            f"direct download failed ({kind}). There is no usable control-machine transfer record.",
            kind="receipt",
        )
    return accept_staged(
        demo_root,
        filename=filename or Path(str(dest)).name,
        sha256=sha256,
        nbytes=int(nbytes),
        dest=Path(dest),
        kind=kind,
    )
