"""Fail-closed admission for MCP tool calls after startup execution drift.

The snapshot in ``runtime_identity`` is fixed at import. This module compares
the executing package, loaded module paths, and critical source hashes on the
tool-manager entry, then either runs the tool or returns an identity error.
Git HEAD, branch, and worktree status are not admission signals. It does not
reload code or replace the snapshot.

Commands that already ran are not undone. The next mutating executor
operation, grant write, or confirmation write raises and stops. A file
change in the gap before that next boundary is still not rolled back.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from .runtime_identity import LOADED_NOTE, explain_drift, finalize_startup_identity

# Tools that only read in-memory registry or configuration state. Anything
# not listed is treated as able to write, download, submit, or execute.
_READ_ONLY = frozenset({
    "runtime_identity",
    "server_config",
    "list_callers",
    "describe_caller",
    "prompt_evaluate_metric_choice",
    "resolve_evaluate_metrics",
    "prompt_input_mode",
    "prompt_data_provenance",
    "prompt_fixed_choice",
    "describe_analysis_stage",
    "plan_mpbs_backend",
    "compare_callers",
    "user_method_status",
    "validate_custom_method",
    "confirmation_policy",
    "check_registry",
    "plan_remediation",
    "plan_container_images",
    "plan_figure_route",
})

_CALL_LOCK = threading.Lock()
_RECOVERY = (
    "Restart the MCP process. This process will not accept the new identity."
)
_DEPTH = 0
_EFFECTS: list[dict[str, Any]] = []
_WRAPPED: set[tuple[int, str]] = set()


class RuntimeIdentityDrift(BaseException):
    """Raised before the next side effect. Not an Exception, so broad handlers do not continue."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        super().__init__(payload.get("error", "runtime identity drift"))


@contextmanager
def execution_scope() -> Iterator[None]:
    """Mark an MCP entry whose later mutating operations must be rechecked."""
    global _DEPTH
    if _DEPTH == 0:
        _EFFECTS.clear()
    _DEPTH += 1
    try:
        yield
    finally:
        _DEPTH -= 1


def checkpoint_execution(kind: str) -> None:
    """Stop a mutating operation when this call's identity has drifted.

    Outside an MCP entry this does nothing, so library and test use of the
    executor is unchanged. It never replaces the startup snapshot.
    """
    if _DEPTH <= 0:
        return
    report = explain_drift(update_latch=True)
    if report["consistent"]:
        return
    raise RuntimeIdentityDrift(blocked_payload(report))


def note_completed(effect: dict[str, Any]) -> None:
    """Record an operation that already ran. The record is not a rollback."""
    if _DEPTH <= 0:
        return
    row = dict(effect)
    row["rolled_back"] = False
    _EFFECTS.append(row)


def effects_view() -> dict[str, Any]:
    return {
        "rolled_back": False,
        "completed": list(_EFFECTS),
        "note": (
            "Completed commands were not undone. Later effects were not started."
        ),
    }


def tool_effect(name: str, arguments: dict[str, Any] | None) -> str:
    """``read_only`` or ``side_effect``. Unknown tools are side effects."""
    arguments = arguments or {}
    if name == "plan_workdir":
        writing = any(arguments.get(flag) for flag in (
            "confirm_workdir", "confirm_create_dirs", "revoke_workdir",
        ))
        return "side_effect" if writing else "read_only"
    if name == "check_images":
        return "side_effect" if arguments.get("confirm_workdir") else "read_only"
    if name in _READ_ONLY:
        return "read_only"
    return "side_effect"


def _drift_body(report: dict[str, Any]) -> dict[str, Any]:
    rows = report["latched_changes"] or report["changes"]
    return {
        "consistent": False,
        "latched": report["latched"] or bool(report["changes"]),
        "changed": [row["item"] for row in rows],
        "layers": list(dict.fromkeys(row.get("layer", "runtime") for row in rows)),
        "details": rows,
        "loaded": LOADED_NOTE,
        "recovery": _RECOVERY,
    }


def blocked_payload(report: dict[str, Any]) -> dict[str, Any]:
    body = _drift_body(report)
    changed = ", ".join(body["changed"]) or "startup identity"
    layers = ", ".join(body["layers"]) or "runtime"
    return {
        "ok": False,
        "runtime_consistent": False,
        "error": (
            "runtime identity drift: this process is still running the code "
            "loaded at startup and will not adopt the changed source, "
            "configuration, or project identity. "
            f"Mismatched layers: {layers} ({changed}). Restart the MCP server."
        ),
        "runtime_drift": body,
    }


