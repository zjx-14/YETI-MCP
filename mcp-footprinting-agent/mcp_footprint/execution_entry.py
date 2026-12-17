"""Public execution enters one task. Legacy is labeled and does not run science.

A science lease is the persisted attempt, not a task id string. Auxiliary work
uses a separate authorization and does not write a science attempt.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from inspect import signature
from typing import Any, Iterator

_DEPTH: ContextVar[int] = ContextVar("yeti_managed_execution_depth", default=0)
_LEASE: ContextVar[ScienceLease | None] = ContextVar("yeti_science_lease", default=None)
_OWNER_DEPTH: ContextVar[int] = ContextVar("yeti_public_owner_depth", default=0)
_AUX: ContextVar[dict[str, Any] | None] = ContextVar("yeti_auxiliary_authorization", default=None)
_TRANSPORT: ContextVar[bool] = ContextVar("yeti_submit_transport", default=False)
_GRANT: ContextVar[str | None] = ContextVar("yeti_operation_grant", default=None)
_AUX_RUN: ContextVar[bool] = ContextVar("yeti_auxiliary_run", default=False)
_BOUNDARY: ContextVar[bool] = ContextVar("yeti_command_boundary", default=False)

SCIENTIFIC_EXECUTION = "SCIENTIFIC_EXECUTION"
AUXILIARY_EFFECT = "AUXILIARY_EFFECT"
INTERNAL_OPERATION = "INTERNAL_OPERATION"
READ_ONLY = "READ_ONLY"
_OPERATION_TYPES = frozenset({
    SCIENTIFIC_EXECUTION, AUXILIARY_EFFECT, INTERNAL_OPERATION, READ_ONLY,
})

SCIENCE_TOOLS = frozenset({
    "submit_job",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_peak_calling",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_peaks_fimo",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_benchmark_preprocess",
    "run_caller_phase",
    "run_ledger_step",
})
AUXILIARY_TOOLS = frozenset({
    "prepare_demo",
    "install_demo_package",
    "run_setup_environment",
    "sync_drivers",
    "ensure_pipeline_global_config",
    "sync_bundled_pipeline",
    "ensure_references",
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "ensure_scprinter_cache",
    "bootstrap_scprinter_offline_cache",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "fetch_benchmark_data",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "import_evaluate_reference_set_cache",
    "stage_benchmark_chip_unions",
    "import_chip_union_beds",
    "install_remote_apptainer",
    "pull_container_images",
    "analyze_footprints",
    "run_remediation",
    "run_gwas_trait_scope",
    "publish_notebook_report",
    "plot_benchmark",
    "plot_data",
    "plot_length_ridges",
    "plot_interval_jaccard",
    "plot_method_overview",
    "plot_accuracy_robustness_scalability",
    "plot_gwas_enrichment",
    "prepare_run",
})
QUERY_TOOLS = frozenset({
    "plan_request",
    "context_resolve",
    "recover_task",
    "summarize_run",
    "list_callers",
    "describe_caller",
    "execution_authority",
})


def execution_authority(manifest: dict[str, Any] | None) -> str:
    """Frozen, blocked, or legacy. A managed failure is never relabeled legacy."""
    manifest = manifest or {}
    if manifest.get("frozen_plan_revision"):
        return "frozen"
    if manifest.get("task_id") or manifest.get("require_task_lifecycle"):
        return "BLOCKED"
    return "LEGACY"


@contextmanager
def managed_execution(task_id: str | None = None) -> Iterator[None]:
    """Mark the caller as the orchestrator so inner tools do not open another attempt."""
    del task_id
    token = _DEPTH.set(_DEPTH.get() + 1)
    try:
        yield
    finally:
        _DEPTH.reset(token)


def in_managed_execution() -> bool:
    return _DEPTH.get() > 0


def in_command_boundary() -> bool:
    """True while an already admitted command is inside its transport."""
    return _BOUNDARY.get()


def in_submit_transport() -> bool:
    """True only while Executor.submit is launching a job it already consumed."""
    return _TRANSPORT.get()


@contextmanager
def submit_transport() -> Iterator[None]:
    token = _TRANSPORT.set(True)
    try:
        yield
    finally:
        _TRANSPORT.reset(token)


_INTERPRETERS = frozenset({
    "bash", "sh", "python", "python3", "python2", "perl", "nohup",
})
_LAUNCH_WRAPPERS = frozenset({
    "command", "exec", "env", "nice", "time", "xargs", "nohup", "setsid",
    "stdbuf", "ionice", "flock", "builtin",
})
_SCIENCE_ARGV = frozenset({
    "hint", "rgt-hint", "tobias", "wellington", "wellington_footprints", "trail",
    "scprinter", "millipede", "bindnase", "peakseq", "macs2", "macs3", "genrich",
    "lanceotron", "centipede", "piq", "chrombpnet", "neph", "dnase2tf", "hint-bc",
    "hint_bc", "atacorrect", "footprint_tools", "fp2012", "sbatch",
})
_INTERNAL_PROGRAMS = frozenset({
    "echo", "true", "false", "test", "[", "cat", "head", "tail", "ls", "find",
    "stat", "wc", "command", "which", "mkdir", "chmod", "rm", "cp", "mv", "cd",
    "tee", "base64", "pwd", "date", "hostname", "sleep", "squeue", "sacct", "ps",
    "awk", "printf", "touch", "ln", "df", "du", "grep", "sha256sum", "md5sum",
    "sort", "uniq", "cut", "tr", "basename", "dirname", "mktemp", "id", "uname",
    "nproc", "readlink", "diff", "cmp", "file", "od", "export", "set", ":",
    "if", "then", "fi", "else", "elif", "for", "while", "do", "done", "case",
    "esac", "kill", "exit", "continue", "return", "break",
})
_SOURCE_KINDS = frozenset({"science_input", "reference_fetch", "software_fetch"})


@contextmanager
def operation_declaration(kind: str) -> Iterator[None]:
    """Trusted code names the operation. The string is not itself authorization."""
    if kind not in _OPERATION_TYPES:
        raise ValueError("operation is not a trusted type")
    token = _GRANT.set(kind)
    try:
        yield
    finally:
        _GRANT.reset(token)


def _segment_tokens(segment: str) -> list[str]:
    import shlex

    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _name(token: str) -> str:
    from pathlib import PurePosixPath

    return PurePosixPath(token.strip("\"'")).name.lower()


def _is_science_name(name: str) -> bool:
    return name == "sbatch" or name in _SCIENCE_ARGV or name.startswith("rgt-hint")


def _segment_boundary(tokens: list[str]) -> str:
    """Classify one argv list. A ``-c`` script body is not read."""
    if any(token in {"-exec", "-execdir"} for token in tokens):
        return "opaque"
    flags = [token for token in tokens if token.startswith("-")]
    names: list[str] = []
    for token in tokens:
        if not token or token.startswith("-"):
            continue
        if not token.startswith("/") and "=" in token:
            continue
        name = _name(token)
        if name:
            names.append(name)
    if not names:
        return "internal"
    if "nohup" in names and any(name == "job.sh" for name in names):
        return "scientific_transport"
    index = 0
    while index < len(names) and names[index] in _LAUNCH_WRAPPERS:
        if names[index] == "command" and any(flag in {"-v", "-V"} for flag in flags):
            return "internal"
        nxt = names[index + 1] if index + 1 < len(names) else ""
        if not nxt:
            return "opaque"
        if _is_science_name(nxt):
            return "scientific_transport"
        if nxt in _INTERPRETERS or nxt not in _INTERNAL_PROGRAMS:
            return "opaque"
        index += 1
    program = names[index] if index < len(names) else names[0]
    if _is_science_name(program):
        return "scientific_transport"
    if program in _INTERPRETERS or program in _LAUNCH_WRAPPERS:
        return "opaque"
    if program in _INTERNAL_PROGRAMS:
        return "internal"
    return "unknown"


def _substitution_end(text: str, open_paren: int) -> int:
    """Index after the ``)`` that closes a ``$(`` whose ``(`` is at ``open_paren``."""
    i = open_paren + 1
    n = len(text)
    depth = 1
    quote = ""
    while i < n and depth:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = ""
            elif text.startswith("$(", i):
                depth += 1
                i += 2
                continue
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if text.startswith("$(", i):
            depth += 1
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    return i


def _mask_substitutions(segment: str) -> str:
    """Hide ``$(...)`` and backticks so the splitter does not read inside them."""
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        if segment.startswith("$(", i):
            i = _substitution_end(segment, i + 1)
            out.append("SUBST")
            continue
        if segment[i] == "`":
            j = segment.find("`", i + 1)
            i = n if j < 0 else j + 1
            out.append("SUBST")
            continue
        out.append(segment[i])
        i += 1
    return "".join(out)


def _top_level_pieces(command: str) -> list[str]:
    """Split on ``&&``, ``||``, ``;``, and ``|`` outside quotes and substitutions."""
    text = str(command or "")
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    quote = ""
    while i < n:
        if quote == "'":
            buf.append(text[i])
            if text[i] == "'":
                quote = ""
            i += 1
            continue
        if quote == '"':
            buf.append(text[i])
            if text[i] == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if text[i] == '"':
                quote = ""
            i += 1
            continue
        if text[i] in {"'", '"'}:
            quote = text[i]
            buf.append(text[i])
            i += 1
            continue
        if text.startswith("$(", i):
            end = _substitution_end(text, i + 1)
            buf.append(text[i:end])
            i = end
            continue
        if text[i] == "`":
            j = text.find("`", i + 1)
            end = n if j < 0 else j + 1
            buf.append(text[i:end])
            i = end
            continue
        if text.startswith("&&", i) or text.startswith("||", i):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        if text[i] in {";", "|"}:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(text[i])
        i += 1
    parts.append("".join(buf))
    return [part for part in parts if part.strip()]


def _command_segments(command: str) -> list[list[str]]:
    """Split on shell separators outside quotes and ``$(...)``.

    A command substitution is one word. Separators inside it are not segment
    breaks, so a probe such as ``ver=$(... || true)`` stays an assignment.
    """
    import shlex

    segments: list[list[str]] = []
    for piece in _top_level_pieces(command):
        masked = _mask_substitutions(piece)
        try:
            tokens = shlex.split(masked, posix=True)
        except ValueError:
            tokens = masked.split()
        if tokens:
            segments.append(tokens)
    return segments


def execution_boundary(command: str) -> str:
    """internal, opaque, scientific_transport, or unknown.

    Wrapper argv is visible. A script file or a ``bash -c`` body is not read,
    so those launches stay opaque instead of being treated as internal.
    """
    kinds = [_segment_boundary(segment) for segment in _command_segments(command)]
    if any(kind == "scientific_transport" for kind in kinds):
        return "scientific_transport"
    if any(kind == "opaque" for kind in kinds):
        return "opaque"
    if kinds and all(kind == "internal" for kind in kinds):
        return "internal"
    return "unknown" if kinds else "internal"


def command_launch_class(command: str) -> str:
    """Legacy names for tests. Authorization uses execution_boundary and a declaration."""
    boundary = execution_boundary(command)
    if boundary == "internal":
        return "housekeeping"
    if boundary == "scientific_transport":
        return "science"
    if boundary == "opaque":
        return "opaque"
    return "unknown"


def _log_auxiliary_event(kind: str, status: str, command: str = "", source: str = "") -> None:
    event: dict[str, Any] = {
        "kind": kind,
        "status": status,
        "operation": AUXILIARY_EFFECT,
        "scientific_attempt": False,
    }
    if command:
        event["command"] = str(command)
    if source:
        event["source"] = str(source)
    aux = _AUX.get()
    if aux is not None:
        event["authorization"] = str(aux.get("kind") or "")
        _append_auxiliary(aux["manager"], aux["task_id"], event)
        return
    lease = _LEASE.get()
    if lease is not None:
        _append_auxiliary(lease.manager, lease.task_id, event)


@contextmanager
def command_boundary() -> Iterator[None]:
    """Marks the process launch already admitted, so the nested transport does not decide again."""
    token = _BOUNDARY.set(True)
    try:
        yield
    finally:
        _BOUNDARY.reset(token)


def _science_launch_block(lease, lease_block: str | None, lease_ok: bool) -> str | None:
    """A science argv needs the persisted lease. Auxiliary context is not a lease."""
    if not lease_ok:
        if lease is None:
            return "operation_undeclared"
        return lease_block
    return consume_science_launch()


@contextmanager
def isolate_auxiliary_child() -> Iterator[None]:
    """A child of an auxiliary process does not receive the parent science lease."""
    if not _AUX_RUN.get():
        yield
        return
    lease_token = _LEASE.set(None)
    aux_token = _AUX.set(None)
    grant_token = _GRANT.set(None)
    try:
        yield
    finally:
        _GRANT.reset(grant_token)
        _AUX.reset(aux_token)
        _LEASE.reset(lease_token)


def guard_executor_run(command: str, *, effect: bool = True) -> str | None:
    """Check the declared operation against the process boundary before launch.

    A missing declaration does not become internal. A science program name in
    the argv being started needs a science lease. An auxiliary declaration
    cannot supply that lease. Interpreter script bodies are not read.
    A read (``effect`` false) is sent to the host unless it is a science launch.
    A missing user fact is not a refusal here; the caller asks for that fact.
    """
    _AUX_RUN.set(False)
    if in_submit_transport():
        return None
    boundary = execution_boundary(command)
    declared = _GRANT.get()
    lease = _LEASE.get()
    lease_block = _lease_block(lease)
    lease_ok = lease_block is None
    aux = _AUX.get()
    auxiliary_declared = declared == AUXILIARY_EFFECT or (declared is None and aux is not None)

    if boundary == "scientific_transport":
        if auxiliary_declared:
            return "auxiliary_cannot_launch_science"
        if declared in {INTERNAL_OPERATION, READ_ONLY}:
            return "operation_mismatch"
        return _science_launch_block(lease, lease_block, lease_ok)
    if not effect:
        return None
    if boundary == "internal" and declared in {None, INTERNAL_OPERATION, READ_ONLY, AUXILIARY_EFFECT}:
        return None
    if declared in {INTERNAL_OPERATION, READ_ONLY}:
        return "operation_mismatch"
    if declared == SCIENTIFIC_EXECUTION:
        if boundary == "internal":
            return None
        return _science_launch_block(lease, lease_block, lease_ok)
    if declared == AUXILIARY_EFFECT:
        if not lease_ok and aux is None:
            return "managed_context_required"
        _AUX_RUN.set(True)
        _log_auxiliary_event(aux["kind"] if aux else "auxiliary", "STARTING", command)
        return None
    if lease is not None and boundary in {"opaque", "unknown"}:
        return _science_launch_block(lease, lease_block, lease_ok)
    if aux is not None and boundary == "unknown":
        _AUX_RUN.set(True)
        _log_auxiliary_event(str(aux.get("kind") or "auxiliary"), "STARTING", command)
        return None
    return "operation_undeclared"


def note_executor_run_result(command: str, ok: bool) -> None:
    """Append SUCCESS or FAILED for an auxiliary run. Does not touch a science attempt."""
    del command
    if not _AUX_RUN.get():
        return
    aux = _AUX.get()
    kind = str(aux.get("kind") or "auxiliary") if aux else "auxiliary"
    _log_auxiliary_event(kind, "SUCCESS" if ok else "FAILED")


def finish_auxiliary(kind: str, status: str) -> None:
    """Record the outcome of an auxiliary process that is not Executor.run."""
    if status not in {"SUCCESS", "FAILED", "STARTING"}:
        return
    _log_auxiliary_event(kind, status)


def auxiliary_process_block(kind: str, *, source: str | None = None) -> str | None:
    """Boundary for a download, install, or probe that does not go through Executor.run."""
    if kind in _SOURCE_KINDS and not str(source or "").strip():
        return "input_source_required"
    lease = _LEASE.get()
    if lease is not None and _lease_block(lease) is None:
        _log_auxiliary_event(kind, "STARTING", source=str(source or ""))
        return None
    aux = _AUX.get()
    if aux is None:
        return "managed_context_required"
    _log_auxiliary_event(kind, "STARTING", source=str(source or ""))
    return None


@dataclass
class ScienceLease:
    """Identity copied from an attempt file. Callers cannot build this from a task id."""

    task_id: str
    plan_revision: int
    step_id: str
    unit_id: str | None
    attempt_id: str
    operation_key: str
    manager: Any
    launch_started: bool = False


def operation_class(name: str) -> str:
    """science, auxiliary, query, or planning. Planning does not start a job."""
    if name in SCIENCE_TOOLS:
        return "science"
    if name in AUXILIARY_TOOLS:
        return "auxiliary"
    if name in QUERY_TOOLS:
        return "query"
    return "planning"


def current_science_lease() -> ScienceLease | None:
    return _LEASE.get()


def _attempt_record(manager, task_id: str, attempt_id: str) -> dict[str, Any] | None:
    from .task_plan import _attempt_path, _read

    body = _read(manager, _attempt_path(manager, task_id, attempt_id))
    return body if isinstance(body, dict) else None


def _lease_block(lease: ScienceLease | None) -> str | None:
    if lease is None:
        return "managed_context_required"
    if lease.launch_started:
        return "attempt_open"
    record = _attempt_record(lease.manager, lease.task_id, lease.attempt_id)
    if not record or record.get("operation_key") != lease.operation_key:
        return "managed_context_required"
    status = str(record.get("status") or "")
    if status == "UNKNOWN":
        return "UNKNOWN"
    if status not in {"PREPARED", "RUNNING"}:
        return "attempt_open"
    if record.get("submission_confirmed") or record.get("job_id") or (record.get("side_effect") or {}).get("job_id"):
        return "attempt_open"
    return None


def scientific_submit_block() -> str | None:
    """Science jobs need the persisted lease. A task id argument is not accepted."""
    return _lease_block(_LEASE.get())


def submit_authorization() -> str | None:
    """Science lease or an auxiliary authorization. Anything else is refused.

    A valid lease is permission to launch. There is no process-wide submit switch.
    """
    if _LEASE.get() is not None:
        blocked = _lease_block(_LEASE.get())
        if blocked:
            return blocked
        return None
    if _AUX.get() is not None:
        return None
    return "managed_context_required"


def consume_science_launch() -> str | None:
    """Mark the open science attempt before the process is launched. Auxiliary launches are only logged."""
    aux = _AUX.get()
    lease = _LEASE.get()
    if lease is not None:
        blocked = _lease_block(lease)
        if blocked:
            return blocked
        lease.launch_started = True
        record = _attempt_record(lease.manager, lease.task_id, lease.attempt_id)
        if record is None:
            return "managed_context_required"
        record["submission_confirmed"] = True
        from .task_plan import _attempt_path, _write

        _write(lease.manager, _attempt_path(lease.manager, lease.task_id, lease.attempt_id), record)
        return None
    if aux is not None:
        _append_auxiliary(aux["manager"], aux["task_id"], {"kind": aux["kind"], "status": "SUBMITTED", "scientific_attempt": False})
        return None
    return "managed_context_required"


@contextmanager
def science_lease(manager, task_id: str, attempt_id: str) -> Iterator[str | None]:
    """Bind one persisted attempt. A bare task id does not open this context."""
    record = _attempt_record(manager, task_id, attempt_id)
    if not record or not record.get("operation_key"):
        yield "managed_context_required"
        return
    status = str(record.get("status") or "")
    if status == "UNKNOWN":
        yield "UNKNOWN"
        return
    if status not in {"PREPARED", "RUNNING"} or record.get("submission_confirmed"):
        yield "attempt_open"
        return
    lease = ScienceLease(
        task_id=str(record.get("task_id") or task_id),
        plan_revision=int(record.get("plan_revision") or 0),
        step_id=str(record.get("step_id") or ""),
        unit_id=record.get("unit_id"),
        attempt_id=str(record.get("attempt_id") or attempt_id),
        operation_key=str(record.get("operation_key")),
        manager=manager,
    )
    lease_token = _LEASE.set(lease)
    depth_token = _DEPTH.set(_DEPTH.get() + 1)
    try:
        yield None
    finally:
        _DEPTH.reset(depth_token)
        _LEASE.reset(lease_token)


def internal_science_required(name: str) -> dict[str, Any] | None:
    """Internal science functions do not accept a task id in place of a lease."""
    if _lease_block(_LEASE.get()) is None:
        return None
    reason = _lease_block(_LEASE.get())
    return {
        "ok": False,
        "executes": False,
        "lifecycle": "UNKNOWN" if reason == "UNKNOWN" else "BLOCKED",
        "error": reason,
        "tool": name,
        "scientific_attempt": False,
    }


def require_frozen_task(step_id: str, *, manager=None) -> dict[str, Any] | None:
    """Bound task and a frozen plan, with no science attempt."""
    from .context_manager import require_bound_task
    from .task_plan import ensure_frozen_plan

    ident = require_bound_task(None, manager=manager)
    if not ident.get("ok"):
        return {**ident, "executes": False, "lifecycle": "BLOCKED", "step_id": step_id, "scientific_attempt": False}
    frozen = ensure_frozen_plan(str(ident["task_id"]), step_id, manager=manager)
    if not frozen.get("ok"):
        return {**frozen, "ok": False, "executes": False, "lifecycle": "BLOCKED", "step_id": step_id, "scientific_attempt": False}
    return None


def _append_auxiliary(manager, task_id: str, event: dict[str, Any]) -> None:
    from .task_plan import _root, _write, _read

    path = _root(manager, task_id) / "lifecycle" / "auxiliary_log.json"
    body = _read(manager, path) or {"schema_version": 1, "task_id": task_id, "events": []}
    events = body.get("events") if isinstance(body.get("events"), list) else []
    events.append({"task_id": task_id, "scientific_attempt": False, **event})
    body["events"] = events
    body["task_id"] = task_id
    _write(manager, path, body)


def authorize_auxiliary(kind: str, *, manager=None) -> dict[str, Any] | None:
    """Task-scoped permission for a non-science side effect. Does not open an attempt."""
    from .context_manager import require_bound_task
    from .task_plan import _manager

    ident = require_bound_task(None, manager=manager)
    if not ident.get("ok"):
        return {
            **ident,
            "executes": False,
            "lifecycle": "BLOCKED",
            "operation": kind,
            "operation_class": "auxiliary",
            "scientific_attempt": False,
        }
    store = _manager(manager)
    _append_auxiliary(store, str(ident["task_id"]), {"kind": kind, "status": "AUTHORIZED"})
    return None


def record_auxiliary(kind: str, status: str, *, manager=None) -> None:
    """Append an auxiliary event. This does not read or write attempt status."""
    from .context_manager import require_bound_task
    from .task_plan import _manager

    ident = require_bound_task(None, manager=manager)
    if not ident.get("ok"):
        return
    _append_auxiliary(_manager(manager), str(ident["task_id"]), {"kind": kind, "status": status})


@contextmanager
def auxiliary_authorization(kind: str, *, manager=None) -> Iterator[dict[str, Any] | None]:
    refused = authorize_auxiliary(kind, manager=manager)
    if refused:
        yield refused
        return
    from .context_manager import require_bound_task
    from .task_plan import _manager

    ident = require_bound_task(None, manager=manager)
    token = _AUX.set({"kind": kind, "task_id": str(ident["task_id"]), "manager": _manager(manager)})
    try:
        yield None
    finally:
        _AUX.reset(token)


def _run_auxiliary(fn, kind: str, args, kwargs):
    try:
        result = fn(*args, **kwargs)
    except Exception:
        record_auxiliary(kind, "FAILED")
        raise
    failed = isinstance(result, dict) and result.get("ok") is False
    record_auxiliary(kind, "FAILED" if failed else "RECORDED")
    if isinstance(result, dict):
        result.setdefault("scientific_attempt", False)
        result.setdefault("operation_class", "auxiliary")
    return result


def auxiliary_tool(kind: str):
    """Require a bound task and record the outcome without a science attempt."""

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            from .context_manager import require_bound_task

            ident = require_bound_task()
            if not ident.get("ok") and ident.get("error") == "context_required" and kind == "footprint_qc":
                result = fn(*args, **kwargs)
                return attach_direct_execution(fn.__name__, kwargs, result if isinstance(result, dict) else {})
            with auxiliary_authorization(kind) as refused:
                if refused:
                    return refused
                with operation_declaration(AUXILIARY_EFFECT):
                    return _run_auxiliary(fn, kind, args, kwargs)

        wrapper.__signature__ = signature(fn)  # type: ignore[attr-defined]
        return wrapper

    return deco


@contextmanager
def public_science(tool: str, step_id: str | None = None, *, stage: str = "", manager=None) -> Iterator[dict[str, Any] | None]:
    """Claim one attempt and hold its lease for the function body."""
    if _LEASE.get() is not None:
        yield None
        return
    if in_managed_execution():
        yield {
            "ok": False,
            "executes": False,
            "lifecycle": "BLOCKED",
            "error": "managed_context_required",
            "tool": tool,
            "scientific_attempt": False,
        }
        return
    from .context_manager import require_bound_task
    from .task_plan import claim_public_attempt, ensure_frozen_plan

    chosen = step_id or step_for_public_tool(tool, stage)
    ident = require_bound_task(None, manager=manager)
    if not ident.get("ok"):
        yield {**ident, "executes": False, "lifecycle": "BLOCKED", "tool": tool, "step_id": chosen}
        return
    task_id = str(ident["task_id"])
    frozen = ensure_frozen_plan(task_id, chosen, manager=manager)
    if not frozen.get("ok"):
        yield {**frozen, "ok": False, "executes": False, "lifecycle": "BLOCKED", "tool": tool, "step_id": chosen, "task_id": task_id}
        return
    from .task_plan import _manager

    store = _manager(manager)
    claimed = claim_public_attempt(task_id, chosen, manager=store)
    if not claimed.get("ok"):
        claimed.setdefault("lifecycle", "UNKNOWN" if claimed.get("error") == "UNKNOWN" else "BLOCKED")
        claimed["executes"] = False
        claimed["tool"] = tool
        yield claimed
        return
    with science_lease(store, task_id, str(claimed["attempt"]["attempt_id"])) as blocked:
        if blocked:
            yield {
                "ok": False,
                "executes": False,
                "lifecycle": "UNKNOWN" if blocked == "UNKNOWN" else "BLOCKED",
                "error": blocked,
                "tool": tool,
                "task_id": task_id,
            }
            return
        token = _OWNER_DEPTH.set(_OWNER_DEPTH.get() + 1)
        try:
            yield None
        finally:
            _OWNER_DEPTH.reset(token)


_DIRECT: ContextVar[str | None] = ContextVar("yeti_direct_science", default=None)
_INDEPENDENT: ContextVar[str | None] = ContextVar("yeti_independent_preview", default=None)

DIRECT_SCIENCE_TOOLS = frozenset({
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "analyze_footprints",
    "run_peaks_fimo",
})


def direct_science_active() -> str | None:
    return _DIRECT.get()


def independent_preview_active() -> str | None:
    """A non-submitting scientific call. It does not freeze a workflow plan."""
    return _INDEPENDENT.get()


def attach_direct_execution(tool: str, arguments: dict[str, Any], result: Any) -> dict[str, Any]:
    """Record one unbound call. It is not an attempt and it is not a READY artifact."""
    import json
    from .config import host_state_dir

    body = dict(result) if isinstance(result, dict) else {"ok": False, "result": result}
    body["scientific_attempt"] = False
    body["attempt_id"] = None
    body["task_id"] = None
    body.pop("artifact_status", None)
    inputs = {
        key: value
        for key, value in arguments.items()
        if key in {"footprint_bed", "run_dir", "bam", "peaks", "sumstats", "pip_bed", "footprint_dir", "stage", "caller", "out_name"}
    }
    record = {
        "tool": tool,
        "scientific_attempt": False,
        "task_id": None,
        "attempt_id": None,
        "inputs": inputs,
        "input_source": body.get("input_source"),
        "input_path": body.get("input_path"),
        "artifact": body.get("artifact"),
        "output_path": body.get("stats_path") or body.get("summary_path") or body.get("run_dir"),
        "verified": body.get("verified") is True or body.get("ok") is True,
        "execution_status": "RECORDED" if body.get("ok") else "FAILED",
        "ok": body.get("ok"),
    }
    directory = host_state_dir("direct-executions")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "executions.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    body["direct_execution"] = str(path)
    body["input_source"] = body.get("input_source") or "explicit"
    return body


def note_execution(tool: str, result: dict[str, Any]) -> dict[str, Any]:
    """Persist a QC or planning result without creating an attempt or a READY artifact."""
    from .context_manager import require_bound_task

    body = dict(result)
    body["scientific_attempt"] = False
    body.pop("artifact_status", None)
    ident = require_bound_task()
    if ident.get("ok"):
        record_auxiliary(tool, "RECORDED" if body.get("ok") else "FAILED")
        body["task_id"] = ident.get("task_id")
        body["attempt_id"] = None
        return body
    if ident.get("error") == "context_required":
        return attach_direct_execution(tool, body, body)
    body["task_id"] = None
    body["attempt_id"] = None
    return body


def managed_science_tool(step_id: str | None = None):
    """Run a public science tool inside the lease created for this call."""

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            bound = signature(fn).bind_partial(*args, **kwargs)
            stage = str(bound.arguments.get("stage") or "")
            will_submit = (
                "submit" not in signature(fn).parameters
                or bound.arguments.get("submit") is True
            )
            if will_submit:
                from .operation_auth import effect_refused

                blocked = effect_refused(fn.__name__)
                if blocked:
                    return blocked
            if _DIRECT.get() and fn.__name__ not in DIRECT_SCIENCE_TOOLS:
                return fn(*args, **kwargs)
            from .context_manager import require_bound_task

            ident = require_bound_task()
            if (
                not ident.get("ok")
                and ident.get("error") == "context_required"
                and fn.__name__ in DIRECT_SCIENCE_TOOLS
                and not will_submit
            ):
                token = _DIRECT.set(fn.__name__)
                try:
                    result = fn(*args, **kwargs)
                finally:
                    _DIRECT.reset(token)
                return attach_direct_execution(fn.__name__, dict(bound.arguments), result)
            from .operation_auth import classify

            if (
                classify(fn.__name__) == "independent_execution"
                and bound.arguments.get("submit") is False
                and not _INDEPENDENT.get()
            ):
                token = _INDEPENDENT.set(fn.__name__)
                try:
                    result = fn(*args, **kwargs)
                finally:
                    _INDEPENDENT.reset(token)
                if not isinstance(result, dict):
                    result = {"ok": False, "result": result}
                return note_execution(fn.__name__, result)
            if bound.arguments.get("submit") is False:
                chosen = step_id or step_for_public_tool(fn.__name__, stage)
                refused = require_frozen_task(chosen)
                if refused:
                    return refused
                return fn(*args, **kwargs)
            entered = _OWNER_DEPTH.get()
            with public_science(fn.__name__, step_id, stage=stage) as refused:
                if refused:
                    return refused
                try:
                    result = fn(*args, **kwargs)
                except Exception:
                    if _OWNER_DEPTH.get() == entered + 1:
                        settle_public_lease({"ok": False, "exit_code": 1, "verified": False})
                    raise
                if _OWNER_DEPTH.get() == entered + 1:
                    return settle_public_lease(result)
                return result

        wrapper.__signature__ = signature(fn)  # type: ignore[attr-defined]
        return wrapper

    return deco


def classify_public_tool(name: str) -> str:
    """Query, planning, preview, science, auxiliary, or report. Queries do not open attempts."""
    if name == "prepare_run":
        return "command_preview"
    if name in SCIENCE_TOOLS:
        return "science"
    if name in AUXILIARY_TOOLS:
        return "auxiliary"
    if name in QUERY_TOOLS or name.startswith(("list_", "describe_", "prompt_", "check_", "inspect_")):
        return "query"
    if name.startswith("plan_") or name in {"recommend_caller", "compare_callers", "compare_methods"}:
        return "planning"
    if name.startswith(("plot_", "summarize_", "collect_", "publish_")):
        return "report"
    return "unclassified"


def command_preview(step_id: str):
    """Preview one command. It does not open a science attempt or freeze a workflow plan."""

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("scientific_attempt", False)
                result.setdefault("operation_class", "command_preview")
                result.setdefault("execution_status", "NOT_RUN")
                result.setdefault("step_completion", "NOT_RUN")
                result.setdefault("downstream_allowed", False)
            return result

        wrapper.__signature__ = signature(fn)  # type: ignore[attr-defined]
        return wrapper

    return deco


def _tool_outcome(result: Any) -> dict[str, Any]:
    """Tool ``ok`` is not an exit code and not a scientific completion."""
    if not isinstance(result, dict):
        return {"exit_code": None, "verified": False}
    exit_code = result.get("exit_code")
    if exit_code is None and result.get("ok") is False:
        exit_code = 1
    outcome = {
        "exit_code": exit_code,
        "verified": bool(result.get("verified")),
        "business_ok": result.get("business_ok"),
        "products_verified": result.get("products_verified"),
        "artifact_path": result.get("artifact_path"),
        "artifact_paths": result.get("artifact_paths"),
        "environment_ready": result.get("environment_ready"),
        "condition_met": result.get("condition_met"),
        "prep_recorded": result.get("prep_recorded"),
        "unverified": bool(result.get("unverified") or result.get("execution_unknown")),
        "job_state": result.get("job_state"),
    }
    if result.get("ok") is False:
        outcome["business_ok"] = False
    return outcome


def settle_public_lease(result: Any) -> Any:
    """Close the leased attempt with judge_step_completion. A second call does not rerun."""
    lease = _LEASE.get()
    if lease is None:
        return result
    from .task_plan import _attempt_path, _finish_attempt, _read, _write, list_artifacts, load_plan

    stored = _read(lease.manager, _attempt_path(lease.manager, lease.task_id, lease.attempt_id)) or {}
    prior_execution = str(stored.get("execution_status") or "")
    prior_status = str(stored.get("status") or "")
    outcome = _tool_outcome(result)
    terminal_execution = prior_execution in {"SUCCEEDED", "FAILED", "SKIPPED", "UNKNOWN"}
    terminal_step = prior_status in {"SUCCEEDED", "FAILED", "SKIPPED", "BLOCKED", "UNKNOWN"}
    rerun = prior_status == "BLOCKED" and prior_execution == "SUCCEEDED" and (outcome.get("artifact_path") or outcome.get("artifact_paths"))
    if terminal_execution and terminal_step and not rerun:
        _attach_artifact_status(lease, stored)
        return _annotate_tool_result(result, stored, lease)
    loaded = load_plan(lease.task_id, manager=lease.manager)
    plan = loaded.get("plan") if isinstance(loaded.get("plan"), dict) else {}
    try:
        _finish_attempt(lease.manager, lease.task_id, plan, stored, lease.unit_id, outcome)
    except Exception as exc:
        stored["status"] = "UNKNOWN"
        stored["execution_status"] = "UNKNOWN"
        stored["completion"] = "UNKNOWN"
        stored["error"] = str(exc)
    _write(lease.manager, _attempt_path(lease.manager, lease.task_id, lease.attempt_id), stored)
    _attach_artifact_status(lease, stored)
    return _annotate_tool_result(result, stored, lease)


def _attach_artifact_status(lease, stored: dict[str, Any]) -> None:
    from .task_plan import list_artifacts

    rows = [
        row for row in list_artifacts(lease.task_id, manager=lease.manager)
        if row.get("attempt_id") == lease.attempt_id
    ]
    if rows:
        stored["artifact_status"] = rows[-1].get("status")
        stored["artifacts"] = [{"artifact_id": row.get("artifact_id"), "status": row.get("status")} for row in rows]
    elif stored.get("status") != "SUCCEEDED":
        stored["artifact_status"] = "MISSING"


def _annotate_tool_result(result: Any, attempt: dict[str, Any], lease) -> Any:
    fields = {
        "execution_status": attempt.get("execution_status"),
        "step_completion": attempt.get("completion") or attempt.get("status"),
        "completion": attempt.get("completion") or attempt.get("status"),
        "artifact_status": attempt.get("artifact_status") or "MISSING",
        "artifacts": list(attempt.get("artifacts") or []),
        "downstream_allowed": (attempt.get("completion") or attempt.get("status")) == "SUCCEEDED",
        "attempt_id": attempt.get("attempt_id") or lease.attempt_id,
        "operation_key": attempt.get("operation_key") or lease.operation_key,
        "task_id": attempt.get("task_id") or lease.task_id,
        "step_id": attempt.get("step_id") or lease.step_id,
        "scientific_attempt": True,
        "lifecycle": attempt.get("status"),
    }
    if not isinstance(result, dict):
        return {"result": result, **fields}
    body = dict(result)
    for key, value in fields.items():
        if key == "artifacts":
            body[key] = value
        else:
            body[key] = value
    return body


def frozen_downstream_override(stage: str) -> dict[str, Any] | None:
    """Inside a science lease, downstream paths come from the frozen contract."""
    lease = _LEASE.get()
    if lease is None:
        return None
    from .task_plan import load_plan, resolve_downstream_contract

    loaded = load_plan(lease.task_id, manager=lease.manager, revision=lease.plan_revision)
    plan = loaded.get("plan") if loaded.get("ok") else None
    if not isinstance(plan, dict):
        return {"ok": False, "executes": False, "submit": False, "lifecycle": "BLOCKED", "error": "frozen_plan_required", "stage": stage}
    if str(plan.get("plan_revision")) != str(lease.plan_revision):
        return {"ok": False, "executes": False, "submit": False, "lifecycle": "BLOCKED", "error": "plan_revision_mismatch", "stage": stage}
    binding = resolve_downstream_contract(plan, stage, manager=lease.manager, unit_id=lease.unit_id, expected_revision=lease.plan_revision)
    if not binding.get("ok"):
        binding["lifecycle"] = "BLOCKED"
        binding["ok"] = False
    return binding


def step_for_public_tool(tool: str, stage: str = "") -> str:
    if tool == "prepare_run":
        return "caller"
    if tool == "submit_job":
        return stage
    if tool == "run_peak_calling":
        return "prep_chain"
    if stage in {"motif", "motif_import"}:
        return "motif"
    if stage in {"evaluate", "mpbs_peak"}:
        return "evaluate"
    if stage in {"ldsc", "finemapping", "gchromvar"}:
        return "genetic"
    if tool in {"run_ldsc", "run_finemapping", "run_gchromvar", "run_gwas"}:
        return "genetic"
    return "downstream"


def guard_public_execution(tool: str, step_id: str | None = None, *, stage: str = "", manager=None) -> dict[str, Any] | None:
    """Block a public tool, or leave one RUNNING attempt on the bound task.

    Returns None only when the body may proceed. An orchestrator call returns
    None without creating a task or a second attempt. This function does not
    submit a job and does not fall back to a legacy phase loop.
    """
    if in_managed_execution() or direct_science_active() or independent_preview_active():
        return None
    from .context_manager import require_bound_task
    from .task_plan import claim_public_attempt, ensure_frozen_plan

    chosen = step_id or step_for_public_tool(tool, stage)
    ident = require_bound_task(None, manager=manager)
    if not ident.get("ok"):
        return {**ident, "executes": False, "lifecycle": "BLOCKED", "tool": tool, "step_id": chosen}
    task_id = str(ident["task_id"])
    frozen = ensure_frozen_plan(task_id, chosen, manager=manager)
    if not frozen.get("ok"):
        return {
            **frozen,
            "ok": False,
            "executes": False,
            "lifecycle": "BLOCKED",
            "tool": tool,
            "step_id": chosen,
            "task_id": task_id,
        }
    claimed = claim_public_attempt(task_id, chosen, manager=manager)
    if not claimed.get("ok"):
        claimed.setdefault("lifecycle", "UNKNOWN" if claimed.get("error") == "UNKNOWN" else "BLOCKED")
        claimed["executes"] = False
        claimed["tool"] = tool
        return claimed
    return None
