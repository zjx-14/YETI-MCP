"""Task and run archive indexes.

Physical files stay under the existing scope directory. Reports and job files
are referenced, not copied. Autopilot log lines are also appended under the
run that already owns them. A context with no task writes pending records
beside that context. Those records are not rewritten onto a task later. A call
with no context writes under ``unassigned/`` and does not pick a previous task.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from contextvars import ContextVar

from .context_store import SCHEMA_VERSION, utc_now
from .execution_log import redact

_EXECUTION: ContextVar[dict[str, Any] | None] = ContextVar("yeti_execution_archive", default=None)

_ARCHIVE_SECRET = (
    "password",
    "secret",
    "token",
    "api_key",
    "credential",
    "passwd",
    "authorization",
    "private_key",
    "access_key",
)
_ENV_KEYS = {"env", "environ", "env_vars", "environment_variables"}
_CALL_STATUSES = {"ok", "error", "invalid", "cancelled"}
_ASSIGN = re.compile(
    r"(?i)([\"']?(?:password|secret|token|api_key|credential|authorization|private_key|access_key)[\"']?\s*[:=]\s*).*"
)


def _enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("YETI_CONTEXT_RECORDS_ROOT"):
        return False
    return True


def _manager():
    from .context_manager import default_manager

    return default_manager()


def _redact_archive(value: Any) -> Any:
    """Redact secret keys and environment maps. Ordinary string values stay."""

    def walk(obj: Any) -> Any:
        if isinstance(obj, str):
            return _ASSIGN.sub(r"\1<redacted>", obj)
        if isinstance(obj, dict):
            out: dict[Any, Any] = {}
            for key, item in obj.items():
                low = str(key).lower()
                if low in _ENV_KEYS or any(part in low for part in _ARCHIVE_SECRET):
                    out[key] = "<redacted>"
                else:
                    out[key] = walk(item)
            return out
        if isinstance(obj, list):
            return [walk(item) for item in obj]
        return obj

    cleaned, _changed = redact(walk(value))
    return cleaned


def _redact_error(message: str | None) -> str | None:
    if message is None:
        return None
    text = _ASSIGN.sub(r"\1<redacted>", str(message).replace("\n", " "))
    return text


def _safe_summary(value: Any) -> Any:
    cleaned = _redact_archive(value)
    try:
        json.dumps(cleaned, default=str)
    except (TypeError, ValueError):
        return {"summary": str(type(value).__name__), "truncated": True}
    return cleaned


def _write(path: Path, body: dict[str, Any]) -> None:
    store = _manager().store
    store.ensure()
    store.write_json(path, body)


def _append(path: Path, body: dict[str, Any]) -> None:
    store = _manager().store
    store.ensure()
    store.append_jsonl(path, body)


def _task_root(task_id: str) -> Path:
    from .context_manager import require_task_id

    return _manager().store.directory / "tasks" / require_task_id(task_id)


def _pending_root(context_id: str | None) -> Path:
    base = _manager().store.directory
    if context_id:
        return base / "contexts" / context_id / "pending"
    return base / "unassigned"


@contextmanager
def _locked() -> Iterator[Any]:
    """Hold the scope lock. A caller that already holds it is not deadlocked."""
    store = _manager().store
    handle = store.lock()
    try:
        yield store
    finally:
        store.unlock(handle)


def _call_status(ok: bool, status: str | None) -> str:
    if ok:
        return "ok"
    chosen = str(status or "error")
    if chosen not in _CALL_STATUSES or chosen == "ok":
        return "error"
    return chosen


def record_config_version(
    task_id: str,
    configuration: dict[str, Any] | None,
    *,
    source: str,
    validated: bool = True,
) -> dict[str, Any]:
    """Append one immutable config snapshot. The same bytes are not written twice."""
    if not _enabled():
        return {"ok": True, "skipped": True}
    try:
        with _locked():
            root = _task_root(task_id)
            if not (root / "task.json").is_file():
                return {"ok": False, "error": "task_not_found", "detail": task_id}
            history_path = root / "config" / "config-history.jsonl"
            history = _manager().store.read_jsonl(history_path)
            snapshot = _redact_archive(configuration or {})
            if not isinstance(snapshot, dict):
                snapshot = {}
            canonical = json.dumps(snapshot, sort_keys=True, default=str)
            if history:
                relative_last = str(history[-1].get("path") or "")
                last = root / relative_last if relative_last else None
                if last is not None and last.is_file():
                    previous = json.loads(last.read_text(encoding="utf-8")).get("scientific_configuration")
                    if json.dumps(previous, sort_keys=True, default=str) == canonical:
                        return {"ok": True, "config_version": history[-1].get("config_version"), "unchanged": True}
            used = {
                int(str(row.get("config_version"))[1:])
                for row in history
                if str(row.get("config_version") or "").startswith("v")
                and str(row.get("config_version"))[1:].isdigit()
            }
            version_n = (max(used) if used else 0) + 1
            relative = f"config/config-v{version_n:03d}.json"
            while (root / relative).is_file():
                version_n += 1
                relative = f"config/config-v{version_n:03d}.json"
            version = f"v{version_n:03d}"
            body = {
                "schema_version": SCHEMA_VERSION,
                "task_id": task_id,
                "config_version": version,
                "recorded_at": utc_now(),
                "source": source,
                "validated": bool(validated),
                "scientific_configuration": snapshot,
                "resource_configuration": None,
                "runtime_environment": None,
            }
            _write(root / relative, body)
            _append(history_path, {
                "task_id": task_id,
                "config_version": version,
                "recorded_at": body["recorded_at"],
                "source": source,
                "path": relative,
            })
            task_path = root / "task.json"
            task = json.loads(task_path.read_text(encoding="utf-8"))
            task["current_config_version"] = version
            task["scientific_configuration"] = snapshot
            _write(task_path, task)
            return {"ok": True, "config_version": version, "path": str(root / relative)}
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def read_config_version(task_id: str, config_version: str | None = None) -> dict[str, Any]:
    """Return the latest scientific configuration, or one historical version.

    Historical snapshots stay immutable. Omitting ``config_version`` returns
    the task's current version without rewriting history.
    """
    if not _enabled():
        return {"ok": True, "skipped": True}
    try:
        with _locked():
            root = _task_root(task_id)
            task_path = root / "task.json"
            if not task_path.is_file():
                return {"ok": False, "error": "task_not_found", "detail": task_id}
            task = json.loads(task_path.read_text(encoding="utf-8"))
            history = _manager().store.read_jsonl(root / "config" / "config-history.jsonl")
            wanted = str(config_version or task.get("current_config_version") or "").strip()
            if not wanted:
                return {
                    "ok": True,
                    "task_id": task_id,
                    "config_version": None,
                    "scientific_configuration": task.get("scientific_configuration") or {},
                    "history": history,
                    "is_current": True,
                }
            row = next((item for item in history if item.get("config_version") == wanted), None)
            if row is None:
                return {
                    "ok": False,
                    "error": "config_version_not_found",
                    "detail": wanted,
                    "task_id": task_id,
                    "current_config_version": task.get("current_config_version"),
                }
            relative = str(row.get("path") or "")
            snapshot_path = root / relative if relative else None
            if snapshot_path is None or not snapshot_path.is_file():
                return {"ok": False, "error": "config_snapshot_missing", "detail": wanted}
            body = json.loads(snapshot_path.read_text(encoding="utf-8"))
            return {
                "ok": True,
                "task_id": task_id,
                "config_version": wanted,
                "recorded_at": body.get("recorded_at") or row.get("recorded_at"),
                "source": body.get("source") or row.get("source"),
                "scientific_configuration": body.get("scientific_configuration") or {},
                "is_current": wanted == task.get("current_config_version"),
                "current_config_version": task.get("current_config_version"),
                "history": history,
            }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def snapshot_run_parameters(
    task_id: str,
    run_id: str,
    *,
    configuration: dict[str, Any] | None = None,
    request_plan: dict[str, Any] | None = None,
    confirmed_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write this attempt's parameter snapshot once. Resume does not replace it."""
    if not _enabled():
        return {"ok": True, "skipped": True}
    try:
        with _locked():
            return _snapshot_run_parameters_locked(
                task_id,
                run_id,
                configuration=configuration,
                request_plan=request_plan,
                confirmed_run=confirmed_run,
            )
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def _snapshot_run_parameters_locked(
    task_id: str,
    run_id: str,
    *,
    configuration: dict[str, Any] | None = None,
    request_plan: dict[str, Any] | None = None,
    confirmed_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = _task_root(task_id) / "runs" / run_id / "parameters"
    target = root / "config_snapshot.json"
    if target.is_file():
        return {"ok": True, "unchanged": True, "path": str(target)}
    task = json.loads((_task_root(task_id) / "task.json").read_text(encoding="utf-8"))
    config = _redact_archive(configuration if configuration is not None else task.get("scientific_configuration") or {})
    plan = _redact_archive(request_plan or {})
    confirmed = _redact_archive(confirmed_run or {})
    _write(target, {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "run_id": run_id,
        "config_version": task.get("current_config_version"),
        "scientific_configuration": config if isinstance(config, dict) else {},
        "request_plan": plan if isinstance(plan, dict) else {},
        "confirmed_run": confirmed if isinstance(confirmed, dict) else {},
    })
    if isinstance(plan, dict) and plan:
        _write(root / "request_plan.json", {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "run_id": run_id,
            "request_plan": plan,
        })
    if isinstance(confirmed, dict) and confirmed:
        _write(root / "confirmed_run.json", {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "run_id": run_id,
            "confirmed_run": confirmed,
        })
    return {"ok": True, "path": str(target), "config_version": task.get("current_config_version")}


def _frozen_revision(task_id: str | None) -> int | None:
    if not task_id:
        return None
    try:
        from .task_plan import load_plan

        loaded = load_plan(task_id)
    except Exception:
        return None
    plan = loaded.get("plan") if isinstance(loaded, dict) else None
    if not isinstance(plan, dict) or not plan.get("frozen"):
        return None
    revision = plan.get("plan_revision")
    return int(revision) if isinstance(revision, int) else None


def record_tool_exchange(
    tool_name: str,
    arguments: dict[str, Any] | None,
    result: Any,
    *,
    ok: bool,
    elapsed_s: float,
    error: str | None = None,
    started_at: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Persist one received tool call. Does not rerun the tool."""
    if not _enabled():
        return {"ok": True, "skipped": True}
    try:
        from .context_manager import bound_resolution, resolve_tool_task_id
        from .execution_record import provenance_attempt_ids
        from .runtime_identity import planning_runtime

        bound = bound_resolution() or {}
        resolved = resolve_tool_task_id(arguments if isinstance(arguments, dict) else None)
        if not resolved.get("ok"):
            return {
                "ok": False,
                "error": resolved.get("error") or "task_invalid",
                "detail": resolved.get("detail"),
                "source": resolved.get("source"),
                "task_id": resolved.get("task_id"),
                "written": False,
            }
        task_id = resolved.get("task_id")
        attribution_source = resolved.get("source")
        context_id = str(bound.get("context_handle") or "").strip() or None
        run_id, execution_id = provenance_attempt_ids()
        if task_id and run_id is None:
            run_bucket = "pre-run"
        elif run_id:
            run_bucket = run_id
        else:
            run_bucket = None
        now = utc_now()
        interaction_id = "int-" + uuid.uuid4().hex
        call_id = "call-" + uuid.uuid4().hex
        stored_status = _call_status(ok, status)
        runtime = planning_runtime()
        interaction = {
            "schema_version": SCHEMA_VERSION,
            "interaction_id": interaction_id,
            "interaction_type": "tool_call",
            "task_id": task_id,
            "context_id": context_id,
            "run_id": run_id,
            "tool_name": tool_name,
            "timestamp": started_at or now,
            "request_summary": _safe_summary(arguments or {}),
            "attribution": "unassigned" if task_id is None else "task",
            "attribution_source": attribution_source,
        }
        call = {
            "schema_version": SCHEMA_VERSION,
            "call_id": call_id,
            "interaction_id": interaction_id,
            "task_id": task_id,
            "run_id": run_id,
            "execution_id": execution_id,
            "context_id": context_id,
            "tool_name": tool_name,
            "started_at": started_at or now,
            "finished_at": now,
            "duration": round(float(elapsed_s), 4),
            "status": stored_status,
            "input_summary": _safe_summary(arguments or {}),
            "output_summary": _safe_summary(result),
            "error_type": None if ok else stored_status,
            "error_message": None if ok else _redact_error(error),
            "runtime_identity": runtime,
            "executor_id": None,
            "attribution": "unassigned" if task_id is None else "task",
            "attribution_source": attribution_source,
            "plan_revision": _frozen_revision(task_id),
        }
        with _locked():
            if task_id:
                root = _task_root(task_id)
                if not (root / "task.json").is_file():
                    return {"ok": False, "error": "task_not_found", "detail": task_id}
                _write(root / "interactions" / f"interaction-{interaction_id}.json", interaction)
                _append(root / "interactions" / "index.jsonl", {
                    "interaction_id": interaction_id,
                    "task_id": task_id,
                    "run_id": run_id,
                    "timestamp": interaction["timestamp"],
                    "tool_name": tool_name,
                })
                bucket = root / "tool_calls" / (run_bucket or "pre-run")
                _write(bucket / f"call-{call_id}.json", call)
                _append(root / "tool_calls" / "index.jsonl", {
                    "call_id": call_id,
                    "interaction_id": interaction_id,
                    "task_id": task_id,
                    "run_id": run_id,
                    "tool_name": tool_name,
                    "started_at": call["started_at"],
                    "status": stored_status,
                })
            else:
                return {
                    "ok": False,
                    "error": "task_not_bound" if context_id else "context_required",
                    "detail": "An execution record is not written without a registry task.",
                    "written": False,
                }
        return {
            "ok": True,
            "interaction_id": interaction_id,
            "call_id": call_id,
            "task_id": task_id,
            "run_id": run_id,
            "status": stored_status,
            "attribution_source": attribution_source,
        }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def _plain_text(value: Any, field: str) -> tuple[str | None, dict[str, Any] | None]:
    text = value if isinstance(value, str) else ""
    if not text.strip():
        return None, {"ok": False, "error": "dialogue_incomplete", "detail": f"{field} is empty"}
    return text, None


def _choice_card(slot: str | None) -> dict[str, Any] | None:
    if not str(slot or "").strip():
        return None
    from .choice_prompts import prompt_fixed_choice

    card = prompt_fixed_choice(str(slot).strip())
    if not isinstance(card, dict) or card.get("ok") is False or not card.get("options"):
        return None
    return card


def _card_options(card: dict[str, Any]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for item in card.get("options") or []:
        if not isinstance(item, dict) or not str(item.get("id") or "").strip():
            continue
        rows.append({
            "id": str(item.get("id")),
            "label": str(item.get("label_en") or item.get("label_zh") or ""),
            "explanation": str(item.get("explanation_zh") or ""),
            "judgment": str(item.get("judgment_zh") or ""),
        })
    return rows


def _submitted_options(options: Any) -> tuple[list[dict[str, str]] | None, dict[str, Any] | None]:
    if options is None:
        return None, None
    if not isinstance(options, list) or not options:
        return None, {"ok": False, "error": "dialogue_incomplete", "detail": "options must list each offered choice"}
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in options:
        if isinstance(item, str):
            option_id = item.strip()
            label = explanation = judgment = ""
        elif isinstance(item, dict):
            option_id = str(item.get("id") or "").strip()
            label = str(item.get("label") or item.get("label_en") or item.get("label_zh") or "")
            explanation = str(item.get("explanation") or item.get("explanation_zh") or "")
            judgment = str(item.get("judgment") or item.get("judgment_zh") or "")
        else:
            return None, {"ok": False, "error": "dialogue_incomplete", "detail": "each option needs an id"}
        if not option_id or option_id in seen:
            return None, {"ok": False, "error": "dialogue_incomplete", "detail": "each option id must be unique"}
        seen.add(option_id)
        rows.append({
            "id": option_id,
            "label": label,
            "explanation": explanation,
            "judgment": judgment,
        })
    return rows, None


def _resolve_choice(
    slot: str | None,
    selected_id: str | None,
    options: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Pair a reply with the options that belong to it.

    A fixed-choice slot stores that slot's full option list. Any list the
    caller also passes must be the same ids. Other turns store the offered
    list when the caller passes one.
    """
    chosen = str(selected_id or "").strip() or None
    card = _choice_card(slot)
    submitted, error = _submitted_options(options)
    if error:
        return None, error
    if card is not None:
        official = _card_options(card)
        allowed = {row["id"] for row in official}
        if not chosen:
            return None, {
                "ok": False,
                "error": "dialogue_incomplete",
                "detail": "a fixed-choice reply needs selected_id",
                "allowed_values": sorted(allowed),
            }
        if chosen not in allowed:
            return None, {
                "ok": False,
                "error": "dialogue_incomplete",
                "detail": f"selected_id {chosen!r} is not one of this slot's options",
                "allowed_values": sorted(allowed),
            }
        if submitted is not None and {row["id"] for row in submitted} != allowed:
            return None, {
                "ok": False,
                "error": "dialogue_incomplete",
                "detail": "options must be this slot's full option list",
                "allowed_values": sorted(allowed),
            }
        return {"slot": str(card.get("slot") or slot), "selected_id": chosen, "options": official}, None
    if submitted is not None and not chosen:
        return None, {"ok": False, "error": "dialogue_incomplete", "detail": "selected_id is missing"}
    if chosen and (submitted is None or chosen not in {row["id"] for row in submitted}):
        return None, {
            "ok": False,
            "error": "dialogue_incomplete",
            "detail": "selected_id is not one of the offered options",
        }
    return {
        "slot": str(slot).strip() or None if slot else None,
        "selected_id": chosen,
        "options": submitted,
    }, None


def record_dialogue_turn(
    *,
    assistant_text: str,
    user_text: str,
    slot: str | None = None,
    selected_id: str | None = None,
    options: Any = None,
) -> dict[str, Any]:
    """Append one shown reply to the bound task. Does not read the host chat.

    ``assistant_text`` and ``user_text`` are stored as submitted. A known
    fixed-choice slot also stores that slot's full option list and the
    selected id. A missing context or task does not create one.
    """
    shown, error = _plain_text(assistant_text, "assistant_text")
    if error:
        return error
    reply, error = _plain_text(user_text, "user_text")
    if error:
        return error
    choice, error = _resolve_choice(slot, selected_id, options)
    if error:
        return error
    assert shown is not None and reply is not None and choice is not None
    if not _enabled():
        return {"ok": True, "skipped": True, "stored": False}
    try:
        from .context_manager import bound_resolution, resolve_tool_task_id
        from .runtime_guard import checkpoint_execution, note_completed

        checkpoint_execution("dialogue")
        resolved = resolve_tool_task_id(None)
        if not resolved.get("ok"):
            failed = dict(resolved)
            failed["written"] = False
            return failed
        task_id = str(resolved["task_id"])
        bound = bound_resolution() or {}
        context_id = str(bound.get("context_handle") or resolved.get("context_handle") or "").strip() or None
        now = utc_now()
        interaction_id = "int-" + uuid.uuid4().hex
        with _locked():
            root = _task_root(task_id)
            if not (root / "task.json").is_file():
                return {"ok": False, "error": "task_not_found", "detail": task_id, "written": False}
            index_path = root / "dialogue" / "index.jsonl"
            seq = len(_manager().store.read_jsonl(index_path)) + 1
            turn = {
                "schema_version": SCHEMA_VERSION,
                "interaction_id": interaction_id,
                "interaction_type": "dialogue",
                "task_id": task_id,
                "context_id": context_id,
                "seq": seq,
                "timestamp": now,
                "slot": choice["slot"],
                "assistant_text": shown,
                "user_text": reply,
                "options": choice["options"],
                "selected_id": choice["selected_id"],
            }
            stored = _safe_summary(turn)
            if not isinstance(stored, dict):
                return {"ok": False, "error": "dialogue_incomplete", "detail": "the turn could not be stored"}
            path = root / "interactions" / f"interaction-{interaction_id}.json"
            _write(path, stored)
            _append(root / "interactions" / "index.jsonl", {
                "interaction_id": interaction_id,
                "interaction_type": "dialogue",
                "task_id": task_id,
                "seq": seq,
                "timestamp": now,
                "slot": stored.get("slot"),
                "selected_id": stored.get("selected_id"),
            })
            _append(index_path, {
                "seq": seq,
                "interaction_id": interaction_id,
                "timestamp": now,
                "slot": stored.get("slot"),
                "selected_id": stored.get("selected_id"),
                "path": str(path),
            })
        note_completed({"action": "dialogue", "command": str(path), "ok": True})
        return {
            "ok": True,
            "stored": True,
            "interaction_id": interaction_id,
            "task_id": task_id,
            "context_handle": context_id,
            "seq": seq,
            "slot": stored.get("slot"),
            "selected_id": stored.get("selected_id"),
            "options": stored.get("options"),
            "path": str(path),
        }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc), "written": False}


