"""Checksums for configured download links, read from ``config/download.yaml``.

A dataset entry in ``config.yaml`` names an accession and a download URL; the
checksum to verify that download against lives in the catalog instead, so one
file answers "what should this URL hash to?" for both the benchmark datasets and
the reference assets. ``download.yaml`` is the only place that has to be updated
when an upstream artifact is republished.

Lookups are by exact URL. Entries whose md5 is still unknown (``verified_by:
pending``) return ``""``, which callers treat the same as "nothing declared".
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .config import REPO_ROOT

CATALOG_PATH = REPO_ROOT / "config" / "download.yaml"


def _norm(url: str) -> str:
    """Key form for lookups: query strings (``?download=1``) and fragments dropped."""
    return url.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")


@lru_cache(maxsize=4)
def _load_doc(path_str: str, mtime_ns: int) -> dict[str, Any]:
    # ``mtime_ns`` is part of the cache key so editing the catalog takes effect
    # without restarting the server.
    del mtime_ns
    try:
        return yaml.safe_load(Path(path_str).read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


@lru_cache(maxsize=4)
def _load(path_str: str, mtime_ns: int) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    doc = _load_doc(path_str, mtime_ns)
    for section in ("downloads", "driver_downloads"):
        for entry in doc.get(section) or []:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "").strip()
            if url:
                out.setdefault(_norm(url), entry)
    return out


@lru_cache(maxsize=4)
def _non_downloads(
    path_str: str, mtime_ns: int,
) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    """(exact urls, (prefix, reason) pairs) declared as not being file downloads."""
    section = _load_doc(path_str, mtime_ns).get("not_file_downloads") or {}
    exact = frozenset(
        _norm(str(e.get("url") or "")) for e in section.get("urls") or [] if isinstance(e, dict)
    )
    prefixes = tuple(
        (_norm(str(e.get("url_prefix") or "")), str(e.get("reason") or "").strip())
        for e in section.get("prefixes") or []
        if isinstance(e, dict)
    )
    return exact, prefixes


def _catalog() -> dict[str, dict[str, Any]]:
    path = CATALOG_PATH
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return {}
    return _load(str(path), stamp)


def catalog_reference(name: str, genome: str = "") -> dict[str, Any] | None:
    """Catalog row for a reference key whose config entry has no URL of its own."""
    try:
        stamp = CATALOG_PATH.stat().st_mtime_ns
    except OSError:
        return None
    needle = f"references.{name}.url"
    hits: list[dict[str, Any]] = []
    for entry in _load_doc(str(CATALOG_PATH), stamp).get("downloads") or []:
        if not isinstance(entry, dict):
            continue
        declared = str(entry.get("declared_in") or "")
        ident = str(entry.get("id") or "")
        if needle in declared or ident == name or ident.startswith(f"{name}_"):
            hits.append(entry)
    if genome:
        for entry in hits:
            if genome in str(entry.get("id") or ""):
                return entry
    return hits[0] if hits else None


def catalog_entry(url: str | None, *, path: Path | None = None) -> dict[str, Any] | None:
    """The catalog entry for ``url`` (or ``path`` for an explicit catalog file)."""
    if not url:
        return None
    if path is not None:
        try:
            entries = _load(str(path), path.stat().st_mtime_ns)
        except OSError:
            return None
        return entries.get(_norm(url))
    return _catalog().get(_norm(url))


def catalog_md5(url: str | None, *, path: Path | None = None) -> str:
    """md5 declared for ``url``, lowercased; ``""`` when absent or not yet known."""
    entry = catalog_entry(url, path=path)
    if not entry:
        return ""
    return str(entry.get("md5") or "").strip().lower()


def catalog_sha256(url: str | None, *, path: Path | None = None) -> str:
    """sha256 declared for ``url``, lowercased; ``""`` when absent."""
    entry = catalog_entry(url, path=path)
    if not entry:
        return ""
    return str(entry.get("sha256") or "").strip().lower()


def non_download_reason(url: str | None) -> str:
    """Why ``url`` is not a file download, or ``""`` when it is one (or unknown).

    The catalog lists record pages, study pages and git remotes under
    ``not_file_downloads`` so that coverage of the config is exhaustive: every
    http URL is either checksummed or explained, and nothing is silently skipped.
    """
    if not url:
        return ""
    try:
        stamp = CATALOG_PATH.stat().st_mtime_ns
    except OSError:
        return ""
    exact, prefixes = _non_downloads(str(CATALOG_PATH), stamp)
    key = _norm(url)
    if key in exact:
        return "listed in not_file_downloads"
    for prefix, reason in prefixes:
        if prefix and key.startswith(prefix):
            return reason or "matches a not_file_downloads prefix"
    return ""
