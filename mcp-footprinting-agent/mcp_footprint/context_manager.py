"""Context handles and the task registry.

A handle is a server-minted ``ctx-`` id. It is not a process id, an MCP
session id, or a ChatGPT conversation id. ``client_conversation_id`` is
stored only when the caller passes it. Nothing in this module echoes a
handle into the next client turn; the client has to send it back.

Task status is one of ``active``, ``paused``, ``completed``, ``failed``,
and ``archived``. Resuming or switching a task does not create a run and
does not copy another task's configuration.
"""

from __future__ import annotations

import os
import re
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any

from .context_store import SCHEMA_VERSION, ScopeStore, StoreError, default_records_root, utc_now
from .execution_log import redact

_HANDLE = re.compile(r"^ctx-[0-9a-f]{32}$")
_TASK = re.compile(r"^task-[0-9a-f]{32}$")
_RUN = re.compile(r"^run-[0-9a-f]{32}$")
_CONVERSATION = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_STATUSES = {"active", "paused", "completed", "failed", "archived"}

_BOUND: ContextVar[dict[str, Any] | None] = ContextVar("yeti_bound_context", default=None)

CLIENT_LIMITATION = (
    "This handle is not a ChatGPT conversation id. The server does not "
    "attach it to the next turn. Pass context_handle on each later call."
)


def require_task_id(task_id: str) -> str:
    text = str(task_id or "").strip()
    if not _TASK.fullmatch(text):
        raise StoreError("task_invalid", "task_id is not a server task id")
    return text


def bound_resolution() -> dict[str, Any] | None:
    return _BOUND.get()


def bound_task_id() -> str | None:
    found = _BOUND.get()
    if not isinstance(found, dict):
        return None
    task_id = str(found.get("active_task_id") or "").strip()
    return task_id or None


def require_bound_task(explicit: str | None = None, *, manager=None) -> dict[str, Any]:
    """Resolve the task for one call. Does not create a context, task, or run.

    A missing handle, an unknown handle, an unbound context, a mismatched
    task id, and a missing task file are distinct failures. None of them
    selects a historical task.
    """
    found = bound_resolution()
    handle = str((found or {}).get("context_handle") or "").strip()
    if not handle:
        return {
            "ok": False,
            "error": "context_required",
            "detail": "Pass context_handle. This call does not select a historical task.",
            "task_id": None,
        }
    host = manager or default_manager()
    try:
        context = host._load_context(handle)
    except StoreError as exc:
        code = "invalid_context" if exc.code == "context_invalid" else exc.code
        return {"ok": False, "error": code, "detail": exc.detail, "context_handle": handle}
    if context.get("context_status") != "open":
        return {
            "ok": False,
            "error": "invalid_context",
            "detail": "The context is closed.",
            "context_handle": handle,
        }
    file_active = str(context.get("active_task_id") or "").strip()
    associated = {str(item) for item in context.get("associated_task_ids") or []}
    if isinstance(found, dict) and "active_task_id" in found:
        active = str(found.get("active_task_id") or "").strip()
    else:
        active = file_active
    if active and active not in associated and active != file_active:
        return {
            "ok": False,
            "error": "task_context_mismatch",
            "detail": "The bound task is not associated with this context.",
            "context_handle": handle,
            "task_id": active,
            "active_task_id": file_active or None,
        }
    named = str(explicit or "").strip()
    if named:
        try:
            named = require_task_id(named)
        except StoreError as exc:
            return {"ok": False, "error": exc.code, "detail": exc.detail, "context_handle": handle}
        if named != active:
            return {
                "ok": False,
                "error": "task_context_mismatch",
                "detail": "The task_id is not the task bound to this context.",
                "context_handle": handle,
                "task_id": named,
                "active_task_id": active or None,
            }
        chosen = named
        source = "explicit"
    elif not active:
        return {
            "ok": False,
            "error": "task_not_bound",
            "detail": "This context has no active task.",
            "context_handle": handle,
        }
    else:
        chosen = active
        source = "active"
    if not (host.store.directory / "tasks" / chosen / "task.json").is_file():
        return {
            "ok": False,
            "error": "task_not_found",
            "detail": chosen,
            "task_id": chosen,
            "context_handle": handle,
        }
    return {"ok": True, "task_id": chosen, "context_handle": handle, "source": source}