def note_job(record: dict[str, Any], path: str) -> dict[str, Any]:
    """Index a job file that already exists. Does not copy it or query a scheduler."""
    if not _enabled():
        return {"ok": True, "skipped": True}
    task_id = str(record.get("task_id") or "").strip()
    if not task_id:
        return {"ok": True, "attribution": "unassigned"}
    try:
        with _locked():
            root = _task_root(task_id)
            if not (root / "task.json").is_file():
                return {"ok": False, "error": "task_not_found"}
            _append(root / "provenance" / "jobs.jsonl", {
                "task_id": task_id,
                "run_id": record.get("run_id"),
                "execution_id": record.get("execution_id"),
                "executor_id": record.get("executor_id"),
                "job_id": record.get("job_id"),
                "path": path,
                "recorded_at": utc_now(),
            })
            return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def bind_execution_archive(record: dict[str, Any] | None):
    """Remember the attempt whose log lines should be archived. Does not start a run."""
    return _EXECUTION.set(record if isinstance(record, dict) else None)


def reset_execution_archive(token) -> None:
    if token is not None:
        _EXECUTION.reset(token)


def _one_line(value: Any) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ")


def _expected_log_line(event: dict[str, Any]) -> str:
    return f"[{event.get('at')}] {_one_line(event.get('message'))}"


