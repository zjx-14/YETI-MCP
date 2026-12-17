"""Apply execution settings to the config for this call.

The startup config is not changed. A later call does not see this call's host,
partition, or work directory unless that call passes them again.
"""

from __future__ import annotations

import copy
import os
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any

from .config import Config, unwrap_config, use_session_config

_USER_NAMED_ROOTS: set[str] = set()
_SUBMISSION_CHOSEN = False
# Kept only so a call can clear values written before this process stopped
# remembering them. Tool calls do not read these for a later call.
_CONVERSATION_WORK_DIR = ""
_CONVERSATION_PARTITION = ""
_CALL_CHOSEN: ContextVar[bool | None] = ContextVar("yeti_call_submission_chosen", default=None)
_CALL_ROOTS: ContextVar[set[str] | None] = ContextVar("yeti_call_named_roots", default=None)


def conversation_runtime() -> dict[str, str]:
    """Partition and work directory already given in this process."""
    return {
        "work_dir": _CONVERSATION_WORK_DIR,
        "partition": _CONVERSATION_PARTITION,
    }


def clear_conversation_runtime() -> None:
    """Drop work directory and partition remembered during this call."""
    global _CONVERSATION_WORK_DIR, _CONVERSATION_PARTITION
    _CONVERSATION_WORK_DIR = ""
    _CONVERSATION_PARTITION = ""


def remember_conversation_runtime(*, work_dir: str = "", partition: str = "") -> None:
    """Keep values for later calls in this conversation. Do not store a default."""
    global _CONVERSATION_WORK_DIR, _CONVERSATION_PARTITION
    chosen_dir = str(work_dir or "").strip().rstrip("/")
    chosen_part = str(partition or "").strip()
    if chosen_dir:
        _CONVERSATION_WORK_DIR = chosen_dir
    if chosen_part:
        _CONVERSATION_PARTITION = chosen_part


def _chosen_flag() -> bool:
    bound = _CALL_CHOSEN.get()
    if bound is not None:
        return bound
    return _SUBMISSION_CHOSEN


def _named_roots() -> set[str]:
    bound = _CALL_ROOTS.get()
    return bound if bound is not None else _USER_NAMED_ROOTS


def note_submission_chosen() -> None:
    """Record that this call chose a host. Do not record it for other calls."""
    if _CALL_CHOSEN.get() is not None:
        _CALL_CHOSEN.set(True)
        return
    global _SUBMISSION_CHOSEN
    _SUBMISSION_CHOSEN = True


def bind_call_execution_flags() -> tuple[Token[bool | None], Token[set[str] | None]] | None:
    """Give this call its own submission flag and named-root set."""
    if _CALL_CHOSEN.get() is not None:
        return None
    return (
        _CALL_CHOSEN.set(_SUBMISSION_CHOSEN),
        _CALL_ROOTS.set(set(_USER_NAMED_ROOTS)),
    )


def reset_call_execution_flags(
    token: tuple[Token[bool | None], Token[set[str] | None]] | None,
) -> None:
    if token is None:
        return
    chosen, roots = token
    _CALL_ROOTS.reset(roots)
    _CALL_CHOSEN.reset(chosen)


def user_named_root(path: str) -> bool:
    return str(path or "").rstrip("/") in _named_roots()


def submission_is_chosen(cfg: Config) -> bool:
    """True only after the user picks a host, or the site file is already remote.

    ``mode: local`` with ``scheduler: none`` is the portable default, including
    when the launcher exports those values. It is not a choice of where to submit.
    """
    if _chosen_flag():
        return True
    mode = str(getattr(cfg.execution, "mode", "") or "").strip().lower()
    scheduler = str(getattr(cfg.execution, "scheduler", "") or "").strip().lower()
    return mode == "ssh" or scheduler == "slurm"


def open_execution_question(cfg: Config) -> dict[str, Any]:
    """Ask for a submission method and a work directory that nobody has set.

    A configured local runs path is not offered as the answer.
    """
    from .workdir import workdir_is_confirmed

    missing: list[str] = []
    if not submission_is_chosen(cfg):
        missing.append("submission")
    named = user_named_root(str(cfg.runs_root or "")) or workdir_is_confirmed(cfg)
    if not named and str(getattr(cfg.execution, "mode", "") or "").strip().lower() != "ssh":
        missing.append("workdir")
    if not missing:
        return {}
    question = "Ask the user."
    if missing == ["submission", "workdir"]:
        question = (
            "Neither the submission mode nor the work directory is chosen. "
            "Ask the user whether jobs run on this machine or are submitted to Slurm, "
            "and for the absolute work directory on that machine. "
            "The local mode and runs directory in the current config are not a choice already made."
        )
    elif missing == ["submission"]:
        question = (
            "The submission mode is not chosen. Ask the user whether jobs run on this machine "
            "or are submitted to Slurm. Do not treat local in the current config as a chosen mode."
        )
    else:
        question = (
            "The work directory is not chosen. Ask the user for the absolute path on the execution host. "
            "Do not keep the local runs directory from the config."
        )
    return {
        "needs_input": True,
        "missing": missing,
        "question": question,
        "decided": False,
    }