def resolve_tool_task_id(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve which existing task owns one tool archive write.

    An explicit ``task_id`` must be the task bound to this context. A missing
    handle does not fall back to another task.
    """
    explicit = None
    if isinstance(arguments, dict) and arguments.get("task_id") not in (None, ""):
        explicit = str(arguments.get("task_id") or "").strip() or None
    return require_bound_task(explicit)


def bind_call_context(resolved: dict[str, Any]) -> Token:
    return _BOUND.set(dict(resolved))


def reset_call_context(token: Token | None) -> None:
    if token is not None:
        _BOUND.reset(token)


def _note_bound_task(task_id: str | None) -> None:
    current = _BOUND.get()
    if not isinstance(current, dict):
        return
    _BOUND.set({**current, "active_task_id": task_id})


class ContextManager:
    """Persistent contexts and tasks for one repository scope."""

    def __init__(self, repository: str, root=None, installation: str | None = None) -> None:
        self.store = ScopeStore(repository, root, installation=installation)

    def open_context(
        self,
        *,
        client_conversation_id: str | None = None,
        client_type: str | None = None,
    ) -> dict[str, Any]:
        """Create a context. Does not select an existing task."""
        conversation_id = _conversation_id(client_conversation_id)
        lock = self.store.lock()
        try:
            self.store.ensure()
            now = utc_now()
            context_id = "ctx-" + uuid.uuid4().hex
            if conversation_id:
                self._attach_conversation(conversation_id, client_type, context_id, now)
            body = {
                "schema_version": SCHEMA_VERSION,
                "context_id": context_id,
                "conversation_id": conversation_id,
                "client_type": _client_type(client_type),
                "created_at": now,
                "last_active_at": now,
                "active_task_id": None,
                "associated_task_ids": [],
                "context_status": "open",
                "scope_id": self.store.scope_id,
                "request_keys": {},
            }
            self._write_context(body)
            self._index("contexts", {
                "context_id": context_id,
                "status": "open",
                "conversation_id": conversation_id,
                "active_task_id": None,
                "at": now,
            })
            self._append_context_event(context_id, "context_created", now, None)
            return self._public(body, needs_input=False)
        finally:
            self.store.unlock(lock)

    def resolve(self, handle: str) -> dict[str, Any]:
        """Load an open context. An unknown or closed handle is not replaced."""
        lock = self.store.lock()
        try:
            context = self._load_context(handle)
            if context.get("context_status") != "open":
                raise StoreError("context_invalid", "The context is closed.")
            context["last_active_at"] = utc_now()
            self._write_context(context)
            return self._public(context, needs_input=False)
        finally:
            self.store.unlock(lock)

    def task_create(
        self,
        handle: str,
        *,
        task_name: str | None = None,
        objective: str | None = None,
        task_type: str | None = None,
        scientific_configuration: dict[str, Any] | None = None,
        client_request_id: str | None = None,
    ) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            context = self._open_context_body(handle)
            request_key = str(client_request_id or "").strip()
            if request_key:
                existing = str((context.get("request_keys") or {}).get(request_key) or "")
                if existing:
                    return self._public(context, needs_input=False)
            now = utc_now()
            previous = context.get("active_task_id")
            if isinstance(previous, str) and previous:
                self._pause_if_active(previous, now)
            task_id = "task-" + uuid.uuid4().hex
            config, _changed = redact(scientific_configuration or {})
            task = self._new_task(task_id, context["context_id"], now, task_name, objective, task_type, config)
            self._write_task(task)
            self._append_task_event(task_id, "task_created", now, context["context_id"])
            ids = list(context.get("associated_task_ids") or [])
            ids.append(task_id)
            context["associated_task_ids"] = ids
            context["active_task_id"] = task_id
            context["last_active_at"] = now
            keys = dict(context.get("request_keys") or {})
            if request_key:
                keys[request_key] = task_id
            context["request_keys"] = keys
            self._write_context(context)
            self._append_context_event(context["context_id"], "task_selected", now, task_id)
            _note_bound_task(task_id)
            created = self._public(context, needs_input=False)
            from .task_archive import record_config_version

            archived = record_config_version(task_id, config if isinstance(config, dict) else {}, source="task_create")
            if not archived.get("ok", True):
                created["record_archive"] = archived
            elif archived.get("config_version"):
                created["config_version"] = archived["config_version"]
            return created
        finally:
            self.store.unlock(lock)

    def task_get(self, task_id: str) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            self.store.ensure()
            task = self._read_task(require_task_id(task_id))
            return {"ok": True, "task": _task_view(task, include_configuration=True)}
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def task_list(self, handle: str | None = None) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            if handle:
                context = self._open_context_body(handle)
                ids = [str(item) for item in context.get("associated_task_ids") or []]
            else:
                self.store.ensure()
                ids = [
                    path.name
                    for path in sorted((self.store.directory / "tasks").glob("task-*"))
                    if path.is_dir() and _TASK.fullmatch(path.name)
                ]
            tasks = []
            for task_id in ids:
                try:
                    tasks.append(_task_view(self._read_task(task_id), include_configuration=False))
                except StoreError:
                    continue
            return {"ok": True, "tasks": tasks}
        except StoreError as exc:
            failed = _failure(exc)
            failed["tasks"] = []
            return failed
        finally:
            self.store.unlock(lock)

    def task_resume(self, handle: str, task_id: str | None) -> dict[str, Any]:
        """Attach a task and read its ledger. Does not submit or create a task."""
        activated = self._activate(handle, task_id, event="task_resumed")
        if not activated.get("ok") or not activated.get("task_id"):
            return activated
        from .task_plan import resume_formal_task

        try:
            activated["ledger"] = resume_formal_task(str(activated["task_id"]), manager=self)
        except StoreError as exc:
            activated["ledger"] = _failure(exc)
        activated["executes"] = False
        activated["submitted"] = False
        activated["created_task"] = False
        activated["authority"] = "task_ledger"
        return activated

    def task_switch(self, handle: str, task_id: str | None) -> dict[str, Any]:
        return self._activate(handle, task_id, event="task_switched")

    def task_close(self, handle: str, task_id: str | None = None) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            context = self._open_context_body(handle)
            chosen = str(task_id or context.get("active_task_id") or "").strip()
            if not chosen:
                return self._public(context, needs_input=True, detail="close_task requires task_id")
            task = self._read_task(require_task_id(chosen))
            now = utc_now()
            task["status"] = "archived"
            task["updated_at"] = now
            self._write_task(task)
            self._append_task_event(chosen, "task_closed", now, context["context_id"])
            if context.get("active_task_id") == chosen:
                context["active_task_id"] = None
                _note_bound_task(None)
            context["last_active_at"] = now
            self._write_context(context)
            return self._public(context, needs_input=False)
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def task_update_configuration(
        self,
        handle: str,
        *,
        task_id: str | None = None,
        scientific_configuration: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        source: str = "configuration_update",
    ) -> dict[str, Any]:
        """Update scientific configuration on one existing task.

        Creates a new immutable ``config_version``. Does not mint a task id,
        does not switch the active task unless ``task_id`` names the active one,
        and does not rewrite older versions. Identical payloads are idempotent.
        """
        if not isinstance(scientific_configuration, dict):
            return {
                "ok": False,
                "error": "configuration_required",
                "detail": "update requires scientific_configuration as an object",
                "context_handle": handle or None,
            }
        lock = self.store.lock()
        try:
            context = self._open_context_body(handle)
            chosen = str(task_id or context.get("active_task_id") or "").strip()
            if not chosen:
                return {
                    "ok": False,
                    "error": "task_required",
                    "detail": "update requires an explicit task_id or an active task",
                    "context_handle": context["context_id"],
                    "needs_input": True,
                }
            safe = require_task_id(chosen)
            task = self._read_task(safe)
            associated = {str(item) for item in context.get("associated_task_ids") or []}
            if safe not in associated and context.get("active_task_id") != safe:
                return {
                    "ok": False,
                    "error": "task_not_associated",
                    "detail": "Pass a task_id associated with this context, or resume it first.",
                    "context_handle": context["context_id"],
                    "task_id": safe,
                }
            request_key = str(client_request_id or "").strip()
            update_keys = dict(context.get("update_request_keys") or {})
            if request_key and request_key in update_keys:
                remembered = update_keys[request_key]
                if isinstance(remembered, dict) and remembered.get("task_id") == safe:
                    view = self._public(context, needs_input=False)
                    view["task_id"] = safe
                    view["config_version"] = remembered.get("config_version")
                    view["unchanged"] = bool(remembered.get("unchanged"))
                    view["idempotent"] = True
                    return view
            config, _changed = redact(scientific_configuration)
            if not isinstance(config, dict):
                return {
                    "ok": False,
                    "error": "configuration_invalid",
                    "detail": "scientific_configuration must redact to an object",
                    "context_handle": context["context_id"],
                    "task_id": safe,
                }
            now = utc_now()
            previous_version = task.get("current_config_version")
            previous_config = dict(task.get("scientific_configuration") or {})
            # Stage the live fields only after the archive write succeeds so a
            # failed version append cannot leave a partial update.
            from .task_archive import record_config_version

            archived = record_config_version(
                safe,
                config,
                source=str(source or "configuration_update").strip() or "configuration_update",
            )
            if not archived.get("ok", True):
                return {
                    "ok": False,
                    "error": archived.get("error") or "archive_failed",
                    "detail": archived.get("detail"),
                    "context_handle": context["context_id"],
                    "task_id": safe,
                    "current_config_version": previous_version,
                }
            # Reload after the archive write; record_config_version owns the
            # scientific_configuration and current_config_version fields.
            task = self._read_task(safe)
            task["updated_at"] = now
            self._write_task(task)
            unchanged = bool(archived.get("unchanged"))
            version = archived.get("config_version")
            if not unchanged:
                self._append_task_event(
                    safe,
                    "configuration_changed",
                    now,
                    context["context_id"],
                    detail={
                        "config_version": version,
                        "previous_config_version": previous_version,
                        "source": archived.get("source") or source,
                        "caller": "context_resolve",
                        "action": "update",
                    },
                )
            context["last_active_at"] = now
            if request_key:
                update_keys[request_key] = {
                    "task_id": safe,
                    "config_version": version,
                    "unchanged": unchanged,
                }
                context["update_request_keys"] = update_keys
            self._write_context(context)
            view = self._public(context, needs_input=False)
            view["task_id"] = safe
            view["config_version"] = version
            view["unchanged"] = unchanged
            view["previous_config_version"] = previous_version
            view["scientific_configuration"] = dict(task.get("scientific_configuration") or previous_config)
            return view
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def task_mark(
        self,
        task_id: str,
        status: str,
        *,
        expected_updated_at: str | None = None,
    ) -> dict[str, Any]:
        """Set a task status without deleting history or starting a run."""
        if status not in _STATUSES:
            return {"ok": False, "error": "status_invalid", "detail": status}
        lock = self.store.lock()
        try:
            self.store.ensure()
            task = self._read_task(require_task_id(task_id))
            if expected_updated_at is not None and task.get("updated_at") != expected_updated_at:
                return {
                    "ok": False,
                    "error": "task_conflict",
                    "detail": "the task changed before this update",
                    "updated_at": task.get("updated_at"),
                }
            task["status"] = status
            task["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            self._write_task(task)
            return {"ok": True, "task": _task_view(task, include_configuration=True)}
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def task_discover(self, handle: str | None = None) -> dict[str, Any]:
        """List tasks in this repository scope. Does not select or resume one."""
        lock = self.store.lock()
        try:
            associated: list[str] = []
            context_id = None
            active = None
            if handle:
                context = self._open_context_body(handle)
                context_id = context["context_id"]
                associated = [str(item) for item in context.get("associated_task_ids") or []]
                active = context.get("active_task_id")
            else:
                self.store.ensure()
            ids = [
                path.name
                for path in sorted((self.store.directory / "tasks").glob("task-*"))
                if path.is_dir() and _TASK.fullmatch(path.name)
            ]
            tasks = []
            for task_id in ids:
                try:
                    view = _task_view(self._read_task(task_id), include_configuration=False)
                except StoreError:
                    continue
                view["associated_with_context"] = task_id in associated
                tasks.append(view)
            return {
                "ok": True,
                "context_handle": context_id,
                "active_task_id": active,
                "tasks": tasks,
                "needs_input": True,
                "detail": "Pass an explicit task_id to resume. No task was selected.",
                "scope_id": self.store.scope_id,
                "client_limitation": CLIENT_LIMITATION,
            }
        except StoreError as exc:
            failed = _failure(exc)
            failed["tasks"] = []
            failed["context_handle"] = handle or None
            return failed
        finally:
            self.store.unlock(lock)

    def create_run(
        self,
        task_id: str,
        *,
        context_id: str | None = None,
        configuration_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record one execution attempt. Does not submit work or rewrite older runs."""
        lock = self.store.lock()
        try:
            self.store.ensure()
            task = self._read_task(require_task_id(task_id))
            now = utc_now()
            run_id = "run-" + uuid.uuid4().hex
            source = configuration_snapshot
            if source is None:
                source = task.get("scientific_configuration") or {}
            snapshot, _changed = redact(source)
            run = {
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "task_id": task["task_id"],
                "context_id": context_id,
                "execution_status": "running",
                "started_at": now,
                "completed_at": None,
                "configuration_snapshot": snapshot if isinstance(snapshot, dict) else {},
                "report_reference": None,
            }
            self.store.write_json(self._run_path(task["task_id"], run_id), run)
            from .task_archive import snapshot_run_parameters

            snapshot_run_parameters(
                task["task_id"],
                run_id,
                configuration=snapshot if isinstance(snapshot, dict) else {},
            )
            self._append_task_event(task["task_id"], "run_created", now, context_id, run_id=run_id)
            task["last_run_id"] = run_id
            task["updated_at"] = now
            self._write_task(task)
            return {"ok": True, "run": run}
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def read_run(self, task_id: str, run_id: str) -> dict[str, Any]:
        if not _RUN.fullmatch(str(run_id or "")):
            return {"ok": False, "error": "run_invalid"}
        lock = self.store.lock()
        try:
            self.store.ensure()
            return {"ok": True, "run": self.store.read_json(self._run_path(require_task_id(task_id), run_id))}
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def resolve_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
        name = str(action or "open").strip().lower()
        bound = bound_resolution() or {}
        handle = str(kwargs.get("context_handle") or bound.get("context_handle") or "").strip()
        try:
            if name == "open" and not handle:
                return self.open_context(
                    client_conversation_id=kwargs.get("client_conversation_id"),
                    client_type=kwargs.get("client_type"),
                )
            if name == "open":
                return self.resolve(handle)
            if name == "close_context":
                return self.close_context(handle)
            if not handle and name == "new_task":
                opened = self.open_context(
                    client_conversation_id=kwargs.get("client_conversation_id"),
                    client_type=kwargs.get("client_type"),
                )
                handle = str(opened["context_handle"])
            if name == "new_task":
                return self.task_create(
                    handle,
                    task_name=kwargs.get("task_name"),
                    objective=kwargs.get("objective"),
                    task_type=kwargs.get("task_type"),
                    scientific_configuration=kwargs.get("scientific_configuration"),
                    client_request_id=kwargs.get("client_request_id"),
                )
            if name == "list":
                return self.task_discover(handle or None)
            if name == "records":
                from .task_archive import read_config_version, read_task_archive

                limit = kwargs.get("records_limit")
                archive = read_task_archive(
                    kwargs.get("task_id"),
                    limit=limit,
                    offset=kwargs.get("records_offset") or 0,
                )
                version = kwargs.get("config_version")
                if archive.get("ok") and version:
                    snapshot = read_config_version(kwargs.get("task_id"), version)
                    archive["requested_config_version"] = snapshot
                if archive.get("ok") and kwargs.get("task_id"):
                    from .task_plan import recover_task

                    try:
                        archive["ledger"] = recover_task(str(kwargs.get("task_id")), manager=self)
                    except StoreError as exc:
                        archive["ledger"] = _failure(exc)
                return archive
            if name in {"resume", "switch", "update", "configuration_changed"} and not handle:
                return {
                    "ok": False,
                    "error": "context_required",
                    "detail": "Open a context, then pass its context_handle with an explicit task_id.",
                    "needs_input": True,
                    "client_limitation": CLIENT_LIMITATION,
                }
            if name == "resume":
                return self.task_resume(handle, kwargs.get("task_id"))
            if name == "switch":
                return self.task_switch(handle, kwargs.get("task_id"))
            if name in {"update", "configuration_changed"}:
                return self.task_update_configuration(
                    handle,
                    task_id=kwargs.get("task_id"),
                    scientific_configuration=kwargs.get("scientific_configuration"),
                    client_request_id=kwargs.get("client_request_id"),
                    source="configuration_update",
                )
            if name == "close_task":
                return self.task_close(handle, kwargs.get("task_id"))
        except StoreError as exc:
            failed = _failure(exc)
            failed["context_handle"] = handle or None
            return failed
        return {"ok": False, "error": "action_invalid", "detail": name, "context_handle": handle or None}

    def close_context(self, handle: str) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            context = self._open_context_body(handle)
            now = utc_now()
            context["context_status"] = "closed"
            context["last_active_at"] = now
            self._write_context(context)
            self._append_context_event(context["context_id"], "context_closed", now, None)
            return self._public(context, needs_input=False)
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def _activate(self, handle: str, task_id: str | None, *, event: str) -> dict[str, Any]:
        lock = self.store.lock()
        try:
            context = self._open_context_body(handle)
            chosen = str(task_id or "").strip()
            if not chosen:
                return self._public(context, needs_input=True, detail=f"{event} requires task_id")
            task = self._read_task(require_task_id(chosen))
            before = _copy_config(task)
            now = utc_now()
            previous = context.get("active_task_id")
            if isinstance(previous, str) and previous and previous != chosen:
                self._pause_if_active(previous, now)
            ids = list(context.get("associated_task_ids") or [])
            if chosen not in ids:
                ids.append(chosen)
            links = list(task.get("associated_context_ids") or [])
            if context["context_id"] not in links:
                links.append(context["context_id"])
            task["associated_context_ids"] = links
            task["status"] = "active"
            task["updated_at"] = now
            task["scientific_configuration"] = before
            self._write_task(task)
            self._append_task_event(chosen, event, now, context["context_id"])
            context["associated_task_ids"] = ids
            context["active_task_id"] = chosen
            context["last_active_at"] = now
            self._write_context(context)
            self._append_context_event(context["context_id"], event, now, chosen)
            _note_bound_task(chosen)
            return self._public(context, needs_input=False)
        except StoreError as exc:
            return _failure(exc)
        finally:
            self.store.unlock(lock)

    def _pause_if_active(self, task_id: str, now: str) -> None:
        try:
            task = self._read_task(task_id)
        except StoreError:
            return
        if task.get("status") != "active":
            return
        task["status"] = "paused"
        task["updated_at"] = now
        self._write_task(task)

    def _open_context_body(self, handle: str) -> dict[str, Any]:
        context = self._load_context(handle)
        if context.get("context_status") != "open":
            raise StoreError("context_invalid", "The context is closed.")
        return context

    def _load_context(self, handle: str) -> dict[str, Any]:
        text = str(handle or "").strip()
        if not _HANDLE.fullmatch(text):
            raise StoreError("context_invalid", "Unknown context handle.")
        self.store.ensure()
        path = self.store.directory / "contexts" / f"{text}.json"
        if not path.is_file():
            raise StoreError("context_invalid", "Unknown context handle.")
        body = self.store.read_json(path)
        if body.get("scope_id") not in self.store.accepted_scope_ids() or body.get("context_id") != text:
            raise StoreError("context_invalid", "The context does not belong to this repository.")
        if not isinstance(body.get("associated_task_ids"), list):
            raise StoreError("record_incomplete", "associated_task_ids is missing")
        return body

    def _read_task(self, task_id: str) -> dict[str, Any]:
        path = self.store.directory / "tasks" / task_id / "task.json"
        if not path.is_file():
            raise StoreError("task_not_found", task_id)
        body = self.store.read_json(path)
        scope = (body.get("provenance") or {}).get("scope_id")
        if body.get("task_id") != task_id or body.get("status") not in _STATUSES or scope not in self.store.accepted_scope_ids():
            raise StoreError("record_invalid", "task.json failed validation")
        return body

    def _new_task(self, task_id, context_id, now, task_name, objective, task_type, config) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "task_type": str(task_type or "footprint").strip() or "footprint",
            "task_name": str(task_name or task_id).strip() or task_id,
            "objective": str(objective or "").strip(),
            "status": "active",
            "created_at": now,
            "updated_at": now,
            "associated_context_ids": [context_id],
            "scientific_configuration": config if isinstance(config, dict) else {},
            "provenance": {"scope_id": self.store.scope_id, "repository": self.store.repository},
            "last_run_id": None,
            "execution_log_path": None,
        }

    def _write_context(self, body: dict[str, Any]) -> None:
        self.store.write_json(self.store.directory / "contexts" / f"{body['context_id']}.json", body)

    def _write_task(self, body: dict[str, Any]) -> None:
        self.store.write_json(self.store.directory / "tasks" / body["task_id"] / "task.json", body)
        self._index("tasks", {
            "task_id": body["task_id"],
            "status": body["status"],
            "name": body.get("task_name"),
            "updated_at": body.get("updated_at"),
        })

    def _run_path(self, task_id: str, run_id: str):
        return self.store.directory / "tasks" / task_id / "runs" / run_id / "run.json"

    def _append_task_event(
        self,
        task_id: str,
        kind: str,
        now: str,
        context_id: str | None,
        run_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        body: dict[str, Any] = {
            "event_id": "evt-" + uuid.uuid4().hex,
            "event": kind,
            "at": now,
            "context_id": context_id,
            "task_id": task_id,
            "run_id": run_id,
        }
        if isinstance(detail, dict) and detail:
            body["detail"] = detail
        self.store.append_jsonl(
            self.store.directory / "tasks" / task_id / "events.jsonl",
            body,
        )

    def _append_context_event(self, context_id: str, kind: str, now: str, task_id: str | None) -> None:
        self.store.append_jsonl(
            self.store.directory / "contexts" / f"{context_id}.events.jsonl",
            {
                "event_id": "evt-" + uuid.uuid4().hex,
                "event": kind,
                "at": now,
                "context_id": context_id,
                "task_id": task_id,
            },
        )

    def _index(self, name: str, body: dict[str, Any]) -> None:
        self.store.append_jsonl(self.store.directory / "index" / f"{name}.jsonl", body)

    def _attach_conversation(self, conversation_id: str, client_type: str | None, context_id: str, now: str) -> None:
        path = self.store.directory / "conversations" / f"{conversation_id}.json"
        if path.is_file():
            body = self.store.read_json(path)
            ids = list(body.get("associated_context_ids") or [])
            if context_id not in ids:
                ids.append(context_id)
            body["associated_context_ids"] = ids
            body["last_active_at"] = now
        else:
            body = {
                "schema_version": SCHEMA_VERSION,
                "conversation_id": conversation_id,
                "client_type": _client_type(client_type),
                "created_at": now,
                "last_active_at": now,
                "associated_context_ids": [context_id],
            }
        self.store.write_json(path, body)

    def _public(self, context: dict[str, Any], *, needs_input: bool, detail: str | None = None) -> dict[str, Any]:
        tasks = []
        for item in context.get("associated_task_ids") or []:
            try:
                tasks.append(_task_view(self._read_task(str(item)), include_configuration=False))
            except StoreError:
                continue
        view = {
            "ok": True,
            "context_handle": context["context_id"],
            "context_status": context.get("context_status"),
            "conversation_id": context.get("conversation_id"),
            "active_task_id": context.get("active_task_id"),
            "task_id": context.get("active_task_id"),
            "tasks": tasks,
            "needs_input": needs_input,
            "scope_id": self.store.scope_id,
            "client_limitation": CLIENT_LIMITATION,
        }
        if detail:
            view["detail"] = detail
        return view


def _conversation_id(value: str | None) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not _CONVERSATION.fullmatch(text):
        raise StoreError("conversation_id_invalid", "client_conversation_id has unsupported characters")
    return text


def _client_type(value: str | None) -> str:
    return str(value or "").strip()[:64]


def _copy_config(task: dict[str, Any]) -> dict[str, Any]:
    config = task.get("scientific_configuration")
    return dict(config) if isinstance(config, dict) else {}


def _task_view(task: dict[str, Any], *, include_configuration: bool) -> dict[str, Any]:
    view = {
        "task_id": task.get("task_id"),
        "task_name": task.get("task_name"),
        "task_type": task.get("task_type"),
        "objective": task.get("objective"),
        "status": task.get("status"),
        "associated_context_ids": list(task.get("associated_context_ids") or []),
        "last_run_id": task.get("last_run_id"),
        "current_config_version": task.get("current_config_version"),
        "updated_at": task.get("updated_at"),
    }
    if include_configuration:
        view["scientific_configuration"] = dict(task.get("scientific_configuration") or {})
    return view


def _failure(exc: StoreError) -> dict[str, Any]:
    return {"ok": False, "error": exc.code, "detail": exc.detail}


def default_repository() -> str:
    override = os.environ.get("YETI_CONTEXT_REPOSITORY", "").strip()
    if override:
        return override
    from .runtime_identity import checkout_root

    return str(checkout_root())


_PLAN_FIELDS = (
    "confirmed", "assay", "genome", "genome_status", "caller", "goal",
    "input_mode", "data_source", "demo_scenario", "demo_packages",
    "user_inputs", "library_scale", "setup_steps", "setup_tools", "stages",
    "metrics_axis", "motif_stage", "direct_inputs", "parameters",
    "step_estimates", "preparation", "units", "out_name",
    "frozen", "frozen_plan_revision", "plan_revision", "task_id", "workflow",
    "method_config_confirmed", "workdir_confirmed", "recommendation",
    "candidates",
)


def save_confirmed_plan(handle: str, plan: dict[str, Any]) -> bool:
    """Save one confirmed plan for this context. Another context does not see it."""
    text = str(handle or "").strip()
    if not _HANDLE.fullmatch(text) or not isinstance(plan, dict) or not plan.get("confirmed"):
        return False
    manager = default_manager()
    lock = manager.store.lock()
    try:
        manager._load_context(text)
        kept = {key: plan[key] for key in _PLAN_FIELDS if key in plan}
        kept["schema_version"] = SCHEMA_VERSION
        kept["confirmed"] = True
        kept["context_handle"] = text
        path = manager.store.directory / "contexts" / f"{text}.confirmed_plan.json"
        manager.store.write_json(path, kept)
        return True
    except StoreError:
        return False
    finally:
        manager.store.unlock(lock)


def load_confirmed_plan(handle: str) -> dict[str, Any] | None:
    """Return the plan saved for this context, or None."""
    text = str(handle or "").strip()
    if not _HANDLE.fullmatch(text):
        return None
    manager = default_manager()
    path = manager.store.directory / "contexts" / f"{text}.confirmed_plan.json"
    if not path.is_file():
        return None
    try:
        body = manager.store.read_json(path)
    except (OSError, ValueError, StoreError):
        return None
    if not isinstance(body, dict) or body.get("context_handle") != text or not body.get("confirmed"):
        return None
    return body


def default_manager() -> ContextManager:
    return ContextManager(default_repository(), default_records_root())


def open_handle(handle: str, manager: ContextManager | None = None) -> dict[str, Any]:
    """Validate a handle for one tool call. Does not create a context."""
    try:
        return (manager or default_manager()).resolve(handle)
    except StoreError as exc:
        failed = _failure(exc)
        failed["context_handle"] = str(handle or "")
        return failed
