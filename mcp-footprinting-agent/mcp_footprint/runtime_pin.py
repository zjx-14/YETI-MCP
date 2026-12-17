"""Layered identity for source, Python, config, containers, and remote pins.

The process snapshot stores these facts at import. Later checks compare the
same facts. Dataset files and container image blobs are not hashed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

import yaml

_PACKAGE = Path(__file__).resolve().parent
_AGENT = _PACKAGE.parent
_REPO = _AGENT.parent
_LOCK = _AGENT / "requirements-runtime-core.lock"
_IMAGE_LOCK = _AGENT / "registry" / "image-lock.yaml"
_SOURCE_ROOTS = (
    "mcp-footprinting-agent/mcp_footprint",
    "mcp-footprinting-agent/config",
    "mcp-footprinting-agent/registry",
    "mcp-footprinting-agent/runtime",
)
_SOURCE_SUFFIXES = {".py", ".yaml", ".yml", ".sh", ".toml"}
_MAX_SOURCE_BYTES = 256 * 1024
# Re-read from disk on each lookup. An edit is not a new loaded module.
_RELOADABLE_CATALOGS = {
    "mcp-footprinting-agent/config/download.yaml",
}
_REMOTE_SCRIPTS = (
    "mcp-footprinting-agent/runtime/mcp_execution_entry.sh",
)
_DIRECT = ("mcp", "PyYAML")
_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_OBSERVATION: dict[str, Any] | None = None


def record_remote_observation(
    *,
    pipeline_commit: str = "",
    pipeline_repo: str = "",
    pipeline_dirty: bool = False,
) -> None:
    """Record one remote pipeline probe. A disagreement fail-closes later work."""
    global _OBSERVATION
    _OBSERVATION = {
        "pipeline_commit": str(pipeline_commit or "").strip(),
        "pipeline_repo": str(pipeline_repo or "").strip(),
        "pipeline_dirty": bool(pipeline_dirty),
    }


def clear_remote_observation_for_tests() -> None:
    global _OBSERVATION
    _OBSERVATION = None


def capture_layers() -> dict[str, Any]:
    """Facts that can be read locally. Remote probes stay empty until recorded."""
    public = _public_config()
    installed = _installed()
    lock_entries = _lock_entries()
    digests = _image_digests()
    return {
        "python_version": _python_version(),
        "venv_prefix": _venv_prefix(),
        "pyvenv_sha256": _sha256(Path(_venv_prefix()) / "pyvenv.cfg"),
        "dependencies_sha256": _sha_text("\n".join(installed)),
        "lock_sha256": _sha256(_LOCK),
        "lock_matches_installed": _lock_matches(installed, lock_entries),
        "source_files": _source_files(),
        "effective_sha256": _sha_text(_canonical(public)),
        "effective": public,
        "container_lock_sha256": _sha256(_IMAGE_LOCK),
        "container_digests": digests,
        "selected_digests": _selected_digests(),
        "remote": {
            "pipeline_repo": public.get("pipeline_repo", ""),
            "pipeline_commit": public.get("pipeline_commit", ""),
            "drivers_dir": public.get("drivers_dir", ""),
            "runs_root": public.get("runs_root", ""),
            "containers_dir": public.get("containers_dir", ""),
            "scripts": {
                rel: _sha256(_REPO / rel) for rel in _REMOTE_SCRIPTS
            },
        },
        "remote_observation": None if _OBSERVATION is None else dict(_OBSERVATION),
    }


def layer_changes(start: dict[str, Any] | None, live: dict[str, Any] | None) -> list[dict[str, str]]:
    """Differences a protected call must reject. Missing snapshots add nothing."""
    if not isinstance(start, dict) or not isinstance(live, dict):
        return []
    changes: list[dict[str, str]] = []

    def add(item: str, layer: str, before: Any, after: Any, detail: str) -> None:
        if before == after:
            return
        changes.append({
            "item": item,
            "layer": layer,
            "startup": _short(before),
            "current": _short(after),
            "loaded": "startup bytes; a disk change is not reloaded",
            "detail": detail,
        })

    add(
        "python:version", "python",
        start.get("python_version", ""), live.get("python_version", ""),
        "Python version changed",
    )
    add(
        "python:venv", "python",
        start.get("venv_prefix", ""), live.get("venv_prefix", ""),
        "virtualenv prefix changed",
    )
    add(
        "python:pyvenv", "python",
        start.get("pyvenv_sha256", ""), live.get("pyvenv_sha256", ""),
        "pyvenv.cfg changed; the process was not recreated",
    )
    add(
        "python:dependencies", "python",
        start.get("dependencies_sha256", ""), live.get("dependencies_sha256", ""),
        "installed direct dependency versions changed",
    )
    add(
        "python:lock", "python",
        start.get("lock_sha256", ""), live.get("lock_sha256", ""),
        "runtime core lock changed",
    )
    if live.get("lock_matches_installed") is False:
        add(
            "python:lock", "python",
            "lock matches installed direct dependencies",
            "installed direct dependencies do not match requirements.lock",
            "dependency lock does not describe the interpreter that is running",
        )
    add(
        "config:effective", "config",
        start.get("effective_sha256", ""), live.get("effective_sha256", ""),
        "effective site configuration changed and was not reloaded",
    )
    add(
        "container:lock", "container",
        start.get("container_lock_sha256", ""), live.get("container_lock_sha256", ""),
        "image lock file changed",
    )
    add(
        "container:digest", "container",
        _canonical(start.get("container_digests") or {}),
        _canonical(live.get("container_digests") or {}),
        "pinned image digest changed",
    )
    add(
        "container:selected", "container",
        _canonical(start.get("selected_digests") or []),
        _canonical(live.get("selected_digests") or []),
        "site-selected image digest changed",
    )
    before_files = start.get("source_files") or {}
    after_files = live.get("source_files") or {}
    for rel in sorted(set(before_files) | set(after_files)):
        before = before_files.get(rel, "")
        after = after_files.get(rel, "")
        if before == after:
            continue
        if before and not after and _source_bytes_match(rel, before):
            continue
        add(
            f"source:{rel}", "source",
            before, after,
            "tracked or untracked source identity changed; loaded modules were not replaced",
        )
    before_remote = start.get("remote") or {}
    after_remote = live.get("remote") or {}
    add(
        "remote:pipeline_repo", "remote",
        before_remote.get("pipeline_repo", ""), after_remote.get("pipeline_repo", ""),
        "configured pipeline repository changed",
    )
    add(
        "remote:pipeline_commit", "remote",
        before_remote.get("pipeline_commit", ""), after_remote.get("pipeline_commit", ""),
        "configured pipeline commit pin changed",
    )
    add(
        "remote:drivers_dir", "remote",
        before_remote.get("drivers_dir", ""), after_remote.get("drivers_dir", ""),
        "configured remote drivers directory changed",
    )
    before_scripts = before_remote.get("scripts") or {}
    after_scripts = after_remote.get("scripts") or {}
    for rel in sorted(set(before_scripts) | set(after_scripts)):
        add(
            f"remote:script:{Path(rel).name}", "remote",
            before_scripts.get(rel, ""), after_scripts.get(rel, ""),
            "execution script bytes changed",
        )
    expected = before_remote
    observed = live.get("remote_observation")
    if isinstance(observed, dict):
        if observed.get("pipeline_dirty"):
            add(
                "remote:pipeline_dirty", "remote",
                "clean", "dirty",
                "remote pipeline checkout is dirty",
            )
        seen_repo = str(observed.get("pipeline_repo") or "")
        pinned_repo = str(expected.get("pipeline_repo") or "")
        if seen_repo and pinned_repo and seen_repo != pinned_repo:
            add(
                "remote:pipeline_repo", "remote",
                pinned_repo, seen_repo,
                "remote pipeline path does not match the startup pin",
            )
        seen_commit = str(observed.get("pipeline_commit") or "")
        pinned_commit = str(expected.get("pipeline_commit") or "")
        if seen_commit and pinned_commit and not _same_commit(pinned_commit, seen_commit):
            add(
                "remote:pipeline_commit", "remote",
                pinned_commit, seen_commit,
                "remote pipeline commit does not match the startup pin",
            )
    return changes


def layer_report(facts: dict[str, Any]) -> dict[str, Any]:
    """Bounded public view. It omits environment variables and file contents."""
    remote = facts.get("remote") or {}
    return {
        "source": {
            "extra_files": sorted((facts.get("source_files") or {})),
        },
        "python": {
            "version": facts.get("python_version", ""),
            "venv_prefix": facts.get("venv_prefix", ""),
            "dependencies_sha256": facts.get("dependencies_sha256", ""),
            "lock_sha256": facts.get("lock_sha256", ""),
            "lock_matches_installed": bool(facts.get("lock_matches_installed")),
        },
        "config": {
            "effective_sha256": facts.get("effective_sha256", ""),
            "effective": dict(facts.get("effective") or {}),
        },
        "container": {
            "lock_sha256": facts.get("container_lock_sha256", ""),
            "digest_count": len(facts.get("container_digests") or {}),
            "selected_digests": list(facts.get("selected_digests") or []),
        },
        "remote": {
            "pipeline_repo": remote.get("pipeline_repo", ""),
            "pipeline_commit": remote.get("pipeline_commit", ""),
            "drivers_dir": remote.get("drivers_dir", ""),
            "runs_root": remote.get("runs_root", ""),
            "scripts": dict(remote.get("scripts") or {}),
            "probed": facts.get("remote_observation") is not None,
        },
    }


def _venv_prefix() -> str:
    return str(Path(sys.prefix).resolve())


def _python_version() -> str:
    return sys.version.split()[0]


def _public_config() -> dict[str, str]:
    raw = os.environ.get("FOOTPRINT_MCP_CONFIG", "").strip()
    path = Path(raw).expanduser() if raw else None
    data: dict[str, Any] = {}
    if path is not None and path.is_file():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, yaml.YAMLError):
            data = {}
    execution = data.get("execution") if isinstance(data.get("execution"), dict) else {}
    paths = data.get("paths") if isinstance(data.get("paths"), dict) else {}
    repo = str(paths.get("pipeline_repo") or "")
    commit = str(paths.get("pipeline_commit") or "").strip()
    if not commit:
        commit = os.environ.get("FOOTPRINT_MCP_PIPELINE_COMMIT", "").strip()
    if not commit:
        commit = _commit_from_path(repo)
    return {
        "mode": str(execution.get("mode") or ""),
        "ssh_host": str(execution.get("ssh_host") or ""),
        "scheduler": str(execution.get("scheduler") or ""),
        "container_runtime": str(execution.get("container_runtime") or ""),
        "containers_dir": str(execution.get("containers_dir") or ""),
        "runs_root": str(paths.get("runs_root") or ""),
        "pipeline_repo": repo,
        "pipeline_repo_staged": str(paths.get("pipeline_repo_staged") or ""),
        "drivers_dir": str(paths.get("drivers_dir") or ""),
        "pipeline_commit": commit,
    }


def _commit_from_path(path: str) -> str:
    suffix = Path(path).name.rsplit("-", 1)[-1] if path else ""
    return suffix if _COMMIT.fullmatch(suffix) else ""


def _same_commit(pinned: str, seen: str) -> bool:
    left = pinned.lower()
    right = seen.lower()
    return left == right or left.startswith(right) or right.startswith(left)


def _installed() -> list[str]:
    lines: list[str] = []
    for name in _lock_entries():
        try:
            lines.append(f"{name}=={metadata.version(name)}")
        except metadata.PackageNotFoundError:
            lines.append(f"{name}==missing")
    return lines


def _lock_entries() -> dict[str, str]:
    if not _LOCK.is_file():
        return {}
    found: dict[str, str] = {}
    try:
        text = _LOCK.read_text(encoding="utf-8")
    except OSError:
        return {}
    for line in text.splitlines():
        body = line.split("#", 1)[0].strip()
        if "==" not in body:
            continue
        name, ver = body.split("==", 1)
        found[name.strip()] = ver.strip()
    return found


def _lock_matches(installed: list[str], entries: dict[str, str]) -> bool:
    if not entries:
        return False
    current = {name.lower().replace("_", "-"): ver for name, ver in (line.split("==", 1) for line in installed)}
    if any(name not in entries for name in _DIRECT):
        return False
    return all(current.get(name.lower().replace("_", "-")) == ver for name, ver in entries.items())


def _image_digests() -> dict[str, str]:
    if not _IMAGE_LOCK.is_file():
        return {}
    try:
        loaded = yaml.safe_load(_IMAGE_LOCK.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    images = loaded.get("images") if isinstance(loaded, dict) else None
    if not isinstance(images, dict):
        return {}
    digests: dict[str, str] = {}
    for name, row in images.items():
        if isinstance(row, dict):
            digests[str(name)] = str(row.get("image_digest") or "")
    return digests


def _selected_digests() -> list[str]:
    raw = os.environ.get("FOOTPRINT_MCP_CONFIG", "").strip()
    if not raw:
        return []
    path = Path(raw).expanduser()
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError:
        return []
    return sorted(set(_DIGEST.findall(text)))


def _identity_root() -> Path:
    """Directory whose monitored files define this process.

    A pinned release root wins. It is not resolved through ``runtime/current``.
    """
    from .runtime_release import pinned_release_root

    pinned = pinned_release_root()
    return pinned if pinned is not None else _REPO


def _source_bytes_match(rel: str, previous: str) -> bool:
    """True when a file left the monitored set without its bytes changing."""
    full = _identity_root() / rel
    try:
        if not full.is_file() or full.stat().st_size > _MAX_SOURCE_BYTES:
            return False
    except OSError:
        return False
    return _sha256(full) == previous


def _source_files() -> dict[str, str]:
    from .runtime_release import manifest_source_files

    published = manifest_source_files()
    if published is not None:
        return published
    listed = _git([
        "status", "--porcelain", "--untracked-files=all",
        "--", *_SOURCE_ROOTS,
    ])
    found: dict[str, str] = {}
    for line in listed.splitlines():
        path = _porcelain_path(line)
        if path is None or not _source_name(path):
            continue
        full = _REPO / path
        try:
            if full.is_file() and full.stat().st_size <= _MAX_SOURCE_BYTES:
                found[path] = _sha256(full)
            elif not full.is_file():
                found[path] = ""
        except OSError:
            found[path] = ""
    return found


def _porcelain_path(line: str) -> str | None:
    if len(line) < 4:
        return None
    path = line[3:].strip()
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path or None


def _source_name(path: str) -> bool:
    if path in _RELOADABLE_CATALOGS or "__pycache__" in path.split("/"):
        return False
    return Path(path).suffix in _SOURCE_SUFFIXES


def _git(args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(_REPO), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout


def _sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _short(value: Any) -> str:
    return value if isinstance(value, str) else _canonical(value)
