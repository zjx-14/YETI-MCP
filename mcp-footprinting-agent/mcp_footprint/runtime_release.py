"""Versioned runtime copies and the installation that outlives them.

``runtime/current`` is only a launch-time pointer. The process records the
physical release directory before Python starts and does not look at
``current`` again. A release has no ``.git``. Its file identity is the
manifest written at publish time plus a rescan for new monitored files.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_NAME = "runtime-manifest.json"
INSTALLATION_NAME = "installation.json"
SCHEMA_VERSION = 1
MONITORED_ROOTS = (
    "mcp-footprinting-agent/mcp_footprint",
    "mcp-footprinting-agent/config",
    "mcp-footprinting-agent/registry",
    "mcp-footprinting-agent/runtime",
    "scripts",
    "mcp-hpc-slurm",
)
MONITORED_SUFFIXES = {".py", ".yaml", ".yml", ".sh", ".toml"}
_SKIP_PARTS = {"__pycache__", ".venv", ".git"}

_PIN_CHECKED = False
_PINNED_ROOT: Path | None = None
_PINNED_ID = ""


def reset_release_pin_for_tests() -> None:
    """Drop the process pin. Production code does not call this."""
    global _PIN_CHECKED, _PINNED_ROOT, _PINNED_ID
    _PIN_CHECKED = False
    _PINNED_ROOT = None
    _PINNED_ID = ""


def physical_launch_root(script: Path) -> Path:
    """Release root for a launcher path. Symlinks such as ``current`` are resolved once."""
    return script.expanduser().resolve().parents[1]


def pinned_release_root() -> Path | None:
    """Physical release directory fixed for this process.

    The value is read once from ``YETI_RELEASE_ROOT``. Later changes to that
    variable, and any later target of ``runtime/current``, are ignored.
    """
    global _PIN_CHECKED, _PINNED_ROOT, _PINNED_ID
    if not _PIN_CHECKED:
        _PIN_CHECKED = True
        raw = os.environ.get("YETI_RELEASE_ROOT", "").strip()
        if raw:
            root = Path(raw).expanduser()
            if root.is_symlink():
                raise RuntimeError(
                    "YETI_RELEASE_ROOT must be the physical release directory, not current"
                )
            _PINNED_ROOT = root
            _PINNED_ID = os.environ.get("YETI_RELEASE_ID", "").strip()
    return _PINNED_ROOT


def pinned_release_id() -> str:
    pinned_release_root()
    if _PINNED_ID:
        return _PINNED_ID
    root = _PINNED_ROOT
    if root is None:
        return ""
    manifest = _read_manifest(root / MANIFEST_NAME)
    return str(manifest.get("release_id") or "")


def _sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _monitored(root: Path) -> list[Path]:
    found: list[Path] = []
    for relative in MONITORED_ROOTS:
        base = root / relative
        if not base.exists():
            continue
        files = [base] if base.is_file() else sorted(base.rglob("*"))
        for path in files:
            if not path.is_file():
                continue
            if any(part in _SKIP_PARTS for part in path.parts):
                continue
            if path.suffix not in MONITORED_SUFFIXES:
                continue
            found.append(path)
    return found


def build_manifest(root: Path, release_id: str) -> dict[str, Any]:
    """SHA-256 of every monitored file. Git is not consulted."""
    files: dict[str, str] = {}
    for path in _monitored(root):
        files[str(path.relative_to(root))] = _sha256(path)
    return {
        "schema_version": SCHEMA_VERSION,
        "release_id": release_id,
        "release_root": str(root),
        "git_required": False,
        "files": files,
    }


def write_manifest(root: Path, release_id: str) -> Path:
    payload = build_manifest(root, release_id)
    dest = root / MANIFEST_NAME
    dest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def manifest_source_files(root: Path | None = None) -> dict[str, str] | None:
    """Live hashes for a pinned release. None when this process is not a release.

    The map covers the manifest and any monitored file added after publish.
    A missing file is an empty hash. Absence of ``.git`` does not skip the check.
    """
    pinned = root if root is not None else pinned_release_root()
    if pinned is None:
        return None
    manifest = _read_manifest(pinned / MANIFEST_NAME)
    published = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    live: dict[str, str] = {}
    if not published:
        live[MANIFEST_NAME] = ""
    for rel in published:
        live[str(rel)] = _sha256(pinned / str(rel))
    for path in _monitored(pinned):
        rel = str(path.relative_to(pinned))
        if rel not in live:
            live[rel] = _sha256(path)
    return live


def release_package_inside(package: Path) -> bool:
    """True when this process is not a release, or the package is inside the pinned root."""
    root = pinned_release_root()
    if root is None:
        return True
    try:
        package.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def default_state_root() -> Path:
    override = os.environ.get("YETI_RUNTIME_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "yeti-mcp" / "state"


_INSTALLATION_CACHE: dict[str, str] = {}


def reset_installation_cache_for_tests() -> None:
    _INSTALLATION_CACHE.clear()


def read_installation_id(state_root: Path | None = None) -> str:
    """Return the installation id. Does not create a file or a scope.

    The first successful read for a state directory is kept for this process.
    """
    root = state_root if state_root is not None else default_state_root()
    key = str(root)
    cached = _INSTALLATION_CACHE.get(key)
    if cached:
        return cached
    path = root / INSTALLATION_NAME
    if not path.is_file():
        raise FileNotFoundError(f"installation id is missing: {path}")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"installation id file is unreadable: {path}") from exc
    if not isinstance(body, dict):
        raise ValueError(f"installation id file is unreadable: {path}")
    found = str(body.get("installation_id") or "").strip()
    if not found:
        raise ValueError(f"installation id file is unreadable: {path}")
    _INSTALLATION_CACHE[key] = found
    return found


def initialize_installation(state_root: Path | None = None, installation: str | None = None) -> str:
    """Create installation.json once. A later call returns the existing id."""
    root = state_root if state_root is not None else default_state_root()
    path = root / INSTALLATION_NAME
    if path.is_file():
        return read_installation_id(root)
    from uuid import uuid4

    created = str(installation or "").strip() or uuid4().hex
    root.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "installation_id": created,
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _INSTALLATION_CACHE[str(root)] = created
    return created


def installation_id(state_root: Path | None = None, *, expected: str | None = None) -> str:
    """Identifier for this machine's YETI state. It does not follow a release path."""
    root = state_root if state_root is not None else default_state_root()
    path = root / INSTALLATION_NAME
    if path.is_file():
        found = read_installation_id(root)
        if expected and found != expected:
            raise RuntimeError(f"{path} installation_id is {found}, not {expected}")
        return found
    from uuid import uuid4

    created = expected or uuid4().hex
    root.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "installation_id": created,
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return created


