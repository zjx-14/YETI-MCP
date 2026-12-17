"""Fetch OCI images via a Docker Hub mirror; write ``.tar`` + ``.sif`` (Apptainer only)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .docker_mirror import apply_docker_registry_mirror, pin_docker_ref

ACCEPT_INDEX = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
ACCEPT_MANIFEST = ", ".join(
    [
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
_EMPTY_BLOB = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sif_sidecar(sif: Path, algo: str) -> Path:
    return sif.with_name(sif.name + f".{algo}")


def _record_sif_checksums(sif: Path) -> dict[str, str]:
    """Write ``<sif>.md5`` / ``<sif>.sha256`` sidecars and return the digests."""
    sums = {"md5": md5_file(sif), "sha256": sha256_file(sif)}
    for algo, value in sums.items():
        _sif_sidecar(sif, algo).write_text(f"{value}  {sif.name}\n")
    return sums


def _recorded_sif_checksums(sif: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for algo in ("md5", "sha256"):
        sidecar = _sif_sidecar(sif, algo)
        if not sidecar.is_file():
            continue
        parts = sidecar.read_text(errors="replace").split()
        if parts:
            out[algo] = parts[0].strip().lower()
    return out


def _sif_matches_recorded(sif: Path, recorded: dict[str, str]) -> bool | None:
    """``True``/``False`` when a recorded digest exists; ``None`` when none is known."""
    checked = False
    for algo, digest_fn in (("md5", md5_file), ("sha256", sha256_file)):
        expected = str(recorded.get(algo) or "").strip().lower()
        if not expected:
            continue
        checked = True
        if digest_fn(sif).lower() != expected:
            return False
    return True if checked else None


def _add_bytes(tf: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = 0o644
    info.mtime = 0
    tf.addfile(info, io.BytesIO(payload))


class _DropAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.remove_header("Authorization")
        return new


class Registry:
    def __init__(self, host: str) -> None:
        self.host = host
        self._tokens: dict[str, str] = {}
        self._opener = urllib.request.build_opener(_DropAuthRedirect)
        self._opener.addheaders = [
            ("User-Agent", "docker/27.1.1 go/go1.22.5 git-commit/4a5c4a6 os/linux arch/amd64"),
        ]

    def _token(self, headers, repo: str) -> str:
        www = headers.get("Www-Authenticate") or headers.get("www-authenticate") or ""
        parts = dict(re.findall(r'(\w+)="([^"]*)"', www))
        realm = parts.get("realm")
        if not realm:
            raise RuntimeError(f"no bearer realm for {repo}: {www}")
        query = urllib.parse.urlencode(
            {
                "service": parts.get("service", self.host),
                "scope": parts.get("scope") or f"repository:{repo}:pull",
            }
        )
        sep = "&" if "?" in realm else "?"
        with self._opener.open(realm + sep + query, timeout=60) as resp:
            payload = json.loads(resp.read().decode())
        token = payload.get("token") or payload.get("access_token") or ""
        if not token:
            raise RuntimeError(f"empty token for {repo}")
        self._tokens[repo] = token
        return token

    def _open(self, url: str, repo: str, accept: str | None, dest: Path | None):
        last_err: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(url)
            if accept:
                req.add_header("Accept", accept)
            token = self._tokens.get(repo)
            if token:
                req.add_header("Authorization", "Bearer " + token)
            try:
                with self._opener.open(req, timeout=180) as resp:
                    if dest is None:
                        body = resp.read()
                        return resp.headers, body
                    digest = hashlib.sha256()
                    with dest.open("wb") as out:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            digest.update(chunk)
                            out.write(chunk)
                    return resp.headers, digest.hexdigest()
            except urllib.error.HTTPError as exc:
                last_err = exc
                detail = exc.read(300)
                if exc.code == 401 and attempt < 2:
                    self._token(exc.headers, repo)
                    continue
                if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"HTTP {exc.code} {url} {detail!r}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise
        raise RuntimeError(f"failed {url}: {last_err}")

    def manifest(self, repo: str, reference: str, accept: str) -> tuple[str, dict]:
        url = f"https://{self.host}/v2/{repo}/manifests/{reference}"
        headers, body = self._open(url, repo, accept, None)
        got = "sha256:" + hashlib.sha256(body).hexdigest()
        header = (headers.get("Docker-Content-Digest") or "").strip()
        if header and header != got:
            raise RuntimeError(f"{repo} {reference}: header {header} != body {got}")
        return got, json.loads(body)

    def blob(self, repo: str, digest: str, dest: Path) -> None:
        expect = digest.split(":", 1)[1]
        if dest.is_file() and sha256_file(dest) == expect:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_suffix(dest.suffix + ".partial")
        url = f"https://{self.host}/v2/{repo}/blobs/{digest}"
        for attempt in range(3):
            partial.unlink(missing_ok=True)
            _headers, got = self._open(url, repo, None, partial)
            if got == expect:
                head = partial.read_bytes()[:64].lstrip()
                if head.startswith(b"<") or head.startswith(b"<!"):
                    partial.unlink(missing_ok=True)
                    raise RuntimeError(f"blob {digest}: mirror returned HTML instead of OCI data")
                partial.replace(dest)
                return
            if got == _EMPTY_BLOB and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            partial.unlink(missing_ok=True)
            raise RuntimeError(f"blob {digest} downloaded as sha256:{got}")
        partial.unlink(missing_ok=True)


def _repo_path(row: dict[str, Any]) -> str:
    repo = str(row.get("repository") or "").strip()
    if repo.startswith("docker.io/"):
        return repo[len("docker.io/") :]
    return repo


def fetch_manifest(reg: Registry, repo: str, row: dict[str, Any]) -> tuple[str, str, dict]:
    pinned = str(row.get("image_digest") or "").strip()
    if not pinned:
        raise RuntimeError(f"{repo}: missing image_digest in lock (resolve digests first)")
    image_digest, manifest = reg.manifest(repo, pinned, ACCEPT_MANIFEST)
    if image_digest != pinned:
        raise RuntimeError(f"{repo}: lock {pinned} != fetched {image_digest}")
    return str(row.get("index_digest") or image_digest), image_digest, manifest


def _raw_layer(blob: Path, work: Path, diff_id: str) -> Path:
    raw = work / (diff_id.split(":", 1)[1] + ".tar")
    with blob.open("rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        h = hashlib.sha256()
        with gzip.open(blob, "rb") as src, raw.open("wb") as out:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                h.update(chunk)
                out.write(chunk)
        got = "sha256:" + h.hexdigest()
    else:
        got = "sha256:" + sha256_file(blob)
        if got != diff_id:
            raise RuntimeError(f"layer {blob.name} diff_id {got} != {diff_id}")
        return blob
    if got != diff_id:
        raise RuntimeError(f"layer {blob.name} diff_id {got} != {diff_id}")
    return raw


def write_docker_archive(
    tar_path: Path,
    repo_tag: str,
    config_path: Path,
    layer_blobs: list[Path],
    work: Path,
) -> None:
    config_bytes = config_path.read_bytes()
    config = json.loads(config_bytes)
    os_name = config.get("os")
    arch = config.get("architecture")
    if os_name not in (None, "linux") or arch not in (None, "amd64"):
        raise RuntimeError(f"refusing non-linux/amd64 config {os_name}/{arch}")
    diff_ids = list((config.get("rootfs") or {}).get("diff_ids") or [])
    if len(diff_ids) != len(layer_blobs):
        raise RuntimeError(f"diff_ids ({len(diff_ids)}) != layers ({len(layer_blobs)})")
    config_hex = hashlib.sha256(config_bytes).hexdigest()
    partial = tar_path.with_suffix(".tar.partial")
    raws: list[Path] = []
    layer_names: list[str] = []
    try:
        with tarfile.open(partial, "w") as tf:
            _add_bytes(tf, f"{config_hex}.json", config_bytes)
            for blob, diff_id in zip(layer_blobs, diff_ids):
                raw = _raw_layer(blob, work, diff_id)
                raws.append(raw)
                name = f"{diff_id.split(':', 1)[1]}/layer.tar"
                layer_names.append(name)
                info = tarfile.TarInfo(name)
                info.size = raw.stat().st_size
                info.mode = 0o644
                info.mtime = 0
                with raw.open("rb") as fh:
                    tf.addfile(info, fh)
            manifest = [{"Config": f"{config_hex}.json", "RepoTags": [repo_tag], "Layers": layer_names}]
            _add_bytes(tf, "manifest.json", json.dumps(manifest, separators=(",", ":")).encode())
            name, tag = repo_tag.rsplit(":", 1)
            repos = {name: {tag: config_hex}}
            _add_bytes(tf, "repositories", json.dumps(repos, separators=(",", ":")).encode())
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    finally:
        for raw in raws:
            if raw not in layer_blobs:
                raw.unlink(missing_ok=True)
    partial.replace(tar_path)


def apptainer_temp_env(tmp: Path) -> dict[str, str]:
    """Point Apptainer unpack at a caller-owned directory, not the host ``/tmp``."""
    tmp.mkdir(parents=True, exist_ok=True)
    cache = tmp / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    location = str(tmp.resolve())
    env = os.environ.copy()
    env["TMPDIR"] = location
    env["APPTAINER_TMPDIR"] = location
    env["SINGULARITY_TMPDIR"] = location
    env["APPTAINER_CACHEDIR"] = str(cache.resolve())
    env["SINGULARITY_CACHEDIR"] = str(cache.resolve())
    return env


def _run_apptainer(argv: list[str], tmp: Path) -> subprocess.CompletedProcess[str]:
    from .execution_entry import auxiliary_process_block

    blocked = auxiliary_process_block("container_pull")
    if blocked:
        return subprocess.CompletedProcess(argv, 2, "", blocked)
    return subprocess.run(argv, text=True, capture_output=True, env=apptainer_temp_env(tmp))


def sif_from_tar(tar_path: Path, sif_path: Path, tmp: Path) -> None:
    partial = sif_path.with_name(sif_path.name + ".partial")
    partial.unlink(missing_ok=True)
    errors: list[str] = []
    try:
        for uri in (f"docker-archive://{tar_path}", f"docker-archive:{tar_path}"):
            proc = _run_apptainer(
                ["apptainer", "pull", "--disable-cache", "--force", str(partial), uri],
                tmp,
            )
            if proc.returncode == 0 and partial.is_file():
                check = _run_apptainer(["apptainer", "inspect", str(partial)], tmp)
                if check.returncode == 0:
                    partial.replace(sif_path)
                    return
                errors.append(f"{uri} inspect failed: {(check.stderr or check.stdout)}")
            else:
                errors.append(f"{uri} pull failed: {(proc.stderr or proc.stdout)}")
            partial.unlink(missing_ok=True)
        raise RuntimeError(" ; ".join(errors))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def mirrored_apptainer_pull_uri(mirror_host: str, repo: str, image_digest: str) -> str:
    """``docker://<mirror>/yetifootprint/…@sha256:…`` for ``apptainer pull``."""
    pinned = pin_docker_ref(f"docker.io/{repo.lstrip('/')}", image_digest)
    mirrored = apply_docker_registry_mirror(pinned, mirror_host) or pinned
    if "://" not in mirrored:
        mirrored = "docker://" + mirrored
    return mirrored


