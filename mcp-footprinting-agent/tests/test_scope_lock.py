"""The records lock stays reentrant after mcp_footprint is imported again."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_store_lock_survives_module_reimport(tmp_path: Path):
    script = r"""
import importlib
import sys
from pathlib import Path
from mcp_footprint.context_manager import ContextManager

root = Path(sys.argv[1])
first = ContextManager(str(root / "repo"), root / "records")
held = first.store.lock()
try:
    for name in list(sys.modules):
        if name == "mcp_footprint" or name.startswith("mcp_footprint."):
            del sys.modules[name]
    reloaded = importlib.import_module("mcp_footprint.context_manager")
    second = reloaded.ContextManager(str(root / "repo"), root / "records")
    nested = second.store.lock()
    second.store.unlock(nested)
finally:
    first.store.unlock(held)
print("ok")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["YETI_CONTEXT_RECORDS_ROOT"] = str(tmp_path / "records")
    env["YETI_CONTEXT_REPOSITORY"] = str(tmp_path / "repo")
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().endswith("ok")
