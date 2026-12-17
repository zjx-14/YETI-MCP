"""Path checks stay on the filesystem that will run the job.

An execution-host probe is used as given. A missing key in that probe is not
looked up on this machine. SSH mode with no probe refuses instead of calling
``Path.exists`` here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


class FilesystemOwnerError(RuntimeError):
    """The path was not checked because this process does not own that filesystem."""


def execution_mode(cfg: Any) -> str:
    execution = getattr(cfg, "execution", None)
    mode = str(getattr(execution, "mode", "") or "local").strip().lower()
    return mode or "local"


def bind_exists(cfg: Any, exists: Any = None) -> Callable[[str], bool]:
    """Return a path probe for ``cfg``'s execution mode.

    ``exists`` may be a callable or a ``{path: bool}`` map from the execution
    host. Paths absent from the map are not present. They are not stat'ed locally.
    """
    if exists is not None:
        if callable(exists):
            return exists
        mapping = exists

        def from_map(path: str, _mapping: Any = mapping) -> bool:
            return bool(_mapping.get(path, False))

        return from_map
    mode = execution_mode(cfg)
    if mode == "local":
        return lambda path: bool(path) and Path(path).exists()

    def refuse(path: str, _mode: str = mode) -> bool:
        raise FilesystemOwnerError(
            f"Refusing to stat {path} on the MCP host while execution.mode is {_mode}. "
            "Pass an exists probe from the host that owns the path."
        )

    return refuse