def apptainer_pull_by_digest(
    sif_path: Path,
    mirror_host: str,
    repo: str,
    image_digest: str,
    tmp: Path,
) -> None:
    """Registry pull via Apptainer when the OCI blob client fails (CDN/HTML/empty)."""
    pull_uri = mirrored_apptainer_pull_uri(mirror_host, repo, image_digest)
    partial = sif_path.with_name(sif_path.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        proc = _run_apptainer(
            ["apptainer", "pull", "--disable-cache", "--force", str(partial), pull_uri],
            tmp,
        )
        if proc.returncode != 0 or not partial.is_file():
            raise RuntimeError(
                f"apptainer pull fallback failed: {(proc.stderr or proc.stdout)}"
            )
        check = _run_apptainer(["apptainer", "inspect", str(partial)], tmp)
        if check.returncode != 0:
            partial.unlink(missing_ok=True)
            raise RuntimeError(f"apptainer inspect after pull: {(check.stderr or check.stdout)}")
        partial.replace(sif_path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fetch_oci_tar_and_sif(
    *,
    sif: Path,
    tar: Path | None,
    repo: str,
    image_digest: str,
    lock_row: dict[str, Any],
    mirror_host: str,
    work: Path,
    save_tar: bool,
) -> None:
    reg = Registry(mirror_host)
    _index, image_digest, manifest = fetch_manifest(reg, repo, lock_row)
    config_path = work / "config.json"
    reg.blob(repo, manifest["config"]["digest"], config_path)
    layer_blobs: list[Path] = []
    for i, layer in enumerate(manifest["layers"]):
        blob = work / f"layer_{i}.blob"
        reg.blob(repo, layer["digest"], blob)
        layer_blobs.append(blob)
    if save_tar and tar is not None:
        write_docker_archive(tar, f"{repo}:latest", config_path, layer_blobs, work)
        sif_from_tar(tar, sif, work / "tmp")
    else:
        tmp_tar = work / "_image.tar"
        write_docker_archive(tmp_tar, f"{repo}:latest", config_path, layer_blobs, work)
        sif_from_tar(tmp_tar, sif, work / "tmp")


def _mirror_stays(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "429",
            "too many requests",
            "toomanyrequests",
            "timed out",
            "timeout",
            "i/o timeout",
            "no route to host",
        )
    )


def ensure_pinned_apptainer_image(
    *,
    sif_path: str | Path,
    lock_row: dict[str, Any],
    mirror_host: str,
    work_dir: str | Path,
    save_tar: bool = True,
) -> dict[str, Any]:
    """Mirror OCI pull → ``.tar`` → ``apptainer pull docker-archive:`` → ``.sif``."""
    sif = Path(sif_path)
    repo = _repo_path(lock_row)
    if not repo:
        raise RuntimeError("lock row missing repository")
    image_digest = str(lock_row.get("image_digest") or "").strip()
    tar = sif.with_suffix(".tar") if save_tar else None
    digest_path = sif.with_suffix(".digest")
    if (
        sif.is_file()
        and digest_path.is_file()
        and digest_path.read_text().strip() == image_digest
    ):
        recorded = _recorded_sif_checksums(sif)
        verdict = _sif_matches_recorded(sif, recorded)
        if verdict is False:
            # Truncated or corrupted .sif (e.g. an interrupted earlier pull): drop
            # the stale artifacts and rebuild instead of trusting the digest marker.
            sif.unlink(missing_ok=True)
            digest_path.unlink(missing_ok=True)
            for algo in ("md5", "sha256"):
                _sif_sidecar(sif, algo).unlink(missing_ok=True)
        else:
            if not recorded:
                recorded = _record_sif_checksums(sif)
            return {
                "status": "present",
                "image_digest": image_digest,
                "sif": str(sif),
                "sif_checksums": recorded,
                "sif_verified": True,
            }

    work = Path(work_dir) / sif.stem
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    method = "oci_mirror"
    tar_written = ""
    try:
        try:
            _fetch_oci_tar_and_sif(
                sif=sif,
                tar=tar,
                repo=repo,
                image_digest=image_digest,
                lock_row=lock_row,
                mirror_host=mirror_host,
                work=work,
                save_tar=save_tar,
            )
            tar_written = str(tar) if save_tar and tar and tar.is_file() else ""
        except Exception as oci_err:
            # A mirror 429 or timeout must be retried on that mirror. Apptainer's
            # own pull follows the image back to registry-1.docker.io, which this
            # host cannot reach.
            if (mirror_host or "").strip() and _mirror_stays(oci_err):
                raise
            if not (mirror_host or "").strip():
                raise RuntimeError(
                    "refusing apptainer pull from docker.io after the mirror OCI client failed: "
                    + str(oci_err).replace("\n", " ")
                ) from oci_err
            method = "apptainer_pull"
            oci_note = str(oci_err).replace("\n", " ")
            apptainer_pull_by_digest(sif, mirror_host, repo, image_digest, work / "tmp")
            tar_written = ""
            if save_tar and tar and tar.is_file():
                tar.unlink(missing_ok=True)
        else:
            oci_note = ""
        digest_path.write_text(image_digest + "\n")
        sif_checksums = _record_sif_checksums(sif)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out: dict[str, Any] = {
        "status": "ok",
        "method": method,
        "image_digest": image_digest,
        "sif": str(sif),
        "tar": tar_written,
        "sif_checksums": sif_checksums,
        "sif_verified": True,
    }
    if method == "apptainer_pull":
        out["oci_fallback_reason"] = oci_note
    return out
