"""Rewrite Docker Hub pull refs to a registry mirror host (e.g. domestic cache)."""

from __future__ import annotations

import re

_DIGEST = re.compile(r"^(sha256:)?[0-9a-fA-F]{64}$")


def normalize_mirror_host(mirror: str) -> str:
    host = (mirror or "").strip().rstrip("/")
    for prefix in ("https://", "http://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
    return host


def apply_docker_registry_mirror(ref: str, mirror: str) -> str:
    """Return *ref* with Docker Hub paths routed via *mirror* when configured.

    Applies to Apptainer ``docker://...`` refs and ``docker pull`` arguments.
    Leaves ``library://``, ``ghcr.io``, ``quay.io``, and already-mirrored URIs unchanged.
    """
    ref = (ref or "").strip()
    host = normalize_mirror_host(mirror)
    if not ref or not host:
        return ref

    if ref.lower().startswith("library://"):
        return ref

    scheme = ""
    body = ref
    if body.lower().startswith("docker://"):
        scheme = "docker://"
        body = body[len("docker://") :]

    if body.startswith(f"{host}/"):
        return ref

    body_no_io = body.removeprefix("docker.io/")
    first_seg = body_no_io.split("/")[0].split(":")[0]
    if "." in first_seg and first_seg not in ("docker.io", host):
        return ref

    path = body_no_io
    name_part = path.split(":")[0]
    if "/" not in name_part:
        path = f"library/{path}"

    return f"{scheme}{host}/{path}"


def pin_docker_ref(ref: str, digest: str) -> str:
    """Replace a tag with an image digest. The mirror is applied afterwards.

    ``docker.io/yetifootprint/hint:latest`` + ``sha256:abc`` becomes
    ``docker.io/yetifootprint/hint@sha256:abc``. A ``docker://`` scheme is kept.
    """
    ref = (ref or "").strip()
    raw = (digest or "").strip().lower()
    if not ref or not raw:
        return ref
    if not _DIGEST.fullmatch(raw):
        raise ValueError(f"not a sha256 digest: {digest}")
    if not raw.startswith("sha256:"):
        raw = "sha256:" + raw

    scheme = ""
    body = ref
    if body.lower().startswith("docker://"):
        scheme = "docker://"
        body = body[len("docker://") :]
    body = body.split("@", 1)[0]
    name, slash, last = body.rpartition("/")
    if ":" in last:
        last = last.rsplit(":", 1)[0]
    body = f"{name}{slash}{last}" if slash else last
    return f"{scheme}{body}@{raw}"


def mirror_pull_ref(cfg, ref: str | None) -> str | None:
    """Apply ``execution.docker_registry_mirror`` when *ref* is set."""
    if not ref:
        return ref
    mirrored = apply_docker_registry_mirror(ref, getattr(cfg.execution, "docker_registry_mirror", "") or "")
    return mirrored or ref


# Used only after a direct registry pull fails to connect. Not applied up front.
FALLBACK_MIRROR = "docker.1ms.run"


def pull_attempts(ref: str, configured_mirror: str = "") -> list[str]:
    """Direct ref first, then the configured mirror, then the built-in mirror."""
    ref = (ref or "").strip()
    if not ref:
        return []
    attempts = [ref]
    mirrors: list[str] = []
    configured = normalize_mirror_host(configured_mirror)
    if configured:
        mirrors.append(configured)
    if FALLBACK_MIRROR not in mirrors:
        mirrors.append(FALLBACK_MIRROR)
    for mirror in mirrors:
        alt = apply_docker_registry_mirror(ref, mirror)
        if alt and alt not in attempts:
            attempts.append(alt)
    return attempts
