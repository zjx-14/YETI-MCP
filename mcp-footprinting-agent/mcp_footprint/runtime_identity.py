"""Read-only identity of the running MCP process.

Fingerprints are taken when this module is imported. A later call compares
those hashes with the files currently on disk. Python does not reload a
changed module, so a disk hash that differs from the startup hash means the
process is still running the startup bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

from .runtime_pin import capture_layers, layer_changes, layer_report

_PACKAGE = Path(__file__).resolve().parent


def resolve_checkout(package: Path, workdir: str | None) -> Path:
    """Use the launching checkout when its package link is this file.

    A demo environment keeps its own git root, data, and virtualenv, and links
    ``mcp_footprint`` at the shared source. The process is that environment,
    not the directory the link points at.
    """
    source = package.parents[1]
    text = (workdir or "").strip()
    if not text:
        return source
    root = Path(text).expanduser()
    try:
        linked = (root / "mcp-footprinting-agent" / "mcp_footprint").resolve()
        root = root.resolve()
    except OSError:
        return source
    if linked != package.resolve():
        return source
    return root


def checkout_root() -> Path:
    from .runtime_release import pinned_release_root

    pinned = pinned_release_root()
    if pinned is not None:
        return pinned
    return resolve_checkout(_PACKAGE, os.environ.get("FOOTPRINT_MCP_WORKDIR", ""))


_REPO = checkout_root()
_KEY_MODULES = (
    "__init__.py",
    "server.py",
    "independent_caller.py",
    "execution_probe.py",
    "pipeline_readiness.py",
    "config.py",
    "mcp_datasets.py",
    "mcp_preparation.py",
    "executor.py",
    "readiness.py",
    "workdir.py",
    "runtime_identity.py",
    "runtime_guard.py",
    "runtime_pin.py",
    "figure_render.py",
    "figure_plan.py",
    "derived_resources.py",
)
# Qualnames whose __file__ is the loaded module, not the file now on disk.
_LOADED_MODULES = (
    "mcp_footprint",
    "mcp_footprint.config",
    "mcp_footprint.server",
    "mcp_footprint.executor",
    "mcp_footprint.readiness",
    "mcp_footprint.workdir",
    "mcp_footprint.runtime_identity",
    "mcp_footprint.mcp_datasets",
    "mcp_footprint.mcp_preparation",
    "mcp_footprint.runtime_guard",
    "mcp_footprint.runtime_pin",
    "mcp_footprint.figure_render",
    "mcp_footprint.derived_resources",
)
# Short labels only. The public report must not echo the variable names.
_ENV_SOURCES = {
    "config": "FOOTPRINT_MCP_CONFIG",
    "workdir": "FOOTPRINT_MCP_WORKDIR",
    "runs_root": "FOOTPRINT_MCP_RUNS_ROOT",
    "mode": "FOOTPRINT_MCP_MODE",
    "ssh_host": "FOOTPRINT_MCP_SSH_HOST",
    "executor_id": "FOOTPRINT_MCP_EXECUTOR_ID",
    "scheduler": "FOOTPRINT_MCP_SCHEDULER",
    "container_runtime": "FOOTPRINT_MCP_CONTAINER_RUNTIME",
    "pythonpath": "PYTHONPATH",
}
LOADED_NOTE = "startup bytes; a disk change is not reloaded"
GIT_NOTE = (
    "Git metadata is diagnostic only. A missing or changed HEAD, branch, or "
    "worktree status does not establish that the running code is trusted."
)
_DYNAMIC_SKIP = {"__pycache__", ".venv", "tests"}
# Relative roots under the checkout whose product files may first-load after seal.
# Authorization is by verified path + matching disk hash, not by module-name lists.
_AUTHORIZED_DYNAMIC_ROOTS = (
    "mcp-footprinting-agent/drivers",
)
# rel posix path → expected sha256 frozen at seal (manifest and/or disk scan).
_SEAL_DYNAMIC_INVENTORY: dict[str, str] = {}
_LATCH: list[dict[str, str]] | None = None
_SEALED = False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _fingerprint(name: str) -> dict[str, str]:
    path = _PACKAGE / name
    return {"path": str(path), "sha256": _sha256(path) if path.is_file() else ""}


def _env_snapshot() -> dict[str, str]:
    return {
        label: os.environ.get(name, "")
        for label, name in _ENV_SOURCES.items()
    }


def _is_dynamic_execution_file(path: Path) -> bool:
    """A non-package file this process actually imported from the agent tree."""
    if path.suffix != ".py":
        return False
    try:
        resolved = path.resolve()
    except OSError:
        return False
    try:
        resolved.relative_to(_PACKAGE.resolve())
        return False
    except (OSError, ValueError):
        pass
    try:
        resolved.relative_to(_REPO.resolve() / "mcp-footprinting-agent")
    except (OSError, ValueError):
        return False
    return not any(part in _DYNAMIC_SKIP for part in resolved.parts)


def _dynamic_rel_under_repo(path: Path) -> str | None:
    """Return checkout-relative posix path when ``path`` is a trusted driver file.

    Resolves symlinks. A link whose target escapes the checkout returns None.
    """
    try:
        resolved = path.resolve()
        repo = _REPO.resolve()
        rel = resolved.relative_to(repo)
    except (OSError, ValueError):
        return None
    if any(part in _DYNAMIC_SKIP for part in rel.parts):
        return None
    if resolved.suffix != ".py" or not resolved.is_file():
        return None
    text = rel.as_posix()
    for root in _AUTHORIZED_DYNAMIC_ROOTS:
        if text == root or text.startswith(root.rstrip("/") + "/"):
            return text
    return None


def _authorized_product_dynamic_path(path: Path) -> bool:
    """True when ``path`` resolves to a product driver file in this checkout."""
    return _dynamic_rel_under_repo(path) is not None


def _scan_authorized_dynamic_files() -> dict[str, str]:
    """Hash every ``.py`` under authorized roots currently on disk."""
    found: dict[str, str] = {}
    try:
        repo = _REPO.resolve()
    except OSError:
        return found
    for root in _AUTHORIZED_DYNAMIC_ROOTS:
        base = repo / root
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if any(part in _DYNAMIC_SKIP for part in path.parts):
                continue
            if path.is_symlink():
                # Only accept when the resolved target stays under the same root.
                rel = _dynamic_rel_under_repo(path)
                if rel is None:
                    continue
                digest = _sha256(path.resolve())
            else:
                try:
                    rel = path.resolve().relative_to(repo).as_posix()
                except (OSError, ValueError):
                    continue
                digest = _sha256(path)
            if digest:
                found[rel] = digest
    return found


def _manifest_dynamic_inventory() -> dict[str, str]:
    """Ship digests from a release manifest under authorized roots, when one is present."""
    path = _REPO / "docs" / "release" / "SYNC_MANIFEST.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    found: dict[str, str] = {}
    for entry in data.get("files") or []:
        if not isinstance(entry, dict) or not entry.get("ship"):
            continue
        rel = str(entry.get("path") or "").replace("\\", "/").strip()
        digest = str(entry.get("sha256") or "").strip().lower()
        if not rel.endswith(".py") or not digest:
            continue
        if not any(
            rel == root or rel.startswith(root.rstrip("/") + "/")
            for root in _AUTHORIZED_DYNAMIC_ROOTS
        ):
            continue
        found[rel] = digest
    return found


def capture_seal_dynamic_inventory() -> dict[str, str]:
    """Freeze the authorized dynamic file set at seal time.

    Use a release manifest ship list when one is present and non-empty for
    authorized roots. Otherwise scan the trusted driver trees on disk. Every
    adopted post-seal load must match this inventory path and SHA.
    """
    global _SEAL_DYNAMIC_INVENTORY
    from_manifest = _manifest_dynamic_inventory()
    on_disk = _scan_authorized_dynamic_files()
    if from_manifest:
        # Manifest is authoritative: only listed paths, and only when disk SHA
        # still matches the published digest (refuse silently drifted files).
        inventory = {
            rel: digest
            for rel, digest in from_manifest.items()
            if on_disk.get(rel) == digest
        }
    else:
        inventory = dict(on_disk)
    _SEAL_DYNAMIC_INVENTORY = inventory
    return dict(inventory)


def _may_adopt_post_seal_dynamic(row: dict[str, str]) -> bool:
    """Authorize a first post-seal dynamic load.

    Requires all of: trusted resolved path, presence in the seal inventory
    (release manifest and/or seal-time disk scan), reported SHA == disk SHA ==
    inventory expected SHA. A new file under ``drivers/`` that was not sealed
    is refused even when its self-hash is consistent.
    """
    raw = str(row.get("path") or "")
    reported = str(row.get("sha256") or "").strip().lower()
    if not raw or not reported:
        return False
    try:
        path = Path(raw)
    except OSError:
        return False
    rel = _dynamic_rel_under_repo(path)
    if rel is None:
        return False
    expected = str(_SEAL_DYNAMIC_INVENTORY.get(rel) or "").strip().lower()
    if not expected:
        return False
    try:
        disk = _sha256(path.resolve()).strip().lower()
    except OSError:
        return False
    return bool(disk) and disk == reported == expected


def adopt_authorized_dynamic_loads(snap: dict[str, Any] | None = None) -> list[str]:
    """Fold newly observed inventory-backed product drivers into the baseline.

    Returns the module names that were adopted. Unauthorized new loads are left
    for ``_dynamic_changes`` to report as drift.
    """
    baseline = _START if snap is None else snap
    if baseline is not _START:
        return []
    live = _dynamic_loaded()
    started = baseline.setdefault("dynamic", {})
    adopted: list[str] = []
    for name, row in live.items():
        if name in started:
            continue
        if not _may_adopt_post_seal_dynamic(row):
            continue
        started[name] = {"path": row["path"], "sha256": row["sha256"]}
        adopted.append(name)
    return adopted


def _remember_dynamic(found: dict[str, dict[str, str]], module: object) -> None:
    raw = getattr(module, "__file__", None)
    if not raw:
        return
    try:
        path = Path(raw).resolve()
    except OSError:
        return
    if not _is_dynamic_execution_file(path):
        return
    name = str(getattr(module, "__name__", "") or path.stem)
    found[name] = {"path": str(path), "sha256": _sha256(path)}


def _dynamic_loaded() -> dict[str, dict[str, str]]:
    """Files executed with importlib and kept on a package module.

    ``spec.loader.exec_module`` does not register the module in ``sys.modules``.
    """
    found: dict[str, dict[str, str]] = {}
    package_modules: list[ModuleType] = []
    for module in list(sys.modules.values()):
        if not isinstance(module, ModuleType):
            continue
        _remember_dynamic(found, module)
        qualname = str(getattr(module, "__name__", ""))
        if qualname == "mcp_footprint" or qualname.startswith("mcp_footprint."):
            package_modules.append(module)
    for module in package_modules:
        for value in list(vars(module).values()):
            if isinstance(value, ModuleType):
                _remember_dynamic(found, value)
    return found


def _loaded_modules() -> dict[str, str]:
    found: dict[str, str] = {}
    for name in _LOADED_MODULES:
        module = sys.modules.get(name)
        raw = getattr(module, "__file__", "") if module is not None else ""
        if not raw:
            found[name] = ""
            continue
        try:
            found[name] = str(Path(raw).resolve())
        except OSError:
            found[name] = str(raw)
    for name, row in _dynamic_loaded().items():
        found[name] = row["path"]
    return found


def _capture_startup() -> dict[str, Any]:
    """Snapshot taken when this module is imported.

    Tests pass their own snapshot into ``runtime_identity`` so a drift check
    does not depend on mutating the real process snapshot. Nothing in the
    tool path assigns this result back over the process snapshot.
    """
    git = _git_metadata()
    return {
        "runtime_id": uuid.uuid4().hex,
        "started": time.time(),
        "repository": str(_REPO),
        "package": str(_PACKAGE),
        "python": str(Path(sys.executable).resolve()),
        "cwd": str(Path.cwd().resolve()),
        "modules": {name: _fingerprint(name) for name in _KEY_MODULES},
        "loaded": _loaded_modules(),
        "dynamic": _dynamic_loaded(),
        "head": git["head"],
        "branch": git["branch"],
        "detached": git["detached"],
        "dirty": git["dirty"],
        "git_available": git["available"],
        "site": _site_yaml(),
        "env": _env_snapshot(),
        "layers": capture_layers(),
    }


def _release_metadata() -> dict[str, Any]:
    """Version from RELEASE.json. Git is not consulted."""
    path = _REPO / "RELEASE.json"
    if not path.is_file():
        return {"present": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"present": False}
    if not isinstance(data, dict):
        return {"present": False}
    return {
        "present": True,
        "version": data.get("version"),
        "source_commit": data.get("source_commit"),
        "git_required": False,
    }


def _git_run(args: list[str]) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(_REPO), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    if result.returncode != 0:
        return False, ""
    return True, result.stdout.strip()


def _git(args: list[str]) -> str:
    ok, text = _git_run(args)
    return text if ok else ""


def _git_metadata() -> dict[str, Any]:
    ok_head, head = _git_run(["rev-parse", "HEAD"])
    ok_branch, branch = _git_run(["branch", "--show-current"])
    ok_status, status = _git_run(["status", "--porcelain", "--untracked-files=no"])
    available = ok_head and ok_branch and ok_status
    return {
        "available": available,
        "head": head if ok_head else "",
        "branch": branch if ok_branch else "",
        "detached": bool(ok_head and ok_branch and head and not branch),
        "dirty": [line for line in status.splitlines() if line] if ok_status else [],
        "trust_source": False,
        "note": GIT_NOTE,
    }


def _site_yaml() -> dict[str, str]:
    raw = os.environ.get("FOOTPRINT_MCP_CONFIG", "").strip()
    path = Path(raw).expanduser() if raw else None
    resolved = str(path.resolve()) if path is not None else ""
    return {
        "path": resolved,
        "sha256": _sha256(path.resolve()) if path is not None and path.is_file() else "",
    }


_START = _capture_startup()


def _path_mismatch() -> list[str]:
    """Paths that are not the checkout this package was loaded from."""
    mismatch: list[str] = []
    expected = _REPO / "mcp-footprinting-agent" / "mcp_footprint"
    try:
        same_package = expected.resolve() == _PACKAGE.resolve()
    except OSError:
        same_package = False
    if not same_package:
        mismatch.append("package")
    if Path(os.getcwd()).resolve() != _REPO:
        mismatch.append("cwd")
    return mismatch


def _change(
    item: str,
    startup: str,
    current: str,
    *,
    detail: str,
    layer: str,
) -> dict[str, str]:
    return {
        "item": item,
        "layer": layer,
        "startup": startup,
        "current": current,
        "loaded": LOADED_NOTE,
        "detail": detail,
    }


def _live_current() -> dict[str, Any]:
    """Disk and process facts as they are now. This is not a new startup snapshot."""
    git = _git_metadata()
    return {
        "repository": str(_REPO),
        "package": str(_PACKAGE),
        "python": str(Path(sys.executable).resolve()),
        "cwd": str(Path.cwd().resolve()),
        "head": git["head"],
        "branch": git["branch"],
        "detached": git["detached"],
        "dirty": git["dirty"],
        "git_available": git["available"],
        "site": _site_yaml(),
        "env": _env_snapshot(),
        "loaded": _loaded_modules(),
        "dynamic": _dynamic_loaded(),
        "layers": capture_layers(),
    }


def _changes_against(snap: dict[str, Any], live: dict[str, Any]) -> list[dict[str, str]]:
    """Differences from the frozen snapshot. Disk hashes are not loaded code."""
    changes: list[dict[str, str]] = []
    if snap.get("repository") and live["repository"] != snap["repository"]:
        changes.append(_change(
            "repository", snap["repository"], live["repository"],
            detail="project root changed; the loaded package was not switched",
            layer="source",
        ))
    if snap.get("package") and live.get("package") != snap["package"]:
        changes.append(_change(
            "package", snap["package"], str(live.get("package") or ""),
            detail="runtime package path changed; the loaded modules were not switched",
            layer="source",
        ))
    if not live.get("python") or (snap.get("python") and live["python"] != snap["python"]):
        changes.append(_change(
            "python", str(snap.get("python") or ""), str(live.get("python") or ""),
            detail=(
                "interpreter identity could not be confirmed"
                if not live.get("python")
                else "interpreter identity changed"
            ),
            layer="python",
        ))
    if snap.get("cwd") and live["cwd"] != snap["cwd"]:
        changes.append(_change(
            "cwd", snap["cwd"], live["cwd"],
            detail="working directory changed",
            layer="source",
        ))
    site = snap.get("site") or {}
    if site:
        now = live["site"]
        if now.get("path", "") != site.get("path", "") or now.get("sha256", "") != site.get("sha256", ""):
            kind = "removed" if site.get("path") and not now.get("sha256") else "changed"
            changes.append(_change(
                "site_yaml",
                site.get("sha256", ""),
                now.get("sha256", ""),
                detail=f"site YAML {kind}; the process config object was not reloaded",
                layer="config",
            ))
    for label, startup_value in (snap.get("env") or {}).items():
        current_value = live["env"].get(label, "")
        if current_value != startup_value:
            changes.append(_change(
                f"env:{label}",
                startup_value,
                current_value,
                detail="execution source setting changed",
                layer="config",
            ))
    for name, started in (snap.get("modules") or {}).items():
        path = Path(started["path"])
        current = _sha256(path) if path.is_file() else ""
        if path.is_file() and not current:
            changes.append(_change(
                f"module:{name}", started.get("sha256", ""), "",
                detail="source hash could not be read; identity is unconfirmed",
                layer="source",
            ))
            continue
        if current == started.get("sha256", ""):
            continue
        detail = (
            "file removed on disk; loaded module bytes are unchanged"
            if started.get("sha256") and not current
            else "disk bytes changed; Python has not reloaded this module"
        )
        changes.append(_change(
            f"module:{name}", started.get("sha256", ""), current,
            detail=detail, layer="source",
        ))
    sealed = _SEALED if snap is _START else True
    changes.extend(_dynamic_changes(snap, live, sealed=sealed))
    package = str(_PACKAGE)
    for name, started_path in (snap.get("loaded") or {}).items():
        current_path = live["loaded"].get(name, "")
        if started_path and current_path and current_path != started_path:
            changes.append(_change(
                f"loaded:{name}", started_path, current_path,
                detail="imported module path changed; this does not mean the new file is running",
                layer="source",
            ))
        elif started_path and not current_path:
            changes.append(_change(
                f"loaded:{name}", started_path, "",
                detail="imported module is no longer in this process",
                layer="source",
            ))
        elif current_path and not started_path and not current_path.startswith(package):
            if _is_dynamic_execution_file(Path(current_path)):
                continue
            changes.append(_change(
                f"loaded:{name}", "", current_path,
                detail="module was imported from outside the startup package",
                layer="source",
            ))
    changes.extend(layer_changes(snap.get("layers"), live.get("layers")))
    return changes


def _dynamic_changes(
    snap: dict[str, Any],
    live: dict[str, Any],
    *,
    sealed: bool,
) -> list[dict[str, str]]:
    """Hash and path checks for files imported from outside the package."""
    changes: list[dict[str, str]] = []
    if "dynamic" not in snap or snap.get("dynamic") is None:
        snap["dynamic"] = {}
    started_map = snap["dynamic"]
    current_map = live.get("dynamic") or {}
    for name, started in list(started_map.items()):
        now = current_map.get(name)
        if now is None:
            changes.append(_change(
                f"dynamic:{name}",
                started.get("path", ""),
                "",
                detail="dynamically loaded execution file is no longer in this process",
                layer="source",
            ))
            continue
        if not now.get("sha256"):
            changes.append(_change(
                f"dynamic:{name}",
                started.get("sha256", ""),
                "",
                detail="dynamically loaded source hash could not be read; identity is unconfirmed",
                layer="source",
            ))
            continue
        started_path = str(started.get("path") or "")
        current_path = str(now.get("path") or "")
        if current_path != started_path:
            row = _change(
                f"dynamic:{name}",
                started_path,
                current_path,
                detail="imported execution file path changed; the process will not adopt it",
                layer="source",
            )
            row["startup_path"] = started_path
            row["current_path"] = current_path
            changes.append(row)
            continue
        if now.get("sha256") != started.get("sha256"):
            row = _change(
                f"dynamic:{name}",
                started.get("sha256", ""),
                now.get("sha256", ""),
                detail="dynamically loaded execution file changed; Python has not reloaded it",
                layer="source",
            )
            row["startup_path"] = started_path
            row["current_path"] = current_path
            changes.append(row)
    if sealed:
        for name, row in current_map.items():
            if name in started_map:
                continue
            # First post-seal load only when path is in the seal inventory and
            # reported/disk/expected SHA256 all match. Module-name lists unused.
            if snap is _START and _may_adopt_post_seal_dynamic(row):
                started_map[name] = {
                    "path": row.get("path", ""),
                    "sha256": row.get("sha256", ""),
                }
                continue
            changes.append(_change(
                f"dynamic:{name}",
                "",
                row.get("path", ""),
                detail="a new execution file was loaded after startup",
                layer="source",
            ))
    return changes


def _git_view(snap: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    """Diagnostic only. HEAD, branch, and worktree status do not admit code."""
    available = bool(live.get("git_available"))
    snap_available = bool(snap.get("git_available")) if "git_available" in snap else bool(snap.get("head"))
    same = bool(
        available
        and snap_available
        and live.get("head", "") == snap.get("head", "")
        and live.get("branch", "") == snap.get("branch", "")
        and bool(live.get("detached")) == bool(snap.get("detached"))
        and list(live.get("dirty") or []) == list(snap.get("dirty") or [])
    )
    return {
        "available": available,
        "trust_source": False,
        "metadata_matches": same,
        "head_changed_since_start": (
            (not available and bool(snap.get("head")))
            or live.get("head", "") != snap.get("head", "")
        ),
        "branch_changed_since_start": live.get("branch", "") != snap.get("branch", ""),
        "detached_changed_since_start": bool(live.get("detached")) != bool(snap.get("detached")),
        "dirty_changed_since_start": list(live.get("dirty") or []) != list(snap.get("dirty") or []),
        "note": GIT_NOTE,
    }


def finalize_startup_identity() -> None:
    """Record execution files imported after this module, once.

    Freezes the authorized dynamic inventory (release manifest and/or driver
    tree scan) before sealing. Ordinary package source-byte changes stay on the
    import snapshot and do not latch. An interpreter, dependency, configuration,
    execution-identity mismatch, or a changed already-loaded dynamic file
    latches instead of adopting a new baseline.
    """
    global _LATCH, _SEALED
    if _SEALED:
        return
    capture_seal_dynamic_inventory()
    found = _changes_against(_START, _live_current())
    blocking = [row for row in found if not source_content_change(row)]
    if blocking:
        if _LATCH is None:
            _LATCH = list(blocking)
        _SEALED = True
        return
    for name, row in _dynamic_loaded().items():
        if not row.get("sha256"):
            if _LATCH is None:
                _LATCH = [_change(
                    f"dynamic:{name}",
                    "",
                    row.get("path", ""),
                    detail="dynamically loaded source hash could not be read; identity is unconfirmed",
                    layer="source",
                )]
            _SEALED = True
            return
        existing = _START["dynamic"].get(name)
        if existing is None:
            _START["dynamic"][name] = {"path": row["path"], "sha256": row["sha256"]}
            continue
        if existing.get("path") != row["path"] or existing.get("sha256") != row["sha256"]:
            same_path = existing.get("path") == row["path"]
            probe = _change(
                f"dynamic:{name}",
                existing.get("sha256", "") if same_path else str(existing.get("path") or ""),
                row.get("sha256", "") if same_path else str(row.get("path") or ""),
                detail=(
                    "dynamically loaded execution file changed before startup completed"
                    if same_path
                    else "imported execution file path changed before startup completed"
                ),
                layer="source",
            )
            probe["startup_path"] = str(existing.get("path") or "")
            probe["current_path"] = str(row.get("path") or "")
            if source_content_change(probe):
                continue
            if _LATCH is None:
                _LATCH = [probe]
            _SEALED = True
            return
    loaded = _loaded_modules()
    for name, path in loaded.items():
        previous = str(_START["loaded"].get(name) or "")
        if previous and path and previous != path:
            if _LATCH is None:
                _LATCH = [_change(
                    f"loaded:{name}",
                    previous,
                    path,
                    detail="imported module path changed before startup completed",
                    layer="source",
                )]
            _SEALED = True
            return
        if path and not previous:
            _START["loaded"][name] = path
    _SEALED = True


def clear_drift_latch_for_tests() -> None:
    """Drop the fail-closed latch. MCP tools cannot call this."""
    global _LATCH
    _LATCH = None


def adopt_loaded_identity_for_tests() -> None:
    """Use modules already imported in this test process as the startup snapshot.

    The suite loads many execution files into one interpreter. Those imports
    are not a change after an MCP server started. The snapshot object stays
    the same. A later disk, config, or identity change is still a mismatch
    and still latches.
    """
    global _SEALED
    live = _live_current()
    _START["cwd"] = live["cwd"]
    _START["python"] = live["python"]
    _START["repository"] = live["repository"]
    _START["package"] = live["package"]
    _START["site"] = dict(live["site"])
    _START["env"] = dict(live["env"])
    _START["loaded"] = dict(live["loaded"])
    _START["dynamic"] = {name: dict(row) for name, row in live["dynamic"].items()}
    _START["layers"] = live["layers"]
    _START["modules"] = {name: _fingerprint(name) for name in _KEY_MODULES}
    capture_seal_dynamic_inventory()
    _SEALED = True
    clear_drift_latch_for_tests()


def source_content_change(row: dict[str, Any]) -> bool:
    """A package source-file hash change. It is recorded and does not latch.

    Already-loaded dynamic execution files are excluded: a disk byte change or
    path move for those files stays blocking and latches. An unreadable file,
    a moved path, or a new unauthorized module also stays blocking.
    """
    item = str(row.get("item") or "")
    detail = str(row.get("detail") or "")
    if "could not be read" in detail or "unconfirmed" in detail:
        return False
    if item.startswith("source:") or item.startswith("module:"):
        return True
    # Dynamic execution files: disk/path changes latch (not soft source_disk).
    return False


def explain_drift(
    snap: dict[str, Any] | None = None,
    *,
    update_latch: bool = False,
) -> dict[str, Any]:
    """Compare one frozen snapshot with the current disk and loaded modules.

    ``update_latch`` records the first mismatch for this process. Restoring
    the files does not clear that latch and does not replace the snapshot.
    Authorized product drivers that first-load after seal are adopted into the
    process baseline before the comparison so legitimate lazy imports do not
    latch; unauthorized paths and hash mismatches still latch.
    """
    global _LATCH
    baseline = _START if snap is None else snap
    adopted: list[str] = []
    if baseline is _START and _SEALED:
        adopted = adopt_authorized_dynamic_loads(baseline)
    found = _changes_against(baseline, _live_current())
    source_disk = [row for row in found if source_content_change(row)]
    changes = [row for row in found if not source_content_change(row)]
    if update_latch and changes and _LATCH is None:
        _LATCH = list(changes)
    latched = list(_LATCH or []) if update_latch else []
    return {
        "changes": changes,
        "source_disk_changes": source_disk,
        "adopted_dynamic": adopted,
        "latched": bool(latched),
        "latched_changes": latched,
        "consistent": not changes and not latched,
        "loaded": LOADED_NOTE,
    }


def planning_runtime() -> dict[str, Any] | None:
    """Identity of this planning process. Does not mint a new id or read Git.

    The id is the one captured when this process imported the module.
    Consistency is a read of the existing snapshot and does not latch drift.
    """
    runtime_id = str(_START.get("runtime_id") or "").strip()
    if not runtime_id:
        return None
    repository = str(_START.get("repository") or "").strip() or None
    try:
        consistent = bool(explain_drift(_START, update_latch=False)["consistent"])
    except Exception:
        consistent = None
    return {
        "role": "planning",
        "runtime_id": runtime_id,
        "repository": repository,
        "runtime_consistent": consistent,
    }


def _core_lock_sha256() -> str:
    from .runtime_resolver import core_lock_sha256

    try:
        return core_lock_sha256()
    except OSError:
        return ""


def runtime_identity(*, _state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Identity and drift of this process. Does not dump the environment.

    ``_state`` is an injected snapshot for tests. The process snapshot stays
    the object created at import. A disk hash that differs from the startup
    hash means the file changed; it does not mean Python loaded the new bytes.
    """
    snap = _START if _state is None else _state
    explained = explain_drift(snap, update_latch=_state is None)
    live = _live_current()
    git = _git_view(snap, live)
    modules: list[dict[str, Any]] = []
    drifted: list[str] = []
    for name, started in snap["modules"].items():
        path = Path(started["path"])
        current = _sha256(path) if path.is_file() else ""
        changed = current != started["sha256"]
        if changed:
            drifted.append(name)
        modules.append({
            "name": name,
            "path": started["path"],
            "startup_sha256": started["sha256"],
            "disk_sha256": current,
            "disk_changed_since_start": changed,
            "loaded_path": (snap.get("loaded") or {}).get(_loaded_name(name), ""),
            "loaded": LOADED_NOTE,
        })
    dynamic_rows = []
    for name, started in (snap.get("dynamic") or {}).items():
        path = Path(started["path"])
        current = _sha256(path) if path.is_file() else ""
        dynamic_rows.append({
            "name": name,
            "path": started["path"],
            "startup_sha256": started.get("sha256", ""),
            "disk_sha256": current,
            "disk_changed_since_start": current != started.get("sha256", ""),
            "loaded_path": (snap.get("loaded") or {}).get(name, started["path"]),
            "loaded": LOADED_NOTE,
        })
    site_at_start = snap["site"]
    from .runtime_release import pinned_release_id, pinned_release_root, release_package_inside

    if not release_package_inside(_PACKAGE):
        explained = dict(explained)
        explained["consistent"] = False
    compared = list(modules) + list(dynamic_rows)
    disk_differs = [
        str(row.get("name") or "")
        for row in compared
        if row.get("disk_changed_since_start")
    ]
    source_disk = list(explained.get("source_disk_changes") or [])
    loaded_matches_disk = not disk_differs and not source_disk
    return {
        "ok": True,
        "runtime_consistent": explained["consistent"],
        "loaded_matches_disk": loaded_matches_disk,
        "loaded_code_identity": {
            "runtime_id": snap["runtime_id"],
            "started_at": time.strftime(
                "%Y-%m-%d %H:%M:%S %z", time.localtime(snap["started"])
            ),
            "repository": snap.get("repository", ""),
            "modules": {
                str(row.get("name") or ""): row.get("startup_sha256", "")
                for row in compared
            },
            "note": LOADED_NOTE,
        },
        "disk_code_identity": {
            "repository": str(_REPO),
            "modules": {
                str(row.get("name") or ""): row.get("disk_sha256", "")
                for row in compared
            },
            "differs": disk_differs,
        },
        "runtime_id": snap["runtime_id"],
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "started_at": time.strftime(
            "%Y-%m-%d %H:%M:%S %z", time.localtime(snap["started"])
        ),
        "python": live["python"],
        "python_at_start": snap.get("python", ""),
        "python_version": sys.version.split()[0],
        "python_prefix": str(Path(sys.prefix).resolve()),
        "python_base_prefix": str(Path(sys.base_prefix).resolve()),
        "runtime_lock_sha256": _core_lock_sha256(),
        "runtime_component": "core",
        "cwd": live["cwd"],
        "cwd_at_start": snap.get("cwd", ""),
        "package": str(_PACKAGE),
        "repository": str(_REPO),
        "repository_at_start": snap.get("repository", ""),
        "release_root": str(pinned_release_root() or ""),
        "release_id": pinned_release_id(),
        "branch": live.get("branch", ""),
        "head": live["head"],
        "dirty_tracked": live["dirty"],
        "git": {
            "available": git["available"],
            "trust_source": False,
            "metadata_matches": git["metadata_matches"],
            "detached": bool(live.get("detached")),
            "head_at_start": snap.get("head", ""),
            "branch_at_start": snap.get("branch", ""),
            "detached_at_start": bool(snap.get("detached")),
            "note": GIT_NOTE,
        },
        "release": _release_metadata(),
        "site_yaml": live["site"],
        "execution": {
            "mode": os.environ.get("FOOTPRINT_MCP_MODE", ""),
            "ssh_host": os.environ.get("FOOTPRINT_MCP_SSH_HOST", ""),
            "executor_id": os.environ.get("FOOTPRINT_MCP_EXECUTOR_ID", ""),
            "scheduler": os.environ.get("FOOTPRINT_MCP_SCHEDULER", ""),
            "container_runtime": os.environ.get("FOOTPRINT_MCP_CONTAINER_RUNTIME", ""),
            "note": (
                "These are process environment overrides. Empty means the site "
                "YAML value is used and is not repeated here."
            ),
        },
        "modules": modules,
        "dynamic_modules": dynamic_rows,
        "drift": {
            "consistent": explained["consistent"],
            "latched": explained["latched"],
            "changes": explained["changes"],
            "source_disk_changes": explained.get("source_disk_changes") or [],
            "latched_changes": explained["latched_changes"],
            "disk_changed_since_start": drifted,
            "head_at_start": snap["head"],
            "head_now": live["head"],
            "head_changed_since_start": git["head_changed_since_start"],
            "branch_changed_since_start": git["branch_changed_since_start"],
            "detached_changed_since_start": git["detached_changed_since_start"],
            "dirty_changed_since_start": git["dirty_changed_since_start"],
            "git_available": git["available"],
            "git_trust_source": False,
            "git_metadata_matches": git["metadata_matches"],
            "site_sha256_at_start": site_at_start.get("sha256", ""),
            "site_yaml_changed_since_start": any(
                row["item"] == "site_yaml" for row in explained["changes"]
            ),
            "path_mismatch": _path_mismatch(),
            "loaded": LOADED_NOTE,
        },
        "layers": layer_report(snap.get("layers") or {}),
    }


def _loaded_name(filename: str) -> str:
    if filename == "__init__.py":
        return "mcp_footprint"
    return "mcp_footprint." + filename[:-3]
