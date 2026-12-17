"""JSON store for context and task records.

The directory is ``~/.local/share/yeti-mcp/state/records/<installation_id>/``.
``installation_id`` comes from ``installation.json`` beside that records
directory. Repository path, cwd, and release id are not a scope. A record
whose scope id is neither the installation id nor the legacy id already
stored in ``scope.json`` is not loaded. Git is not consulted.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

SCHEMA_VERSION = 1
_HANDLE_RE_TEXT = r"ctx-[0-9a-f]{32}"
_TASK_RE_TEXT = r"task-[0-9a-f]{32}"
_RUN_RE_TEXT = r"run-[0-9a-f]{32}"
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_GUARD = threading.Lock()
_LOCK_DEPTH = threading.local()


class _NestedLock:
    """A second lock on the thread that already holds this scope."""

    def __init__(self, key: str) -> None:
        self.nested = True
        self.key = key


def _lock_counts() -> dict[str, int]:
    found = getattr(_LOCK_DEPTH, "counts", None)
    if found is None:
        found = {}
        _LOCK_DEPTH.counts = found
    return found


class StoreError(Exception):
    """A record could not be read or written safely."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scope_id_for_repository(repository: str) -> str:
    """Stable scope id. The path does not have to exist, and Git is not used."""
    text = str(Path(repository).expanduser().resolve())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def default_records_root() -> Path:
    override = os.environ.get("YETI_CONTEXT_RECORDS_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("YETI_RUNTIME_STATE_DIR"):
        raise StoreError(
            "installation_missing",
            "set YETI_CONTEXT_RECORDS_ROOT or YETI_RUNTIME_STATE_DIR in tests",
        )
    from .runtime_release import default_state_root

    return default_state_root() / "records"


def legacy_scope_dir(scope_id: str) -> Path:
    """Old path-hash scope. Read this directory; do not create or modify it."""
    override = os.environ.get("YETI_LEGACY_RECORDS_ROOT", "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".cache" / "yeti-mcp" / "records"
    return base / str(scope_id or "").strip()


def resolve_installation_scope(
    root: Path | None = None,
    installation: str | None = None,
    *,
    allow_pytest_scope: bool = False,
) -> str:
    """Installation id for a records root. Does not create installation.json."""
    chosen = str(installation or os.environ.get("YETI_INSTALLATION_ID", "") or "").strip()
    if chosen:
        return chosen
    from .runtime_release import default_state_root, read_installation_id

    state = default_state_root()
    if root is not None:
        candidate = Path(root).expanduser().parent
        if (candidate / "installation.json").is_file():
            state = candidate
    try:
        return read_installation_id(state)
    except FileNotFoundError as exc:
        if allow_pytest_scope and os.environ.get("PYTEST_CURRENT_TEST"):
            return "pytest-scope"
        raise StoreError("installation_missing", str(exc)) from exc
    except ValueError as exc:
        raise StoreError("installation_corrupt", str(exc)) from exc


class ScopeStore:
    """Task records for one installation."""

    def __init__(
        self,
        repository: str,
        root: Path | None = None,
        installation: str | None = None,
    ) -> None:
        text = str(repository or "").strip()
        self.repository = str(Path(text).expanduser().resolve()) if text else ""
        explicit_root = root is not None
        base = Path(root).expanduser() if explicit_root else default_records_root()
        self.scope_id = resolve_installation_scope(
            base, installation, allow_pytest_scope=explicit_root,
        )
        self.directory = base / self.scope_id
        self._lock_path = self.directory / ".lock"

    def ensure(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "conversations").mkdir(exist_ok=True)
        (self.directory / "contexts").mkdir(exist_ok=True)
        (self.directory / "tasks").mkdir(exist_ok=True)
        (self.directory / "index").mkdir(exist_ok=True)
        existing = self._read_scope_file()
        if existing is None:
            self.write_json(self.directory / "scope.json", {
                "schema_version": SCHEMA_VERSION,
                "scope_id": self.scope_id,
                "repository": self.repository,
                "created_at": utc_now(),
            })
            return
        if existing.get("schema_version") != SCHEMA_VERSION:
            raise StoreError(
                "schema_unsupported",
                "scope.json schema_version is not supported.",
            )

    def _read_scope_file(self) -> dict[str, Any] | None:
        path = self.directory / "scope.json"
        if not path.is_file():
            return None
        return self.read_json(path)

    def accepted_scope_ids(self) -> set[str]:
        """Installation id plus a legacy id already written in scope.json.

        The legacy id is not rewritten. New records use the installation id.
        """
        found = {self.scope_id}
        existing = self._read_scope_file()
        if isinstance(existing, dict) and existing.get("scope_id"):
            found.add(str(existing["scope_id"]))
        return found

    def lock(self):
        """Serialize writers in this process and across processes.

        ``flock`` does not block a second descriptor in the same process on
        macOS, so threads also take a process-local lock. The same thread can
        lock again without opening a second descriptor, because a second
        ``flock`` on Linux can wait forever for the descriptor this thread
        already holds. The lock is not distributed across machines.
        """
        key = str(self.directory)
        counts = _lock_counts()
        if counts.get(key, 0) > 0:
            counts[key] += 1
            return _NestedLock(key)
        with _PROCESS_GUARD:
            process_lock = _PROCESS_LOCKS.setdefault(key, threading.Lock())
        process_lock.acquire()
        handle = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            handle = open(self._lock_path, "a", encoding="utf-8")
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except BaseException:
            if handle is not None:
                handle.close()
            process_lock.release()
            raise
        counts[key] = 1
        handle._yeti_process_lock = process_lock  # type: ignore[attr-defined]
        handle._yeti_lock_key = key  # type: ignore[attr-defined]
        return handle

    @staticmethod
    def unlock(handle) -> None:
        if handle is None:
            return
        if isinstance(handle, _NestedLock):
            counts = _lock_counts()
            counts[handle.key] = max(0, counts.get(handle.key, 1) - 1)
            return
        key = getattr(handle, "_yeti_lock_key", None)
        process_lock = getattr(handle, "_yeti_process_lock", None)
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()
        if key is not None:
            _lock_counts()[key] = 0
        if process_lock is not None:
            process_lock.release()

    def read_json(self, path: Path) -> dict[str, Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StoreError("record_unreadable", str(exc)) from exc
        if not text.strip():
            raise StoreError("record_incomplete", f"{path.name} is empty")
        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise StoreError("record_corrupt", f"{path.name} is not valid JSON") from exc
        if not isinstance(body, dict):
            raise StoreError("record_invalid", f"{path.name} must be a JSON object")
        version = body.get("schema_version")
        if version != SCHEMA_VERSION:
            raise StoreError(
                "schema_unsupported",
                f"{path.name} schema_version {version!r} is not supported",
            )
        return body

    def write_json(self, path: Path, body: dict[str, Any]) -> None:
        """Replace a JSON object. A crash before the replace leaves the old file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(body, indent=2, sort_keys=True) + "\n"
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def append_jsonl(self, path: Path, body: dict[str, Any]) -> None:
        """Append one JSON line. Callers that share the file hold ``lock``."""
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(body, sort_keys=True, default=str) + "\n").encode("utf-8")
        blob = line
        if path.is_file() and path.stat().st_size:
            with path.open("rb") as existing:
                existing.seek(-1, os.SEEK_END)
                if existing.read(1) != b"\n":
                    blob = b"\n" + line
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            view = blob
            while view:
                wrote = os.write(fd, view)
                if wrote <= 0:
                    raise StoreError("record_incomplete", f"{path.name} append wrote nothing")
                view = view[wrote:]
            os.fsync(fd)
        except OSError as exc:
            raise StoreError("record_incomplete", str(exc)) from exc
        finally:
            os.close(fd)

    def read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        return self.read_jsonl_report(path)[0]

    def read_jsonl_report(self, path: Path) -> tuple[list[dict[str, Any]], int]:
        """Return parsed objects and the number of lines that were not objects.

        A damaged line is counted. It is not turned into a task record.
        """
        if not path.is_file():
            return [], 0
        rows: list[dict[str, Any]] = []
        corrupt = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                body = json.loads(line)
            except json.JSONDecodeError:
                corrupt += 1
                continue
            if isinstance(body, dict):
                rows.append(body)
            else:
                corrupt += 1
        return rows, corrupt
