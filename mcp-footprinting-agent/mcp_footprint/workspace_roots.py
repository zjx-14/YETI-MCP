"""Canonical paths under ``paths.runs_root`` (execution workdir).

New workspaces keep all agent-managed artifacts inside this tree. The MCP
install repo (``vendor/``, ``drivers/`` sources) is only a sync source — not a
default search path on the execution host.
"""

from __future__ import annotations

from pathlib import Path

# Subdirectories under runs_root (workdir)
REL_CONFIG = "config"
REL_RESOURCES = "resources"
REL_METHODS_DRIVERS = "methods/drivers"
REL_METHODS_PIPELINE = "methods/pipeline"
REL_RUNS_PIPELINE = "runs/pipeline"
REL_RUNS_UNITS = "runs/units"
REL_WORKSPACE = "_workspace"
REL_SETUP = "_setup"
REL_BENCHMARK_DATA = "benchmark_data"

# Config template defaults (expanded with {runs_root})
DEFAULT_REFERENCE_CACHE = "{runs_root}/" + REL_RESOURCES
DEFAULT_DRIVERS_DIR = "{runs_root}/" + REL_METHODS_DRIVERS
DEFAULT_PIPELINE_REPO_STAGED = "{runs_root}/" + REL_METHODS_PIPELINE
DEFAULT_PIPELINE_RUNS_ROOT = "{runs_root}/" + REL_RUNS_PIPELINE


def fixed_or_external(
    runs_root: str,
    relative: str,
    external: str | None = None,
) -> dict[str, str | bool | list[str]]:
    """Use an absolute external path, otherwise the fixed path under the work directory.

    The only question is the work directory. ``external`` is that direct override.
    """
    given = str(external or "").strip()
    if given:
        if not given.startswith("/"):
            return {
                "ok": False,
                "error": "an external location must be an absolute path",
            }
        return {"ok": True, "path": given.rstrip("/"), "source": "external"}
    root = str(runs_root or "").strip().rstrip("/")
    if not root:
        return {
            "ok": False,
            "failed": False,
            "executed": False,
            "needs_input": ["work_dir"],
            "ask": (
                "Which work directory should be used? "
                "Fixed files are placed under that directory. "
                "Pass an absolute path to use an external location instead."
            ),
        }
    rel = str(relative or "").strip().strip("/")
    path = f"{root}/{rel}" if rel else root
    return {"ok": True, "path": path, "source": "workdir"}


def path_under_workdir(path: str, runs_root: str) -> bool:
    """True when ``path`` is the workdir or a path inside it."""
    root = Path(str(runs_root or "").strip()).resolve()
    if not str(root):
        return False
    try:
        p = Path(str(path or "").strip()).resolve()
    except OSError:
        return False
    if p == root:
        return True
    try:
        p.relative_to(root)
    except ValueError:
        return False
    return True


def run_unit_dir(runs_root: str, out_name: str) -> str:
    base = str(runs_root or "").strip().rstrip("/")
    name = str(out_name or "").strip().strip("/")
    return f"{base}/{REL_RUNS_UNITS}/{name}"