def _log_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append_log_text(path: Path, text: str) -> None:
    """Append log text. A torn previous line stays visible on its own line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = text.encode("utf-8")
    if not blob.endswith(b"\n"):
        blob += b"\n"
    if path.is_file() and path.stat().st_size:
        with path.open("rb") as existing:
            existing.seek(-1, os.SEEK_END)
            if existing.read(1) != b"\n":
                blob = b"\n" + blob
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        view = blob
        while view:
            wrote = os.write(fd, view)
            if wrote <= 0:
                raise OSError(f"{path.name} append wrote nothing")
            view = view[wrote:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _repair_execution_log(events_path: Path, log_path: Path) -> dict[str, Any]:
    """Copy event lines that the log does not yet have. Does not rewrite events."""
    events = _manager().store.read_jsonl(events_path) if events_path.is_file() else []
    existing = _log_lines(log_path)
    expected = [_expected_log_line(event) for event in events]
    if existing == expected:
        return {"ok": True, "consistent": True, "repaired": False}
    if len(existing) > len(expected) or existing != expected[: len(existing)]:
        return {
            "ok": False,
            "consistent": False,
            "repaired": False,
            "error": "archive_inconsistent",
            "detail": "execution log does not match the event prefix",
        }
    missing = expected[len(existing):]
    if missing:
        _append_log_text(log_path, "\n".join(missing))
    return {"ok": True, "consistent": True, "repaired": bool(missing), "repaired_lines": len(missing)}


def _write_consistency(run_root: Path, body: dict[str, Any]) -> None:
    _write(run_root / "execution" / "consistency.json", {
        "schema_version": SCHEMA_VERSION,
        **body,
    })


def _execution_files(run_id: str) -> dict[str, str]:
    return {
        "run": "run.json",
        "execution": "execution/execution.json",
        "events": "execution/events.jsonl",
        "log": "logs/execution.log",
        "parameters": "parameters/config_snapshot.json",
        "report": "report/manifest.json",
        "tool_calls": f"../../tool_calls/{run_id}",
        "jobs": "../../provenance/jobs.jsonl",
    }


def append_paired_execution_event(
    task_id: str,
    run_id: str,
    event: dict[str, Any],
    *,
    status: str | None = None,
    session_log_name: str | None = None,
    source_note: str | None = None,
) -> dict[str, Any]:
    """Append one run event and the matching ``execution.log`` line.

    ``event`` must include ``at`` and ``message`` so integrity line counts match.
    Prior events are not rewritten. Missing log lines that already match the
    event prefix may be copied forward before the new line (autopilot contract).
    A log write failure after the event is stored returns ``ok: false`` and does
    not claim a consistent archive.
    """
    if not _enabled():
        return {"ok": True, "skipped": True}
    try:
        from .context_manager import require_task_id

        safe = require_task_id(task_id)
        chosen_run = str(run_id or "").strip()
        if not chosen_run:
            return {"ok": False, "error": "run_required", "task_id": safe}
        body = dict(event)
        if not str(body.get("message") or "").strip():
            return {
                "ok": False,
                "error": "event_invalid",
                "detail": "paired execution events require a non-empty message",
                "task_id": safe,
                "run_id": chosen_run,
            }
        body["task_id"] = safe
        body["run_id"] = chosen_run
        body["message"] = _one_line(body.get("message"))
        if "at" not in body or not body.get("at"):
            body["at"] = utc_now()
        with _locked():
            root = _task_root(safe)
            if not (root / "task.json").is_file():
                return {"ok": False, "error": "task_not_found", "detail": safe}
            run_root = root / "runs" / chosen_run
            if not (run_root / "run.json").is_file():
                return {"ok": False, "error": "run_not_found", "detail": chosen_run, "task_id": safe}
            events_path = run_root / "execution" / "events.jsonl"
            log_path = run_root / "logs" / "execution.log"
            prior = _repair_execution_log(events_path, log_path)
            repaired = bool(prior.get("repaired"))
            if not prior.get("ok", True):
                try:
                    _write_consistency(run_root, {
                        "consistent": False,
                        "repaired": False,
                        "detail": prior.get("detail"),
                    })
                except Exception:
                    pass
                return {
                    "ok": False,
                    "error": "archive_failed",
                    "consistent": False,
                    "repaired": False,
                    "detail": prior.get("detail"),
                    "task_id": safe,
                    "run_id": chosen_run,
                }
            execution_id = body.get("execution_id")
            _append(events_path, body)
            try:
                _append_log_text(log_path, _expected_log_line(body))
            except OSError as exc:
                try:
                    recovered = _repair_execution_log(events_path, log_path)
                except OSError:
                    recovered = {"ok": False, "consistent": False}
                if not (recovered.get("ok") and recovered.get("consistent")):
                    try:
                        _write_consistency(run_root, {
                            "consistent": False,
                            "repaired": False,
                            "events_written": True,
                            "log_written": False,
                            "detail": str(exc),
                        })
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": "archive_failed",
                        "consistent": False,
                        "repaired": False,
                        "events_written": True,
                        "log_written": False,
                        "detail": str(exc),
                        "task_id": safe,
                        "run_id": chosen_run,
                    }
                repaired = True
            files = _execution_files(chosen_run)
            exec_status = status if status is not None else body.get("status")
            _write(run_root / "execution" / "execution.json", {
                "schema_version": SCHEMA_VERSION,
                "task_id": safe,
                "run_id": chosen_run,
                "execution_id": execution_id,
                "status": exec_status,
                "events": files["events"],
                "log": files["log"],
                "session_log_name": session_log_name or "execution.log",
                "source": source_note or (
                    "paired event and log lines; the state file is not copied"
                ),
            })
            _write(run_root / "manifest.json", {
                "schema_version": SCHEMA_VERSION,
                "task_id": safe,
                "run_id": chosen_run,
                "execution_id": execution_id,
                "files": files,
            })
            if repaired:
                _write_consistency(run_root, {
                    "consistent": True,
                    "repaired": True,
                    "detail": "execution log lines were copied from events",
                })
            return {
                "ok": True,
                "task_id": safe,
                "run_id": chosen_run,
                "consistent": True,
                "repaired": repaired,
            }
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def append_execution_line(line: str, record: dict[str, Any] | None = None) -> dict[str, Any]:
    """Archive one autopilot log line for its own run.

    The caller is ``workflow_autopilot._append_log``. The session log remains
    the execution-host copy. This file is the task-scoped copy of that same
    line. A missing task id writes nothing. If the event is stored and the
    log copy is not, the result says so and does not claim a clean archive.
    """
    if not _enabled():
        return {"ok": True, "skipped": True}
    source = record if isinstance(record, dict) else _EXECUTION.get()
    if not isinstance(source, dict):
        return {"ok": True, "skipped": True}
    task_id = str(source.get("task_id") or "").strip()
    run_id = str(source.get("run_id") or "").strip()
    if not task_id or not run_id:
        return {"ok": True, "skipped": True, "attribution": "unassigned"}
    try:
        from .context_manager import require_task_id

        safe = require_task_id(task_id)
    except Exception:
        return {"ok": True, "skipped": True, "attribution": "unassigned"}
    if not (_task_root(safe) / "task.json").is_file():
        return {"ok": True, "skipped": True, "attribution": "unassigned", "detail": "task_not_found"}
    event = {
        "task_id": safe,
        "run_id": run_id,
        "execution_id": source.get("execution_id"),
        "at": utc_now(),
        "message": _one_line(line),
        "status": source.get("status"),
    }
    return append_paired_execution_event(
        safe,
        run_id,
        event,
        status=source.get("status"),
        session_log_name="autopilot.log",
        source_note="same lines as the autopilot log; the state file is not copied",
    )


def note_report(task_id: str, run_id: str, paths: dict[str, str], execution_id: str | None) -> dict[str, Any]:
    """Point at published reports. Does not copy them or assign a missing task."""
    if not _enabled() or not task_id or not run_id:
        return {"ok": True, "skipped": True}
    try:
        with _locked():
            return _note_report_locked(task_id, run_id, paths, execution_id)
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def _note_report_locked(task_id: str, run_id: str, paths: dict[str, str], execution_id: str | None) -> dict[str, Any]:
    try:
        root = _task_root(task_id) / "runs" / run_id / "report"
        target = root / "manifest.json"
        if target.is_file():
            return {"ok": True, "unchanged": True, "path": str(target)}
        _write(target, {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "run_id": run_id,
            "execution_id": execution_id,
            "attribution": "task",
            "reports": dict(paths),
            "report_files": {
                key: _report_file_name(key, value)
                for key, value in paths.items()
                if isinstance(value, str)
            },
            "assets": "referenced by the notebook and HTML next to those reports; not copied",
        })
        return {"ok": True, "path": str(target)}
    except Exception as exc:
        return {"ok": False, "error": "archive_failed", "detail": str(exc)}


def _report_file_name(key: str, value: str) -> str:
    text = value.replace("\\", "/")
    if key == "notebook" and text.endswith("notebook/report.ipynb"):
        return "notebook/report.ipynb"
    return Path(text).name


def _page_bounds(limit: int | None, offset: int | None) -> tuple[int | None, int, str | None]:
    if limit is None and not offset:
        return None, 0, None
    try:
        off = int(offset or 0)
        lim = None if limit is None else int(limit)
    except (TypeError, ValueError):
        return None, 0, "records_limit_invalid"
    if off < 0 or (lim is not None and lim < 1):
        return None, 0, "records_limit_invalid"
    return lim, off, None


def _page(rows: list[Any], limit: int | None, offset: int) -> tuple[list[Any], int, bool]:
    total = len(rows)
    if limit is None:
        return rows[offset:], total, False
    window = rows[offset:offset + limit]
    return window, total, offset + len(window) < total


def _scan_events(path: Path) -> dict[str, Any]:
    """Count event objects without returning the log body."""
    found = {"count": 0, "corrupt": 0, "last": None, "truncated": False}
    if not path.is_file():
        return found
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                body = json.loads(line)
            except json.JSONDecodeError:
                found["corrupt"] += 1
                continue
            if isinstance(body, dict):
                found["count"] += 1
                found["last"] = body.get("message")
            else:
                found["corrupt"] += 1
    return found


def _count_text_lines(path: Path) -> tuple[int, bool]:
    if not path.is_file():
        return 0, False
    count = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.strip():
                count += 1
    return count, False


def read_task_archive(
    task_id: str | None,
    *,
    limit: int | None = None,
    offset: int | None = None,
) -> dict[str, Any]:
    """Read one task's archive. Does not select the task, resume it, or write it."""
    from .context_manager import CLIENT_LIMITATION, require_task_id

    if not str(task_id or "").strip():
        return {"ok": False, "error": "task_required", "detail": "Pass an explicit task_id."}
    try:
        safe = require_task_id(str(task_id))
    except Exception as exc:
        return {"ok": False, "error": getattr(exc, "code", "task_invalid"), "detail": str(exc)}
    limit, offset, bound_error = _page_bounds(limit, offset)
    if bound_error:
        return {
            "ok": False,
            "error": bound_error,
            "detail": "records_limit must be a positive integer and records_offset cannot be negative.",
        }
    with _locked():
        return _read_task_archive_locked(safe, limit, offset, CLIENT_LIMITATION)


