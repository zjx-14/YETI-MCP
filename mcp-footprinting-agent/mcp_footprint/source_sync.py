"""Publish one caller snapshot onto one executor before a task starts.

Main and Clean each keep their own versions, lock, and active-task file on an
executor. A publish writes a new snapshot, checks its SHA-256 manifest, then
switches one pointer. The previous snapshot stays until every task that names
it has finished. An in-place ``rsync --delete`` of the live tree is not used.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_ACTIVE = {
    "RUNNING",
    "PENDING",
    "CONFIGURING",
    "COMPLETING",
    "SUSPENDED",
    "PREEMPTED",
    "UNKNOWN",
}
_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", ".cache"})
_TERMINAL = {
    "COMPLETED",
    "FAILED",
    "CANCELLED",
    "CANCELED",
    "TIMEOUT",
    "BOOT_FAIL",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "DEADLINE",
    "REVOKED",
}
_LABELS = {
    "YETI-MCP-main": "main",
    "YETI-MCP-clean": "clean",
}
_EXECUTOR_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SOURCES = frozenset({"main", "clean"})
_DEFAULT_SOURCES = (
    {"role": "drivers", "path": "mcp-footprinting-agent/drivers", "required": True},
    {"role": "pipeline", "path": "vendor/benchmark_pipeline", "required": False},
)
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_GUARD = threading.Lock()
_SYNC_TIMEOUT = 300
_DIGEST_PROGRAM = r"""
import hashlib, os, sys
root = sys.argv[1]
skip = {".git", ".venv", "__pycache__", ".cache"}
found = []
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(name for name in dirnames if name not in skip)
    for name in sorted(filenames):
        if name.endswith(".pyc") or name == "VERSION.json":
            continue
        full = os.path.join(dirpath, name)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        digest = hashlib.sha256()
        with open(full, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        found.append(rel + "\t" + digest.hexdigest())
found.sort()
print(hashlib.sha256(("".join(line + "\n" for line in found)).encode()).hexdigest())
"""


class SourceSyncError(RuntimeError):
    """The caller snapshot could not be published. The task must not start."""


def identify_caller(package: Path | None = None) -> dict[str, str]:
    """Name the checkout that contains the loaded footprint package.

    The directory is taken from that package path. The process cwd and tool
    arguments are not consulted.
    """
    loaded = Path(package or Path(__file__).resolve().parent).resolve()
    if loaded.name != "mcp_footprint" or loaded.parent.name != "mcp-footprinting-agent":
        raise SourceSyncError(
            "the loaded package is not mcp-footprinting-agent/mcp_footprint"
        )
    root = loaded.parents[1]
    label = _LABELS.get(root.name)
    if label is None:
        raise SourceSyncError(
            f"loaded package is in {root}, which is neither Main nor Clean"
        )
    return {
        "caller_source": label,
        "code_source": label,
        "repository": str(root),
        "package": str(loaded),
    }


def canonical_executor_id(value: str | None) -> str:
    """One directory name. Missing means local. ``..`` and paths are rejected."""
    text = str(value or "").strip()
    if not text:
        return "local"
    if text in {".", ".."} or text.startswith(("/", "\\")) or "/" in text or "\\" in text or ".." in text:
        raise SourceSyncError(f"executor_id is not a single directory name: {value}")
    if not _EXECUTOR_ID.fullmatch(text):
        raise SourceSyncError(f"executor_id contains characters that are not allowed: {value}")
    return text


def execution_layout(runs_root: str, executor_id: str, caller_source: str) -> dict[str, Path]:
    """Fixed directories for one caller on one executor.

    The result is resolved and must stay inside ``<runs_root>/_caller_sources``.
    A symlink that leaves that directory is rejected. ``drivers`` and
    ``pipeline`` follow the published pointer when that file is on this machine.
    """
    text = str(runs_root or "").strip()
    if not text:
        raise SourceSyncError("cannot stage caller code because runs_root is unset")
    executor = canonical_executor_id(executor_id)
    source = str(caller_source or "").strip()
    if source not in _SOURCES:
        raise SourceSyncError(f"caller source is not main or clean: {caller_source}")
    try:
        root = Path(text).expanduser().resolve(strict=False)
    except OSError as exc:
        raise SourceSyncError(f"runs_root cannot be resolved: {exc}") from exc
    base = root / "_caller_sources"
    parent = base / executor
    caller_root = parent / source
    _require_inside(root, base)
    _require_inside(root, parent)
    _require_inside(base, caller_root)
    versions = caller_root / "versions"
    staging = caller_root / "staging"
    pointer = caller_root / "pointer.json"
    _require_inside(base, versions)
    _require_inside(base, staging)
    _require_inside(base, pointer)
    drivers = caller_root / "drivers"
    pipeline = caller_root / "pipeline"
    if pointer.is_file():
        try:
            body = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            body = {}
        if isinstance(body, dict) and body.get("drivers_dir"):
            drivers = Path(str(body["drivers_dir"]))
        if isinstance(body, dict) and body.get("pipeline_dir"):
            pipeline = Path(str(body["pipeline_dir"]))
        _require_inside(base, drivers)
        if body.get("pipeline_dir"):
            _require_inside(base, pipeline)
    return {
        "root": caller_root,
        "versions": versions,
        "staging": staging,
        "pointer": pointer,
        "drivers": drivers,
        "pipeline": pipeline,
        "active": parent / f"{source}.active.json",
        "lock": parent / f"{source}.lock",
    }


def _require_inside(root: Path, path: Path) -> None:
    """Reject lexical escape and a symlink that resolves outside ``root``."""
    try:
        root_real = root.resolve(strict=False)
        logical = Path(os.path.normpath(path))
        logical.relative_to(root_real)
    except (OSError, ValueError) as exc:
        raise SourceSyncError(f"{path} escapes {root}") from exc
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        try:
            resolved = path.resolve(strict=False)
            resolved.relative_to(root_real)
        except (OSError, ValueError) as exc:
            raise SourceSyncError(f"{path} escapes {root} through a symlink") from exc


def publish_caller_tree(
    cfg: Any,
    executor: Any,
    *,
    package: Path | None = None,
    pipeline_source: Path | str | None = None,
) -> dict[str, Any]:
    """Publish one verified snapshot. This does not reserve a job."""
    with caller_submission(
        cfg, executor, "", package=package, pipeline_source=pipeline_source, bind=False,
    ) as prepared:
        return prepared


def prepare_caller_sync(
    cfg: Any,
    executor: Any,
    inner_cmd: str,
    *,
    package: Path | None = None,
) -> dict[str, Any]:
    """Publish one snapshot and rebind ``inner_cmd``. The lock ends with this call."""
    with caller_submission(cfg, executor, inner_cmd, package=package) as prepared:
        return prepared


@contextmanager
def caller_submission(
    cfg: Any,
    executor: Any,
    inner_cmd: str,
    *,
    package: Path | None = None,
    pipeline_source: Path | str | None = None,
    bind: bool = True,
) -> Iterator[dict[str, Any]]:
    """Hold one caller lock across the check and the snapshot publish.

    The lock is the pair of executor and caller source. Main does not wait for
    Clean, and one executor does not wait for another. The file lock is
    released when this block exits, including when the process is killed.
    Job reservation is a separate durable record and is not this lock.
    """
    try:
        caller = identify_caller(package)
    except SourceSyncError as exc:
        yield _failed(str(exc))
        return
    runs_root = str(getattr(cfg, "runs_root", "") or "").strip()
    if not runs_root:
        yield _failed("cannot stage caller code because runs_root is unset", caller)
        return
    execution = getattr(cfg, "execution", None)
    executor_id = "local"
    scheduler = ""
    if execution is not None:
        from .executor import remote_executor_id

        executor_id = remote_executor_id(execution) or "local"
        scheduler = str(getattr(execution, "scheduler", "") or "")
    try:
        executor_id = canonical_executor_id(executor_id)
        layout = execution_layout(runs_root, executor_id, caller["caller_source"])
    except SourceSyncError as exc:
        yield _failed(str(exc), caller)
        return
    key = f"{runs_root}|{executor_id}|{caller['caller_source']}"
    thread_lock = _thread_lock(key)
    thread_lock.acquire()
    handle = None
    try:
        lock_path = layout["lock"]
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            mode = str(getattr(getattr(executor, "cfg", None), "mode", "") or "")
            if mode != "ssh":
                yield _failed(f"caller sync failed: {exc}", caller, layout)
                return
            # The runs root lives on the execution host. A read-only mount of
            # that path on this machine cannot hold the lock file. Mutual
            # exclusion stays local; the snapshot itself is still written remotely.
            digest = hashlib.sha256(str(lock_path).encode("utf-8")).hexdigest()[:16]
            lock_path = Path(os.environ.get("TMPDIR") or "/tmp") / f"yeti-caller-sync-{digest}.lock"
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as nested:
                yield _failed(f"caller sync failed: {nested}", caller, layout)
                return
        try:
            handle = open(lock_path, "a+", encoding="utf-8")
        except OSError as exc:
            yield _failed(f"caller sync failed: {exc}", caller, layout)
            return
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            try:
                prepared = _sync_prepared(
                    cfg, executor, inner_cmd, caller, executor_id, scheduler, layout,
                    pipeline_source=pipeline_source, bind=bind,
                )
            except SourceSyncError as exc:
                prepared = _failed(str(exc), caller, layout)
            yield prepared
        finally:
            if fcntl is not None and handle is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        if handle is not None:
            handle.close()
        thread_lock.release()


def _sync_prepared(
    cfg: Any,
    executor: Any,
    inner_cmd: str,
    caller: dict[str, str],
    executor_id: str,
    scheduler: str,
    layout: dict[str, Path],
    *,
    pipeline_source: Path | str | None,
    bind: bool,
) -> dict[str, Any]:
    destination = _Destination(executor, _timeout(cfg))
    kept = _refresh_active(layout["active"], executor)
    pointer = destination.read_json(layout["pointer"])
    _cleanup_versions(destination, layout, _referenced(pointer, kept))
    busy = _busy_ids(kept)
    if busy:
        return _failed(
            "caller sync did not start because a task is still using "
            f"{layout['root']}: {', '.join(busy)}. "
            "The published snapshot was left unchanged.",
            caller,
            layout,
            busy=busy,
        )
    repository = Path(caller["repository"])
    components, missing = _components(repository, cfg, pipeline_source)
    version_id = _version_id()
    version_dir = layout["versions"] / version_id
    staging_dir = layout["staging"] / version_id
    _require_inside(layout["root"], version_dir)
    _require_inside(layout["root"], staging_dir)
    drivers_dir = version_dir / "drivers"
    pipeline_synced = any(role == "pipeline" for role, _source in components)
    pipeline_dir = version_dir / "pipeline" if pipeline_synced else None
    configured_pipeline = str(getattr(cfg, "pipeline_repo", "") or "")
    mount = "/opt/mcp_drivers"
    execution = getattr(cfg, "execution", None)
    if execution is not None and getattr(execution, "drivers_mount", None):
        mount = str(execution.drivers_mount)
    command = ""
    if bind:
        command = bind_execution_command(
            inner_cmd,
            configured_drivers=str(getattr(cfg, "drivers_dir", "") or ""),
            drivers_dir=str(drivers_dir),
            drivers_mount=mount,
            configured_pipeline=configured_pipeline,
            pipeline_dir=str(pipeline_dir or ""),
        )
    source_entries = _source_entries(components)
    source_digest = _manifest_digest(source_entries)
    record = _record(
        caller=caller["caller_source"],
        executor_id=executor_id,
        version_id=version_id,
        source_path={role: str(path) for role, path in components},
        source_revision=_source_revision(repository),
        source_digest=source_digest,
        deployed_digest="",
        pipeline_status="synced" if pipeline_synced else "not_synced",
        pipeline_using=str(pipeline_dir or "") if pipeline_synced else configured_pipeline,
        drivers_dir=str(drivers_dir),
        pipeline_dir=str(pipeline_dir or ""),
        version_dir=str(version_dir),
    )
    promoted = False
    published = False
    try:
        destination.remove(staging_dir)
        for role, source in components:
            destination.copy_tree(source, staging_dir / role)
        deployed = destination.digest(staging_dir)
        if deployed != source_digest:
            raise SourceSyncError(
                "caller sync failed: deployed snapshot digest does not match the source digest. "
                "The previous version was left unchanged."
            )
        record["deployed_digest"] = deployed
        record["sync_status"] = "verified"
        destination.write_json(staging_dir / "VERSION.json", record)
        destination.rename(staging_dir, version_dir)
        promoted = True
        destination.publish_pointer(layout["pointer"], record)
        published = True
    except Exception as exc:
        destination.remove(staging_dir)
        if promoted and not published:
            destination.remove(version_dir)
        if isinstance(exc, SourceSyncError):
            raise
        raise SourceSyncError(f"caller sync failed: {exc}") from exc
    _cleanup_versions(destination, layout, _referenced(record, kept))
    return {
        "ok": True,
        "sync_ok": True,
        "submitted": False,
        "command": command,
        "caller_source": caller["caller_source"],
        "code_source": caller["code_source"],
        "repository": caller["repository"],
        "package": caller["package"],
        "executor_id": executor_id,
        "scheduler": scheduler,
        "execution_code_dir": str(layout["root"]),
        "drivers_dir": str(drivers_dir),
        "pipeline_dir": str(pipeline_dir or ""),
        "active_path": str(layout["active"]),
        "version_id": version_id,
        "source_digest": source_digest,
        "deployed_digest": deployed,
        "source_revision": record["source_revision"],
        "source_path": record["source_path"],
        "created_at": record["created_at"],
        "sync_status": "verified",
        "pipeline_status": record["pipeline_status"],
        "pipeline_using": record["pipeline_using"],
        "pipeline_synced": pipeline_synced,
        "shared_directory_changed": False,
        "missing_components": missing,
        "error": "",
    }


def _components(
    repository: Path,
    cfg: Any,
    pipeline_source: Path | str | None,
) -> tuple[list[tuple[str, Path]], dict[str, str]]:
    """Roles to copy. Paths come from ``caller_sync_sources`` when set."""
    declared = getattr(cfg, "caller_sync_sources", None) or _DEFAULT_SOURCES
    found: list[tuple[str, Path]] = []
    missing: dict[str, str] = {}
    for item in declared:
        if not isinstance(item, dict):
            raise SourceSyncError("caller_sync_sources entries must be objects")
        role = str(item.get("role") or "").strip()
        raw = str(item.get("path") or "").strip()
        if not role or not raw or role in {pair[0] for pair in found}:
            raise SourceSyncError(f"caller sync source is not usable: {item!r}")
        path = Path(raw)
        if not path.is_absolute():
            path = repository / path
        required = bool(item.get("required", role == "drivers"))
        if path.is_dir():
            found.append((role, path))
        elif required:
            raise SourceSyncError(f"caller sync failed: code directory is missing: {path}")
        else:
            missing[role] = "not_synced"
    if pipeline_source:
        override = Path(pipeline_source)
        found = [(role, path) for role, path in found if role != "pipeline"]
        if override.is_dir():
            found.append(("pipeline", override))
            missing.pop("pipeline", None)
        else:
            missing["pipeline"] = "not_synced"
    if not any(role == "drivers" for role, _path in found):
        raise SourceSyncError("caller sync failed: drivers source is missing")
    return found, missing


def _source_entries(components: list[tuple[str, Path]]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for role, source in components:
        for rel, digest in _local_files(source):
            entries.append((f"{role}/{rel}", digest))
    return entries


def _local_files(root: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in _SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".pyc") or name == "VERSION.json":
                continue
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            found.append((rel, _sha256(full)))
    return found


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_digest(entries: list[tuple[str, str]]) -> str:
    body = "".join(f"{rel}\t{digest}\n" for rel, digest in sorted(entries))
    return hashlib.sha256(body.encode()).hexdigest()


def _record(**fields: Any) -> dict[str, Any]:
    body = dict(fields)
    body["created_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body["sync_status"] = "publishing"
    return body


def _version_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    return f"v{stamp}-{uuid.uuid4().hex[:8]}"


def _source_revision(repository: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def _timeout(cfg: Any) -> int:
    try:
        value = int(getattr(cfg, "caller_sync_timeout", _SYNC_TIMEOUT) or _SYNC_TIMEOUT)
    except (TypeError, ValueError):
        return _SYNC_TIMEOUT
    return value if value > 0 else _SYNC_TIMEOUT


def _referenced(pointer: dict[str, Any] | None, rows: list[dict[str, str]]) -> set[str]:
    found: set[str] = set()
    if isinstance(pointer, dict) and pointer.get("version_id"):
        found.add(str(pointer["version_id"]))
    for row in rows:
        if row.get("version_id"):
            found.add(str(row["version_id"]))
    return found


def _cleanup_versions(destination: "_Destination", layout: dict[str, Path], keep: set[str]) -> None:
    for name in destination.list_dir(layout["versions"]):
        if name in keep or name.startswith("."):
            continue
        destination.remove(layout["versions"] / name)
    for name in destination.list_dir(layout["staging"]):
        destination.remove(layout["staging"] / name)


def _stage(executor: Any, source: Path, dest: Path, timeout: int = _SYNC_TIMEOUT) -> None:
    """Copy one component into a fresh snapshot directory. Tests wrap this."""
    _Destination(executor, timeout)._copy_tree(source, dest)


class _Destination:
    """Local and SSH snapshot IO. Both sides use the same digest program."""

    def __init__(self, executor: Any, timeout: int) -> None:
        self.executor = executor
        self.timeout = timeout
        self.ssh = str(getattr(getattr(executor, "cfg", None), "mode", "") or "local") == "ssh"

    def copy_tree(self, source: Path, dest: Path) -> None:
        _stage(self.executor, source, dest, self.timeout)

    def _copy_tree(self, source: Path, dest: Path) -> None:
        if not source.is_dir():
            raise SourceSyncError(f"caller sync failed: code directory is missing: {source}")
        if self.ssh:
            made = self._run(f"mkdir -p {shlex.quote(str(dest))}")
            if not made.ok:
                _raise_transfer(made, f"could not create {dest}")
            result = self.executor.sync_tree(str(source), str(dest), excludes=_excludes())
            if not getattr(result, "ok", False):
                _raise_transfer(result, f"copying {source} to {dest}")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        argv = ["rsync", "-a", "--checksum"]
        for pattern in _excludes():
            argv.extend(["--exclude", pattern])
        argv.extend([f"{source}/", f"{dest}/"])
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True, check=False, timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise SourceSyncError(
                "caller sync timed out; the previous version was left unchanged"
            ) from exc
        except OSError as exc:
            raise SourceSyncError(f"caller sync failed: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "rsync failed").strip()
            raise SourceSyncError(f"caller sync failed: {detail}")

    def digest(self, root: Path) -> str:
        if not self.ssh:
            if not root.is_dir():
                raise SourceSyncError(f"caller sync failed: snapshot is missing: {root}")
            entries = [(rel, digest) for rel, digest in _local_files(root)]
            return _manifest_digest(entries)
        command = (
            f"YETI_TREE_DIGEST=1 python3 -c {shlex.quote(_DIGEST_PROGRAM)} "
            f"{shlex.quote(str(root))}"
        )
        result = self._run(command)
        if not result.ok:
            _raise_transfer(result, f"digest of {root}")
        text = (result.stdout or "").strip().split()
        digest = text[-1] if text else ""
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise SourceSyncError(
                f"caller sync failed: deployed digest from {root} is not a SHA-256 hex string"
            )
        return digest

    def write_json(self, path: Path, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if not self.ssh:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
            return
        self._put_text(path, body)

    def rename(self, source: Path, dest: Path) -> None:
        """One rename of the whole snapshot. Drivers and pipeline move together."""
        if self.ssh:
            result = self._run(
                f"mkdir -p {shlex.quote(str(dest.parent))} && "
                f"mv {shlex.quote(str(source))} {shlex.quote(str(dest))}"
            )
            if not result.ok:
                _raise_transfer(result, f"moving snapshot {source}")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(source, dest)

    def publish_pointer(self, path: Path, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if not self.ssh:
            self._replace_local(path, body)
            return
        import base64
        blob = base64.b64encode(body.encode()).decode("ascii")
        script = (
            "import base64, os, sys\n"
            "target, blob = sys.argv[1], sys.argv[2]\n"
            "temporary = target + '.tmp'\n"
            "with open(temporary, 'wb') as handle:\n"
            "    handle.write(base64.b64decode(blob))\n"
            "    handle.flush()\n"
            "    os.fsync(handle.fileno())\n"
            "os.replace(temporary, target)\n"
        )
        result = self._run(
            f"python3 -c {shlex.quote(script)} {shlex.quote(str(path))} {blob}"
        )
        if not result.ok:
            _raise_transfer(result, f"pointer {path}")

    def read_json(self, path: Path) -> dict[str, Any] | None:
        if not self.ssh:
            if not path.is_file():
                return None
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SourceSyncError(f"caller sync failed: pointer is unreadable: {path}") from exc
            return body if isinstance(body, dict) else None
        script = (
            "import pathlib, sys\n"
            "path = pathlib.Path(sys.argv[1])\n"
            "sys.stdout.write(path.read_text() if path.is_file() else '')\n"
        )
        result = self._run(f"python3 -c {shlex.quote(script)} {shlex.quote(str(path))}")
        if not result.ok:
            _raise_transfer(result, f"reading {path}")
        text = result.stdout or ""
        if not text.strip():
            return None
        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SourceSyncError(f"caller sync failed: pointer is unreadable: {path}") from exc
        return body if isinstance(body, dict) else None

    def list_dir(self, path: Path) -> list[str]:
        if not self.ssh:
            if not path.is_dir():
                return []
            return sorted(child.name for child in path.iterdir())
        script = (
            "import os, sys\n"
            "root = sys.argv[1]\n"
            "print('\\n'.join(sorted(os.listdir(root))) if os.path.isdir(root) else '')\n"
        )
        result = self._run(f"python3 -c {shlex.quote(script)} {shlex.quote(str(path))}")
        if not result.ok:
            _raise_transfer(result, f"listing {path}")
        return [line for line in (result.stdout or "").splitlines() if line]

    def remove(self, path: Path) -> None:
        _assert_disposable(path)
        if not self.ssh:
            if path.is_symlink() or path.exists():
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            return
        result = self._run(f"rm -rf {shlex.quote(str(path))}")
        if not result.ok:
            _raise_transfer(result, f"removing {path}")

    def _put_text(self, path: Path, body: str) -> None:
        import base64
        blob = base64.b64encode(body.encode()).decode("ascii")
        script = (
            "import base64, os, sys\n"
            "target, blob = sys.argv[1], sys.argv[2]\n"
            "os.makedirs(os.path.dirname(target), exist_ok=True)\n"
            "with open(target, 'wb') as handle:\n"
            "    handle.write(base64.b64decode(blob))\n"
        )
        result = self._run(
            f"python3 -c {shlex.quote(script)} {shlex.quote(str(path))} {blob}"
        )
        if not result.ok:
            _raise_transfer(result, f"writing {path}")

    def _replace_local(self, path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)

    def _run(self, command: str) -> Any:
        try:
            result = self.executor.run(command, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise SourceSyncError(
                "caller sync timed out; the previous version was left unchanged"
            ) from exc
        except OSError as exc:
            raise SourceSyncError(f"caller sync failed: {exc}") from exc
        return result


def _excludes() -> list[str]:
    return [".git/", ".venv/", "__pycache__/", "*.pyc", ".cache/"]


def _assert_disposable(path: Path) -> None:
    text = path.as_posix()
    if "/_caller_sources/" not in text:
        raise SourceSyncError(f"refusing to remove {path}")
    if "/staging/" not in text and "/versions/" not in text:
        raise SourceSyncError(f"refusing to remove {path}")


def _raise_transfer(result: Any, action: str) -> None:
    detail = str(getattr(result, "stderr", "") or getattr(result, "stdout", "") or "transfer failed")
    code = int(getattr(result, "returncode", 1) or 0)
    if code == 124 or "timed out" in detail.lower():
        raise SourceSyncError(
            f"caller sync timed out while {action}; the previous version was left unchanged"
        )
    raise SourceSyncError(f"caller sync failed while {action}: {detail}")


def _thread_lock(key: str) -> threading.Lock:
    with _THREAD_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def reserve_submission(sync: dict[str, Any]) -> None:
    """Persist a placeholder before submit. A write failure leaves no job running."""
    if not sync.get("ok"):
        raise SourceSyncError(str(sync.get("error") or "caller sync failed"))
    path = Path(str(sync.get("active_path") or ""))
    if not path:
        raise SourceSyncError("caller sync failed: active-task path is unset")
    reservation = uuid.uuid4().hex
    rows = _read_active(path)
    rows.append({
        "reservation_id": reservation,
        "job_id": "",
        "run_dir": "",
        "submit_state": "reserved",
        "version_id": str(sync.get("version_id") or ""),
        "executor_id": str(sync.get("executor_id") or ""),
        "caller_source": str(sync.get("caller_source") or ""),
        "execution_code_dir": str(sync.get("execution_code_dir") or ""),
        "drivers_dir": str(sync.get("drivers_dir") or ""),
        "scheduler": str(sync.get("scheduler") or ""),
    })
    _write_active(path, rows)
    sync["reservation_id"] = reservation
    sync["submit_state"] = "reserved"


def remember_active_job(sync: dict[str, Any], job_id: str, run_dir: str) -> None:
    """Attach a real job id to the placeholder for the snapshot it will read."""
    path = Path(str(sync.get("active_path") or ""))
    if not path or not job_id:
        raise SourceSyncError("caller sync failed: cannot record a job without an id")
    rows = _read_active(path)
    job = str(job_id)
    reservation = str(sync.get("reservation_id") or "")
    updated = False
    for row in rows:
        same_reservation = reservation and str(row.get("reservation_id") or "") == reservation
        same_job = str(row.get("job_id") or "") == job
        if not same_reservation and not same_job:
            continue
        row["job_id"] = job
        row["run_dir"] = str(run_dir or "")
        row["submit_state"] = "submitted"
        row["version_id"] = str(sync.get("version_id") or row.get("version_id") or "")
        row["executor_id"] = str(sync.get("executor_id") or row.get("executor_id") or "")
        row["caller_source"] = str(sync.get("caller_source") or row.get("caller_source") or "")
        row["execution_code_dir"] = str(
            sync.get("execution_code_dir") or row.get("execution_code_dir") or ""
        )
        row["scheduler"] = str(sync.get("scheduler") or row.get("scheduler") or "")
        updated = True
        break
    if not updated:
        rows.append({
            "reservation_id": reservation,
            "job_id": job,
            "run_dir": str(run_dir or ""),
            "submit_state": "submitted",
            "version_id": str(sync.get("version_id") or ""),
            "executor_id": str(sync.get("executor_id") or ""),
            "caller_source": str(sync.get("caller_source") or ""),
            "execution_code_dir": str(sync.get("execution_code_dir") or ""),
            "drivers_dir": str(sync.get("drivers_dir") or ""),
            "scheduler": str(sync.get("scheduler") or ""),
        })
    _write_active(path, rows)
    sync["submit_state"] = "submitted"


def release_reservation(sync: dict[str, Any]) -> None:
    """Drop a placeholder only when submit did not start."""
    reservation = str(sync.get("reservation_id") or "")
    path = Path(str(sync.get("active_path") or ""))
    if not reservation or not path:
        return
    rows = []
    for row in _read_active(path):
        if str(row.get("reservation_id") or "") != reservation:
            rows.append(row)
            continue
        if str(row.get("job_id") or "") or str(row.get("submit_state") or "") == "submitted":
            rows.append(row)
    _write_active(path, rows)


def _refresh_active(path: Path, executor: Any) -> list[dict[str, str]]:
    kept: list[dict[str, str]] = []
    for row in _read_active(path):
        job_id = str(row.get("job_id") or "")
        if not job_id:
            if row.get("reservation_id"):
                kept.append(row)
            continue
        run_dir = str(row.get("run_dir") or "")
        try:
            status = executor.status(job_id, run_dir or None)
        except Exception as exc:
            raise SourceSyncError(
                f"caller sync failed: could not read the state of task {job_id}: {exc}"
            ) from exc
        if not _task_finished(status if isinstance(status, dict) else {}, row):
            kept.append(row)
    if kept or path.is_file():
        _write_active(path, kept)
    return kept


def _busy_ids(rows: list[dict[str, str]]) -> list[str]:
    found = []
    for row in rows:
        job_id = str(row.get("job_id") or "")
        if job_id:
            found.append(job_id)
        elif row.get("reservation_id"):
            found.append(f"reservation:{row['reservation_id']}")
    return found


def _task_finished(status: dict[str, Any], row: dict[str, str]) -> bool:
    """True only when the scheduler report itself says the task will not resume.

    A missing local process is not evidence that a Slurm task has finished.
    An unknown or unreadable state stays active so the snapshot is not removed.
    A placeholder without a job id is never finished.
    """
    if not str(row.get("job_id") or ""):
        return False
    state = str(status.get("state") or "UNKNOWN").upper()
    source = str(status.get("source") or "")
    if not state or state == "UNKNOWN" or source == "none":
        return False
    if state in _ACTIVE or state.startswith("RUNNING"):
        return False
    if str(row.get("scheduler") or "") == "slurm" and source == "ps":
        return False
    if state in _TERMINAL or state.startswith("CANCEL") or state.startswith("FAIL"):
        return True
    if state == "DONE_OR_GONE" and str(row.get("scheduler") or "") != "slurm":
        return True
    return False


def bind_execution_command(
    command: str,
    *,
    configured_drivers: str,
    drivers_dir: str,
    drivers_mount: str,
    configured_pipeline: str = "",
    pipeline_dir: str = "",
) -> str:
    """Point the command at one published snapshot.

    Only a quoted path token or a ``host:mount`` bind is rewritten. A command
    that mounts some other drivers directory is rejected instead of left on
    the old shared path. An empty pipeline snapshot does not rewrite the
    configured pipeline path.
    """
    updated = _rebind_directory(
        command,
        configured=configured_drivers,
        destination=drivers_dir,
        mount=drivers_mount,
        role="drivers",
        required=True,
    )
    if pipeline_dir and configured_pipeline:
        updated = _rebind_directory(
            updated,
            configured=configured_pipeline,
            destination=pipeline_dir,
            mount="",
            role="pipeline",
            required=False,
        )
    if drivers_dir not in updated:
        raise SourceSyncError(
            "submit command does not reference the caller source directory"
        )
    return updated


def _rebind_directory(
    command: str,
    *,
    configured: str,
    destination: str,
    mount: str,
    role: str,
    required: bool,
) -> str:
    configured = str(configured or "").strip()
    destination = str(destination or "").strip()
    if not configured:
        raise SourceSyncError(
            f"{role} directory is unset; refusing to leave the command on an implicit path"
        )
    quoted = shlex.quote(configured)
    replacement = shlex.quote(destination)
    bind = f"{configured}:{mount}" if mount else ""
    new_bind = f"{destination}:{mount}" if mount else ""
    found = False
    updated = command
    if bind and bind in updated:
        updated = updated.replace(bind, new_bind)
        found = True
    if quoted in updated:
        updated = updated.replace(quoted, replacement)
        found = True
    if mount and f":{mount}" in command and (not bind or bind not in command):
        raise SourceSyncError(
            f"command binds {role} from a directory other than the configured path"
        )
    if not found:
        if required or configured in command:
            raise SourceSyncError(
                f"command does not bind the configured {role} directory; "
                "refusing to submit against another directory"
            )
        return command
    if configured != destination and configured in updated:
        raise SourceSyncError(
            f"configured {role} path remained in the command after rebinding"
        )
    return updated


def _active_store(path: Path) -> Path:
    """Use the runs-root file when this machine can create it.

    A remote runs root is not a writable directory on the client. The lock
    already falls back to a local file in that case. The active-task record
    has to use the same kind of fallback, or caller submit stops before the
    remote snapshot is used.
    """
    parent = path.parent
    if parent.is_dir():
        return path
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        return Path(os.environ.get("TMPDIR") or "/tmp") / f"yeti-caller-active-{digest}.json"
    return path


def _read_active(path: Path) -> list[dict[str, str]]:
    path = _active_store(path)
    if not path.is_file():
        return []
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SourceSyncError(f"caller sync failed: active-task file is unreadable: {path}") from exc
    if not isinstance(body, list):
        raise SourceSyncError(f"caller sync failed: active-task file is unreadable: {path}")
    return [row for row in body if isinstance(row, dict)]


def _write_active(path: Path, rows: list[dict[str, str]]) -> None:
    path = _active_store(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(rows, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _failed(
    error: str,
    caller: dict[str, str] | None = None,
    layout: dict[str, Path] | None = None,
    *,
    busy: list[str] | None = None,
) -> dict[str, Any]:
    caller = caller or {}
    layout = layout or {}
    return {
        "ok": False,
        "sync_ok": False,
        "submitted": False,
        "command": "",
        "caller_source": caller.get("caller_source", ""),
        "code_source": caller.get("code_source", ""),
        "repository": caller.get("repository", ""),
        "package": caller.get("package", ""),
        "executor_id": "",
        "execution_code_dir": str(layout.get("root") or ""),
        "drivers_dir": str(layout.get("drivers") or ""),
        "pipeline_dir": str(layout.get("pipeline") or ""),
        "active_path": str(layout.get("active") or ""),
        "version_id": "",
        "source_digest": "",
        "deployed_digest": "",
        "sync_status": "failed",
        "pipeline_status": "",
        "pipeline_using": "",
        "pipeline_synced": False,
        "shared_directory_changed": False,
        "busy_jobs": list(busy or []),
        "error": error,
    }