def _copy_tree(source: Path, dest: Path) -> dict[str, int]:
    copied = 0
    present = 0
    conflicts = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.name in {".lock"}:
            continue
        relative = path.relative_to(source)
        target = dest / relative
        data = path.read_bytes()
        if target.is_file():
            if target.read_bytes() == data:
                present += 1
                continue
            conflicts += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        copied += 1
    return {"copied": copied, "already_present": present, "conflicts": conflicts}


def migrate_task_scope(
    old_scope: Path,
    state_root: Path,
    *,
    installation: str | None = None,
) -> dict[str, Any]:
    """Copy one scope into the installation store.

    The source directory is only read. Files already present with the same
    bytes are left in place. A different destination file is reported and not
    replaced. The source is not deleted.
    """
    chosen = installation_id(state_root, expected=installation) if installation else installation_id(state_root)
    dest = state_root / "records" / chosen
    before = sorted(str(path.relative_to(old_scope)) for path in old_scope.rglob("*") if path.is_file())
    counts = _copy_tree(old_scope, dest) if old_scope.is_dir() else {
        "copied": 0, "already_present": 0, "conflicts": 0,
    }
    after_source = sorted(
        str(path.relative_to(old_scope)) for path in old_scope.rglob("*") if path.is_file()
    )
    return {
        "installation_id": chosen,
        "source": str(old_scope),
        "destination": str(dest),
        "source_preserved": before == after_source,
        "source_files": len(after_source),
        **counts,
    }


def read_archived_task(old_scope: Path, task_id: str) -> dict[str, Any] | None:
    """Read one historical task from the old scope. Nothing is written."""
    path = old_scope / "tasks" / f"{task_id}.json"
    if not path.is_file():
        return None
    body = json.loads(path.read_text(encoding="utf-8"))
    return body if isinstance(body, dict) else None


def publish_tree(source: Path, dest: Path, release_id: str) -> Path:
    """Copy ``source`` into a new release directory and write its manifest.

    ``dest`` must not already exist. ``.git`` and virtualenvs are not copied.
    """
    if dest.exists():
        raise FileExistsError(dest)
    dest.mkdir(parents=True)

    def ignore(_directory: str, names: list[str]) -> set[str]:
        skip = {".git", ".venv", "__pycache__", ".pytest_cache", ".DS_Store"}
        return {name for name in names if name in skip}

    for child in source.iterdir():
        target = dest / child.name
        if child.name in {".git", ".venv"}:
            continue
        if child.is_dir():
            shutil.copytree(child, target, ignore=ignore, symlinks=False)
        elif child.is_file():
            shutil.copy2(child, target)
    write_manifest(dest, release_id)
    (dest / "RELEASE.json").write_text(
        json.dumps(
            {
                "name": "YETI-MCP",
                "release_id": release_id,
                "git_required": False,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return dest