def annotate_drift(result: Any, report: dict[str, Any]) -> Any:
    """Mark a diagnostic result. A non-dict result is left unchanged."""
    if report["consistent"] or not isinstance(result, dict):
        return result
    marked = dict(result)
    marked["runtime_consistent"] = False
    marked["runtime_drift"] = _drift_body(report)
    return marked


def _convert(manager: Any, name: str, result: Any, convert_result: bool) -> Any:
    if not convert_result:
        return result
    tool = manager.get_tool(name)
    if tool is None:
        return result
    return tool.fn_metadata.convert_result(result)


def _preload_lazy_dynamic_execution_files() -> None:
    """Warm common planning drivers before seal (optional fast path).

    Runtime identity also authorizes a first post-seal load of any product
    file under ``mcp-footprinting-agent/drivers/`` when the path stays inside
    the checkout and the reported hash matches disk. Preloading chromosome
    helpers avoids a cold first ``plan_request``; it is not a module-name
    allowlist and is not required for correctness of motif/annotation loads.
    """
    from . import chromosome_gate

    chromosome_gate.implementation()
    chromosome_gate._format_adapter()


def install_runtime_guard(mcp: Any) -> None:
    """Wrap the tool manager once. Later registrations use the same wrapper."""
    _preload_lazy_dynamic_execution_files()
    finalize_startup_identity()
    manager = mcp._tool_manager
    if getattr(manager, "_runtime_guard_installed", False):
        return
    original = manager.call_tool

    async def call_tool(
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
        convert_result: bool = False,
    ) -> Any:
        await asyncio.to_thread(_CALL_LOCK.acquire)
        try:
            if manager.get_tool(name) is None:
                return await original(
                    name, arguments, context=context, convert_result=convert_result,
                )
            report = explain_drift(update_latch=True)
            if not report["consistent"] and tool_effect(name, arguments) != "read_only":
                return _convert(manager, name, blocked_payload(report), convert_result)
            with execution_scope():
                try:
                    result = await original(
                        name, arguments, context=context, convert_result=False,
                    )
                except RuntimeIdentityDrift as exc:
                    payload = dict(exc.payload)
                    payload["runtime_effects"] = effects_view()
                    return _convert(manager, name, payload, convert_result)
                after = explain_drift(update_latch=True)
                result = annotate_drift(result, after)
                if isinstance(result, dict) and not after["consistent"]:
                    result["runtime_effects"] = effects_view()
                return _convert(manager, name, result, convert_result)
        finally:
            _CALL_LOCK.release()

    manager.call_tool = call_tool
    _install_entry_wrappers(mcp)
    manager._runtime_guard_installed = True


def _wrap_awaitable(obj: Any, name: str) -> None:
    key = (id(obj), name)
    if key in _WRAPPED:
        return
    original = getattr(obj, name)

    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        with execution_scope():
            try:
                return await original(*args, **kwargs)
            except RuntimeIdentityDrift as exc:
                from mcp.server.mcpserver.exceptions import ResourceError

                raise ResourceError(exc.payload["error"]) from exc

    object.__setattr__(obj, name, wrapped)
    _WRAPPED.add(key)


def _install_entry_wrappers(mcp: Any) -> None:
    """Recheck resources and prompts, which do not go through the tool manager."""
    for resource in mcp._resource_manager.list_resources():
        _wrap_awaitable(resource, "read")
    original_add = mcp.add_resource

    def add_resource(resource: Any) -> None:
        _wrap_awaitable(resource, "read")
        original_add(resource)

    mcp.add_resource = add_resource
    original_get = mcp._resource_manager.get_resource

    async def get_resource(uri: Any, context: Any = None) -> Any:
        resource = await original_get(uri, context=context)
        if resource is not None:
            _wrap_awaitable(resource, "read")
        return resource

    mcp._resource_manager.get_resource = get_resource
    for prompt in mcp._prompt_manager.list_prompts():
        _wrap_awaitable(prompt, "render")
    original_prompt = mcp.add_prompt

    def add_prompt(prompt: Any) -> None:
        _wrap_awaitable(prompt, "render")
        original_prompt(prompt)

    mcp.add_prompt = add_prompt