def public_execution(cfg: Config) -> dict[str, Any]:
    """Execution fields safe to show. An unchosen local default is left blank."""
    execution = cfg.execution
    chosen = submission_is_chosen(cfg)
    shown = {
        "decided": chosen,
        "mode": execution.mode if chosen else "",
        "ssh_host": execution.ssh_host if chosen else "",
        "executor_id": execution.executor_id if chosen else "",
        "scheduler": execution.scheduler if chosen else "",
        "container_runtime": execution.container_runtime if chosen else "",
        "binds": list(execution.binds or []) if chosen else [],
        "partition": execution.slurm.partition if chosen else "",
    }
    if not chosen:
        shown["configured_default"] = {
            "mode": execution.mode,
            "scheduler": execution.scheduler,
            "runs_root": str(cfg.runs_root or ""),
            "note": "Launcher default, not a submission mode or work directory the user chose.",
        }
    return shown


def _rewrite(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        if old and (value == old or value.startswith(old + "/")):
            return new + value[len(old):]
        if old.endswith("/runs") and (value == "runs" or value.startswith("runs/")):
            return new + value[len("runs"):]
        return value
    if isinstance(value, Path):
        text = _rewrite(str(value), old, new)
        return value if text == str(value) else Path(text)
    if isinstance(value, list):
        return [_rewrite(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _rewrite(item, old, new) for key, item in value.items()}
    if hasattr(value, "__dict__") and value.__class__.__module__ != "builtins":
        for key, item in list(vars(value).items()):
            setattr(value, key, _rewrite(item, old, new))
        return value
    return value


def _materialize_empty_root(cfg: Config, new: str) -> None:
    """Expand path templates that were blank because no work directory was set."""
    from .config import load_config

    saved_execution = copy.deepcopy(cfg.execution)
    saved_path = cfg.config_path
    previous = os.environ.get("FOOTPRINT_MCP_RUNS_ROOT")
    os.environ["FOOTPRINT_MCP_RUNS_ROOT"] = new
    try:
        loaded = load_config(saved_path or None)
    finally:
        if previous is None:
            os.environ.pop("FOOTPRINT_MCP_RUNS_ROOT", None)
        else:
            os.environ["FOOTPRINT_MCP_RUNS_ROOT"] = previous
    loaded_execution = loaded.execution
    cfg.__dict__.update(copy.deepcopy(loaded.__dict__))
    saved_execution.binds = list(loaded_execution.binds or [])
    saved_execution.containers_dir = loaded_execution.containers_dir
    cfg.execution = saved_execution
    cfg.config_path = saved_path
    cfg.runs_root = new


def relocate_runs_root(cfg: Config, work_dir: str) -> str:
    """Point ``cfg`` at an absolute directory on the execution host."""
    cfg = unwrap_config(cfg)
    new = str(work_dir or "").strip().rstrip("/")
    if not new:
        cfg.runs_root = ""
        return ""
    if not new.startswith("/"):
        raise ValueError("work directory must be an absolute path on the execution host")
    from .config import ConfigLoadError, _refuse_checkout_prefix, outside_checkout

    try:
        if str(getattr(cfg.execution, "mode", "") or "") == "ssh":
            _refuse_checkout_prefix(new, what="a work directory")
        else:
            outside_checkout(Path(new), what="a work directory")
    except ConfigLoadError as exc:
        raise ValueError(str(exc)) from exc
    old = str(cfg.runs_root or "").rstrip("/")
    if old == new:
        _named_roots().add(new)
        return new
    if not old:
        _materialize_empty_root(cfg, new)
    else:
        _rewrite(cfg, old, new)
        cfg.runs_root = new
        if not str(cfg.execution.containers_dir or "").strip():
            cfg.execution.containers_dir = f"{new}/_workspace/containers"
    _named_roots().add(new)
    return new


def bind_registered_executor(cfg: Config, registered: dict[str, Any]) -> list[str]:
    """Apply a registered executor to ``cfg`` for this call."""
    cfg = unwrap_config(cfg)
    spec = registered.get("executor") if isinstance(registered.get("executor"), dict) else {}
    transport = str(spec.get("transport") or "").strip().lower()
    executor_id = str(spec.get("executor_id") or registered.get("executor_id") or "").strip()
    scheduler = str(spec.get("scheduler") or "none").strip().lower()
    if scheduler == "local":
        scheduler = "none"
    partition = str(spec.get("partition") or "").strip()
    capabilities = [str(item).strip().lower() for item in (spec.get("capabilities") or [])]
    work_dir = str(spec.get("work_dir") or "").strip()
    notes: list[str] = []
    note_submission_chosen()
    if transport == "local":
        cfg.execution.mode = "local"
        cfg.execution.executor_id = executor_id
        cfg.execution.ssh_host = ""
        cfg.execution.scheduler = scheduler if scheduler in {"none", "slurm"} else "none"
    else:
        cfg.execution.mode = "ssh"
        cfg.execution.executor_id = executor_id
        cfg.execution.ssh_host = str(spec.get("ssh_host") or "").strip()
        cfg.execution.scheduler = scheduler if scheduler in {"none", "slurm"} else "none"
        if "apptainer" in capabilities:
            cfg.execution.container_runtime = "apptainer"
        elif "docker" in capabilities:
            cfg.execution.container_runtime = "docker"
    if partition:
        cfg.execution.slurm.partition = partition
    if work_dir:
        relocate_runs_root(cfg, work_dir)
    notes.append(
        "This call now uses the registered executor: "
        f"mode {cfg.execution.mode}, executor {cfg.execution.executor_id or '(local)'}, "
        f"scheduler {cfg.execution.scheduler}, "
        f"partition {cfg.execution.slurm.partition or '(none)'}, "
        f"container {cfg.execution.container_runtime or '(unset)'}, "
        f"runs_root {cfg.runs_root}."
    )
    notes.append(
        "Pass these settings as execution on later calls. "
        "They are not a default for another conversation."
    )
    return notes


def export_execution_spec(cfg: Config) -> dict[str, Any]:
    """Settings the caller must pass as ``execution`` on the next tool call."""
    from .config import is_call_config_path

    cfg = unwrap_config(cfg)
    spec = {
        "mode": cfg.execution.mode,
        "ssh_host": cfg.execution.ssh_host,
        "executor_id": cfg.execution.executor_id,
        "scheduler": cfg.execution.scheduler,
        "partition": cfg.execution.slurm.partition,
        "container_runtime": cfg.execution.container_runtime,
        "binds": list(cfg.execution.binds or []),
        "work_dir": str(cfg.runs_root or ""),
        "submission_chosen": submission_is_chosen(cfg),
    }
    config_file = str(cfg.config_path or "")
    if is_call_config_path(config_file):
        spec["config_file"] = config_file
    return spec


def _assign_execution_fields(cfg: Config, spec: dict[str, Any]) -> None:
    """Copy transport and scheduler fields. Does not load a config file."""
    execution = cfg.execution
    if spec.get("mode"):
        execution.mode = str(spec["mode"]).strip().lower()
    if "ssh_host" in spec:
        execution.ssh_host = str(spec.get("ssh_host") or "")
    if "executor_id" in spec:
        execution.executor_id = str(spec.get("executor_id") or "")
    if spec.get("scheduler"):
        scheduler = str(spec["scheduler"]).strip().lower()
        execution.scheduler = "none" if scheduler == "local" else scheduler
    if "container_runtime" in spec:
        execution.container_runtime = str(spec.get("container_runtime") or "")
    if isinstance(spec.get("binds"), list):
        execution.binds = [str(item) for item in spec["binds"]]
    if "partition" in spec:
        execution.slurm.partition = str(spec.get("partition") or "")


def apply_execution_spec(cfg: Config, spec: dict[str, Any]) -> None:
    """Copy one call's execution settings onto ``cfg``. Nothing is stored.

    ``config_file`` is loaded only when it is the timestamped file returned for
    this conversation. The execution mode is applied first so an SSH executor
    reads that file on the execution host. That load keeps the file's own
    execution settings, so a portable ``FOOTPRINT_MCP_MODE=local`` does not
    fail validation before this call's fields are applied again.
    """
    from .config import adopt_call_config, prepare_remote_config_read

    cfg = unwrap_config(cfg)
    _assign_execution_fields(cfg, spec)
    config_file = str(spec.get("config_file") or "").strip()
    if config_file:
        prepare_remote_config_read(cfg, spec, config_file)
        adopt_call_config(cfg, config_file)
        _assign_execution_fields(cfg, spec)
        prepare_remote_config_read(cfg, spec, config_file)
    work_dir = str(spec.get("work_dir") or "").strip()
    if work_dir:
        relocate_runs_root(cfg, work_dir)
    if spec.get("submission_chosen"):
        note_submission_chosen()


def begin_tool_scope(
    execution: dict[str, Any] | None,
    *,
    proxy: bool,
    live: Config,
) -> dict[str, Any]:
    """Bind a private config for this call. Nested calls share it unless overridden."""
    from .config import ActiveConfig, base_config, bind_call_config, call_config, load_config
    from .workdir import bind_call_workdir_state

    tokens: dict[str, Any] = {}
    try:
        first = call_config() is None
        if first:
            tokens["workdir"] = bind_call_workdir_state()
            tokens["flags"] = bind_call_execution_flags()
            _bind_call_memory(tokens)
            if proxy:
                cfg = copy.deepcopy(base_config())
            elif isinstance(live, ActiveConfig):
                cfg = load_config()
            else:
                cfg = live
            tokens["cfg"] = bind_call_config(cfg)
        elif execution and proxy:
            tokens["cfg"] = bind_call_config(copy.deepcopy(call_config()))
        elif proxy:
            tokens["cfg"] = bind_call_config(call_config())
        if execution:
            from .config import call_config as current

            target = current() if current() is not None else live
            apply_execution_spec(target, execution)
    except Exception:
        end_tool_scope(tokens)
        raise
    return tokens


def end_tool_scope(tokens: dict[str, Any]) -> None:
    """Drop this call's config. The startup config is unchanged."""
    from .config import reset_call_config
    from .workdir import reset_call_workdir_state

    cfg_token = tokens.get("cfg")
    if cfg_token is not None:
        reset_call_config(cfg_token)
    reset_call_execution_flags(tokens.get("flags"))
    reset_call_workdir_state(tokens.get("workdir"))
    _reset_call_memory(tokens)


def open_worker_scope(cfg: Config) -> dict[str, Any]:
    """Bind ``cfg`` on a background thread. Threads do not inherit call state."""
    from .config import bind_call_config
    from .workdir import bind_call_workdir_state

    cfg = unwrap_config(cfg)
    tokens: dict[str, Any] = {
        "cfg": bind_call_config(cfg),
        "flags": bind_call_execution_flags(),
        "workdir": bind_call_workdir_state(),
    }
    _bind_call_memory(tokens)
    note_submission_chosen()
    root = str(cfg.runs_root or "").rstrip("/")
    if root.startswith("/"):
        _named_roots().add(root)
    return tokens


def _bind_call_memory(tokens: dict[str, Any]) -> None:
    """Private demo, download approval, and step ledger for this call."""
    from .chip_unions import bind_chip_confirmations
    from .demo_packages import bind_call_demo
    from .fimo_staging import bind_fimo_confirmations
    from .reference_set import bind_reference_confirmations
    from .step_resource_record import bind_call_ledger

    tokens["demo"] = bind_call_demo()
    tokens["fimo"] = bind_fimo_confirmations()
    tokens["reference"] = bind_reference_confirmations()
    tokens["chip"] = bind_chip_confirmations()
    tokens["ledger"] = bind_call_ledger()


def _reset_call_memory(tokens: dict[str, Any]) -> None:
    from .chip_unions import reset_chip_confirmations
    from .demo_packages import reset_call_demo
    from .fimo_staging import reset_fimo_confirmations
    from .reference_set import reset_reference_confirmations
    from .step_resource_record import reset_call_ledger

    reset_call_ledger(tokens.get("ledger"))
    reset_chip_confirmations(tokens.get("chip"))
    reset_reference_confirmations(tokens.get("reference"))
    reset_fimo_confirmations(tokens.get("fimo"))
    reset_call_demo(tokens.get("demo"))


def persist_active_execution(cfg: Config) -> None:
    """Do not write a host record for the next process or another conversation."""
    del cfg


def finish_active_execution(status: str) -> None:
    """A finished run does not write its host or status for another conversation."""
    del status


def save_execution_session(cfg: Config, spec: dict[str, Any]) -> None:
    """Runtime choices are not written to a file another conversation would load."""
    del cfg, spec


def read_saved_session() -> dict[str, Any]:
    """No checkout file is a conversation's partition or work directory."""
    return {}


def restore_execution_session(cfg: Config) -> bool:
    """Do not load a host, partition, or work directory from an earlier run."""
    del cfg
    return False


def clear_execution_session_for_tests() -> None:
    global _SUBMISSION_CHOSEN, _CONVERSATION_WORK_DIR, _CONVERSATION_PARTITION
    use_session_config(None)
    _USER_NAMED_ROOTS.clear()
    _SUBMISSION_CHOSEN = False
    _CONVERSATION_WORK_DIR = ""
    _CONVERSATION_PARTITION = ""