def _read_task_archive_locked(
    safe: str,
    limit: int | None,
    offset: int,
    client_limitation: str,
) -> dict[str, Any]:
    manager = _manager()
    root = manager.store.directory / "tasks" / safe
    if not (root / "task.json").is_file():
        return {"ok": False, "error": "task_not_found", "detail": safe}
    try:
        task = json.loads((root / "task.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": "record_corrupt", "detail": str(exc)}
    store = manager.store
    issues: list[str] = []
    tool_index, tool_corrupt = store.read_jsonl_report(root / "tool_calls" / "index.jsonl")
    job_index, job_corrupt = store.read_jsonl_report(root / "provenance" / "jobs.jsonl")
    interactions, interaction_corrupt = store.read_jsonl_report(root / "interactions" / "index.jsonl")
    config_history, config_corrupt = store.read_jsonl_report(root / "config" / "config-history.jsonl")
    if tool_corrupt or job_corrupt or interaction_corrupt or config_corrupt:
        issues.append("corrupt_jsonl")
    call_files = list((root / "tool_calls").rglob("call-*.json")) if (root / "tool_calls").is_dir() else []
    if len(call_files) != len(tool_index):
        issues.append("tool_call_index_mismatch")
    if config_history and task.get("current_config_version") != config_history[-1].get("config_version"):
        issues.append("config_version_mismatch")
    for row in config_history:
        relative = str(row.get("path") or "")
        if relative and not (root / relative).is_file():
            issues.append("config_snapshot_missing")
            break
    runs = []
    scan_truncated = False
    run_root = root / "runs"
    if run_root.is_dir():
        for path in sorted(run_root.glob("run-*/run.json")):
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                runs.append({"run_id": path.parent.name, "error": "record_corrupt"})
                issues.append("record_corrupt")
                continue
            run_id = str(body.get("run_id") or path.parent.name)
            prefix = f"runs/{run_id}"
            events = path.parent / "execution" / "events.jsonl"
            scanned = _scan_events(events)
            scan_truncated = scan_truncated or bool(scanned["truncated"])
            if scanned["corrupt"]:
                issues.append("corrupt_jsonl")
            log_path = path.parent / "logs" / "execution.log"
            log_count, log_truncated = _count_text_lines(log_path)
            scan_truncated = scan_truncated or log_truncated
            run_mismatch = False
            if events.is_file() and not scanned["truncated"] and not log_truncated:
                if log_count != scanned["count"]:
                    issues.append("events_log_mismatch")
                    run_mismatch = True
            execution = path.parent / "execution" / "execution.json"
            execution_body: dict[str, Any] = {}
            if execution.is_file():
                try:
                    loaded = json.loads(execution.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        execution_body = loaded
                except (OSError, json.JSONDecodeError):
                    execution_body = {"error": "record_corrupt"}
                    issues.append("record_corrupt")
            manifest_path = path.parent / "manifest.json"
            if manifest_path.is_file():
                try:
                    manifest_body = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    manifest_body = None
                    issues.append("record_corrupt")
                named_files = manifest_body.get("files") if isinstance(manifest_body, dict) else None
                if isinstance(named_files, dict):
                    for key in ("events", "log", "execution", "run"):
                        relative = named_files.get(key)
                        if isinstance(relative, str) and not (path.parent / relative).exists():
                            issues.append(f"manifest_missing_{key}")
            consistency_path = path.parent / "execution" / "consistency.json"
            consistency = None
            if consistency_path.is_file():
                try:
                    loaded_consistency = json.loads(consistency_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_consistency, dict):
                        consistency = loaded_consistency
                except (OSError, json.JSONDecodeError):
                    issues.append("record_corrupt")
                if isinstance(consistency, dict) and bool(consistency.get("consistent")) is run_mismatch:
                    issues.append("consistency_disagrees_with_files")
            report_manifest = path.parent / "report" / "manifest.json"
            report_files = None
            if report_manifest.is_file():
                try:
                    published = json.loads(report_manifest.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    published = {}
                named = published.get("report_files") if isinstance(published, dict) else None
                if not isinstance(named, dict):
                    stored = published.get("reports") if isinstance(published, dict) else None
                    named = {
                        key: _report_file_name(key, value)
                        for key, value in (stored or {}).items()
                        if isinstance(value, str)
                    }
                report_files = named or None
            runs.append({
                "run_id": body.get("run_id"),
                "execution_id": execution_body.get("execution_id") or body.get("execution_id"),
                "execution_status": execution_body.get("status") or body.get("execution_status"),
                "execution_state": f"{prefix}/execution/execution.json" if execution.is_file() else None,
                "events": f"{prefix}/execution/events.jsonl" if events.is_file() else None,
                "event_count": scanned["count"],
                "last_event": scanned["last"],
                "log": f"{prefix}/logs/execution.log" if log_path.is_file() else None,
                "log_line_count": log_count,
                "consistency": consistency,
                "parameters": f"{prefix}/parameters/config_snapshot.json" if (path.parent / "parameters" / "config_snapshot.json").is_file() else None,
                "tool_calls": f"tool_calls/{run_id}",
                "tool_call_ids": _page(
                    [row.get("call_id") for row in tool_index if row.get("run_id") == run_id],
                    limit,
                    offset,
                )[0],
                "jobs": "provenance/jobs.jsonl",
                "hpc_jobs": [
                    {
                        "job_id": row.get("job_id"),
                        "run_id": row.get("run_id"),
                        "execution_id": row.get("execution_id"),
                        "executor_id": row.get("executor_id"),
                    }
                    for row in job_index if row.get("run_id") == run_id
                ],
                "report_manifest": f"{prefix}/report/manifest.json" if report_manifest.is_file() else None,
                "reports": report_files,
                "report_ref": f"{prefix}/report_ref.json" if (path.parent / "report_ref.json").is_file() else None,
            })
    if scan_truncated:
        issues.append("events_scan_truncated")
    associated = [str(item) for item in task.get("associated_context_ids") or []]
    contexts = []
    pending_interactions = 0
    for context_id in associated:
        context_events, context_corrupt = store.read_jsonl_report(
            store.directory / "contexts" / f"{context_id}.events.jsonl"
        )
        if context_corrupt:
            issues.append("corrupt_jsonl")
        related = [
            row for row in context_events
            if row.get("task_id") in {None, safe}
        ]
        shown, total, truncated = _page(related, limit, 0)
        contexts.append({
            "context_id": context_id,
            "event_count": total,
            "events": shown,
            "truncated": truncated,
        })
        pending_rows, pending_corrupt = store.read_jsonl_report(
            store.directory / "contexts" / context_id / "pending" / "interactions" / "index.jsonl"
        )
        if pending_corrupt:
            issues.append("corrupt_jsonl")
        pending_interactions += len(pending_rows)
    unassigned_rows, unassigned_corrupt = store.read_jsonl_report(
        store.directory / "unassigned" / "interactions" / "index.jsonl"
    )
    if unassigned_corrupt:
        issues.append("corrupt_jsonl")
    shown_runs, run_total, runs_truncated = _page(runs, limit, offset)
    shown_interactions, interaction_total, interactions_truncated = _page(interactions, limit, offset)
    shown_calls, call_total, calls_truncated = _page(tool_index, limit, offset)
    shown_jobs, job_total, jobs_truncated = _page(job_index, limit, offset)
    truncated = any((
        scan_truncated,
        runs_truncated,
        interactions_truncated,
        calls_truncated,
        jobs_truncated,
    ))
    unique_issues = list(dict.fromkeys(issues))
    integrity_ok = not unique_issues
    return {
        "ok": True,
        "complete": integrity_ok and not truncated,
        "task_id": safe,
        "task_name": task.get("task_name"),
        "status": task.get("status"),
        "current_config_version": task.get("current_config_version"),
        "associated_context_ids": associated,
        "contexts": contexts,
        "scientific_configuration": task.get("scientific_configuration") or {},
        "config_history": config_history,
        "runs": shown_runs,
        "runs_total": run_total,
        "interactions": shown_interactions,
        "interactions_total": interaction_total,
        "tool_calls": shown_calls,
        "tool_calls_total": call_total,
        "jobs": shown_jobs,
        "jobs_total": job_total,
        "page": {
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
        },
        "integrity": {"ok": integrity_ok, "issues": unique_issues},
        "client_limitation": client_limitation,
        "legacy": {
            "attribution": "unassigned",
            "included_in_task_records": False,
            "task_markdown_logs": "left in the execution log directory; not rewritten",
            "singleton_continuation": "not assigned to this task",
            "scope_unassigned_interactions": len(unassigned_rows),
            "associated_context_pending_interactions": pending_interactions,
        },
    }
