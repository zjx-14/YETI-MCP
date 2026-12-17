"""Pinned yetifootprint images — ``registry/image-lock.yaml`` + pull ref helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .docker_mirror import mirror_pull_ref, pin_docker_ref


def lock_path(cfg) -> Path:
    return cfg.images_manifest.parent / "image-lock.yaml"


def load_lock(cfg) -> dict[str, Any]:
    path = lock_path(cfg)
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def manifest_key(name: str) -> str:
    return str(name or "").replace("-", "_").lower()


def lock_row(cfg, key: str) -> dict[str, Any]:
    locked = load_lock(cfg)
    return dict((locked.get("images") or {}).get(manifest_key(key)) or {})


def lock_row_for_sif_path(cfg, sif_path: str) -> tuple[str, dict[str, Any]] | None:
    """Match ``containers_dir/hint.sif`` to lock entry via ``sif: hint.sif``."""
    name = Path(sif_path).name
    locked = load_lock(cfg)
    for key, row in (locked.get("images") or {}).items():
        if str(row.get("sif") or "") == name:
            return key, dict(row)
    return None


def docker_url_from_meta(meta: dict[str, Any], container: dict[str, Any]) -> str:
    url = str(meta.get("docker_url") or "").strip()
    if url:
        return url
    docker_spec = (container or {}).get("docker") or {}
    return str(docker_spec.get("image") or meta.get("docker") or "").strip()


def pinned_docker_pull_ref(cfg, manifest_key_str: str, meta: dict[str, Any], container: dict[str, Any]) -> str:
    """``docker.io/yetifootprint/hint@sha256:…`` when lock has ``image_digest``."""
    url = docker_url_from_meta(meta, container)
    digest = str(lock_row(cfg, manifest_key_str).get("image_digest") or "").strip()
    if digest and url:
        return pin_docker_ref(url, digest)
    return url


def apptainer_pull_ref(cfg, manifest_key_str: str, meta: dict[str, Any], container: dict[str, Any]) -> str | None:
    """Mirrored ``docker://…@sha256:…`` for Apptainer (or tag ref if unlockable)."""
    raw = pinned_docker_pull_ref(cfg, manifest_key_str, meta, container)
    if not raw:
        spec = (container or {}).get("apptainer") or {}
        raw = str(spec.get("pull") or "").strip()
        if raw.lower().startswith("docker://"):
            raw = raw[len("docker://") :]
    if not raw:
        return None
    mirrored = mirror_pull_ref(cfg, raw) or raw
    if "://" not in mirrored:
        mirrored = "docker://" + mirrored
    return mirrored


def lock_row_for_image_ref(cfg, ref: str) -> tuple[str, dict[str, Any]] | None:
    """Match a Docker ref or a ``.sif`` path to one image-lock row."""
    text = (ref or "").strip()
    if not text:
        return None
    if text.endswith(".sif"):
        return lock_row_for_sif_path(cfg, text)
    body = text[len("docker://"):] if text.lower().startswith("docker://") else text
    body = body.split("@", 1)[0].removeprefix("docker.io/")
    last = body.rsplit("/", 1)[-1]
    if ":" in last:
        body = body.rsplit(":", 1)[0]
    locked = load_lock(cfg)
    for key, row in (locked.get("images") or {}).items():
        if not isinstance(row, dict):
            continue
        repo = str(row.get("repository") or "").removeprefix("docker.io/")
        if repo and repo == body:
            return key, dict(row)
    return None


def _stated_digest(ref: str) -> str:
    if "@" not in ref:
        return ""
    stated = ref.split("@", 1)[1].strip().lower()
    return stated if stated.startswith("sha256:") else ""


def execution_image_ref(cfg, ref: str) -> str:
    """Use the lock digest as the run identity when this image is pinned.

    A ``:latest`` tag is not an execution identity. A digest that disagrees
    with the lock is refused. An image with no lock row is left unchanged,
    and no digest is invented for it.
    """
    text = (ref or "").strip()
    hit = lock_row_for_image_ref(cfg, text)
    if not hit:
        return text
    key, row = hit
    digest = str(row.get("image_digest") or "").strip().lower()
    if not digest:
        raise ValueError(
            f"{key} has no image_digest in the image lock. "
            f"Refusing to run {text}."
        )
    if not digest.startswith("sha256:"):
        digest = "sha256:" + digest
    if text.endswith(".sif"):
        return text
    stated = _stated_digest(text)
    if stated and stated != digest:
        raise ValueError(
            f"{text} does not match the locked digest {digest} for {key}."
        )
    repo = str(row.get("repository") or "").strip()
    if not repo:
        raise ValueError(f"{key} lock row has no repository.")
    scheme = "docker://" if text.lower().startswith("docker://") else ""
    return pin_docker_ref(f"{scheme}{repo}", digest)


def apptainer_pull_ref_for_sif(cfg, sif_filename: str) -> str | None:
    """Mirrored ``docker://repo@sha256:…`` from lock + ``sif`` basename."""
    hit = lock_row_for_sif_path(cfg, sif_filename)
    if not hit:
        return None
    _key, row = hit
    repo = str(row.get("repository") or "").strip()
    digest = str(row.get("image_digest") or "").strip()
    if not repo or not digest:
        return None
    if "://" not in repo and not repo.startswith("docker.io/"):
        repo = "docker.io/" + repo.lstrip("/")
    ref = pin_docker_ref(repo, digest)
    mirrored = mirror_pull_ref(cfg, ref) or ref
    if "://" not in mirrored:
        mirrored = "docker://" + mirrored
    return mirrored


def pinned_fetch_ready(cfg, sif_path: str) -> bool:
    """``.sif`` + sidecar ``.digest`` match lock ``image_digest``."""
    hit = lock_row_for_sif_path(cfg, sif_path)
    if not hit:
        return Path(sif_path).is_file()
    _key, row = hit
    digest = str(row.get("image_digest") or "").strip()
    sif = Path(sif_path)
    sidecar = sif.with_suffix(".digest")
    if not digest:
        return False
    recorded = sidecar.read_text().strip() if sidecar.is_file() else ""
    return sif.is_file() and recorded == digest
