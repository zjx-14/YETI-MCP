"""MCP-owned resource manifest, checksum validation, and per-address install.

The installer reads only the resource document it is given. It does not consult
the Pipeline checkout, Pipeline TOML, or another address's cache.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

from .config import REPO_ROOT

Fetch = Callable[[str, Path], None]


class ResourceError(ValueError):
    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Resource:
    name: str
    type: str
    version: str
    source: str
    filename: str
    destination: str
    sha256: str
    md5: str
    nbytes: int | None
    genomes: tuple[str, ...]
    dependencies: tuple[str, ...]
    mandatory: bool
    validation: str


@dataclass(frozen=True)
class InstallResult:
    name: str
    version: str
    path: str
    reused: bool
    sha256: str
    md5: str


def load_resource_manifest(path: str | Path) -> tuple[Resource, ...]:
    source = Path(path)
    if not source.is_file():
        raise ResourceError(f"Resource manifest does not exist: {source}", field="manifest")
    loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("resources"), list):
        raise ResourceError("Resource manifest must contain a resources list.", field="resources")
    items = tuple(_parse_resource(raw, index) for index, raw in enumerate(loaded["resources"]))
    names = [item.name for item in items]
    if len(names) != len(set(names)):
        raise ResourceError("Resource names must be unique.", field="resources")
    known = set(names)
    for item in items:
        missing = [dep for dep in item.dependencies if dep not in known]
        if missing:
            raise ResourceError(
                f"{item.name} depends on unknown resources: {', '.join(missing)}.",
                field=item.name,
            )
    return items


def require_resource(manifest: tuple[Resource, ...], name: str, version: str | None = None) -> Resource:
    matches = [item for item in manifest if item.name == name]
    if not matches:
        raise ResourceError(
            f"Resource {name!r} is not in the manifest. No other version will be substituted.",
            field=name,
        )
    item = matches[0]
    if version is not None and version != item.version:
        raise ResourceError(
            f"Resource {name} version {version!r} is not the manifest version {item.version}. "
            "Refusing to substitute a different version.",
            field=name,
        )
    return item


def install_resource(
    resource: Resource,
    install_root: str | Path,
    *,
    fetch: Fetch | None = None,
) -> InstallResult:
    """Install one resource under ``install_root``. A valid file is reused."""
    root = Path(install_root)
    dest = root / resource.destination
    if dest.is_symlink():
        raise ResourceError(f"Refusing to install through a symlink: {dest}", field=resource.name)
    partial = dest.with_name(dest.name + ".partial")
    if dest.is_file():
        sums = _checksums(dest)
        if _matches(resource, sums, dest.stat().st_size):
            _write_metadata(root, resource, dest, sums, reused=True)
            return InstallResult(resource.name, resource.version, str(dest), True, sums["sha256"], sums["md5"])
        raise ResourceError(
            f"{dest} exists but does not match {resource.name} version {resource.version}. "
            "The existing file was left in place.",
            field=resource.name,
        )
    if partial.exists():
        partial.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        (fetch or default_fetch)(resource.source, partial)
    except Exception as exc:
        if partial.exists():
            pass
        raise ResourceError(
            f"Download of {resource.name} version {resource.version} did not finish: {exc}",
            field=resource.name,
        ) from exc
    if not partial.is_file() or partial.stat().st_size == 0:
        raise ResourceError(
            f"Download of {resource.name} is incomplete: {partial}",
            field=resource.name,
        )
    sums = _checksums(partial)
    if not _matches(resource, sums, partial.stat().st_size):
        raise ResourceError(
            f"Checksum validation failed for {resource.name} version {resource.version}. "
            f"sha256={sums['sha256']} md5={sums['md5']}. Partial file kept at {partial}.",
            field=resource.name,
        )
    partial.replace(dest)
    _write_metadata(root, resource, dest, sums, reused=False)
    return InstallResult(resource.name, resource.version, str(dest), False, sums["sha256"], sums["md5"])


def default_fetch(source: str, dest: Path) -> None:
    if source.startswith("packaged:"):
        rel = source.split(":", 1)[1]
        src = REPO_ROOT / rel
        if not src.is_file():
            raise ResourceError(f"Packaged resource is missing: {src}", field=rel)
        shutil.copyfile(src, dest)
        return
    parsed = urlparse(source)
    if parsed.scheme not in ("https", "http", "file"):
        raise ResourceError(f"Unsupported resource source: {source}", field="source")
    urllib.request.urlretrieve(source, dest)


def _parse_resource(raw: Any, index: int) -> Resource:
    field = f"resources[{index}]"
    if not isinstance(raw, dict):
        raise ResourceError(f"{field} must be a mapping.", field=field)
    name = _text(raw.get("name"), f"{field}.name")
    version = _text(raw.get("version"), f"{field}.version")
    source = _text(raw.get("source"), f"{field}.source")
    filename = _text(raw.get("filename"), f"{field}.filename")
    destination = _text(raw.get("destination"), f"{field}.destination")
    if destination.startswith("/") or ".." in destination.split("/"):
        raise ResourceError(f"{field}.destination must be a relative path.", field=field)
    sha256 = str(raw.get("sha256") or "").strip().lower()
    md5 = str(raw.get("md5") or "").strip().lower()
    if not sha256 and not md5:
        raise ResourceError(f"{field} needs sha256 or md5.", field=field)
    nbytes = raw.get("bytes")
    if nbytes is not None and (isinstance(nbytes, bool) or not isinstance(nbytes, int) or nbytes < 0):
        raise ResourceError(f"{field}.bytes must be a non-negative integer.", field=field)
    genomes = tuple(str(item) for item in raw.get("genomes") or [])
    dependencies = tuple(str(item) for item in raw.get("dependencies") or [])
    validation = str(raw.get("validation") or "sha256")
    if validation not in ("sha256", "md5"):
        raise ResourceError(f"{field}.validation must be sha256 or md5.", field=field)
    if validation == "sha256" and not sha256:
        raise ResourceError(f"{field} validation is sha256 but sha256 is empty.", field=field)
    if validation == "md5" and not md5:
        raise ResourceError(f"{field} validation is md5 but md5 is empty.", field=field)
    return Resource(
        name=name,
        type=_text(raw.get("type"), f"{field}.type"),
        version=version,
        source=source,
        filename=filename,
        destination=destination,
        sha256=sha256,
        md5=md5,
        nbytes=nbytes if isinstance(nbytes, int) else None,
        genomes=genomes,
        dependencies=dependencies,
        mandatory=bool(raw.get("mandatory", False)),
        validation=validation,
    )


def _matches(resource: Resource, sums: dict[str, str], size: int) -> bool:
    if resource.nbytes is not None and size != resource.nbytes:
        return False
    if resource.validation == "sha256":
        return sums["sha256"] == resource.sha256 and (not resource.md5 or sums["md5"] == resource.md5)
    return sums["md5"] == resource.md5 and (not resource.sha256 or sums["sha256"] == resource.sha256)


def _checksums(path: Path) -> dict[str, str]:
    digest_sha = hashlib.sha256()
    digest_md5 = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest_sha.update(chunk)
            digest_md5.update(chunk)
    return {"sha256": digest_sha.hexdigest(), "md5": digest_md5.hexdigest()}


def _write_metadata(root: Path, resource: Resource, dest: Path, sums: dict[str, str], *, reused: bool) -> None:
    meta = root / "metadata" / f"{resource.name}.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "name": resource.name,
        "version": resource.version,
        "source": resource.source,
        "path": str(dest),
        "sha256": sums["sha256"],
        "md5": sums["md5"],
        "reused": reused,
        "genomes": list(resource.genomes),
    }
    meta.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResourceError(f"{field} is required.", field=field)
    return value.strip()
