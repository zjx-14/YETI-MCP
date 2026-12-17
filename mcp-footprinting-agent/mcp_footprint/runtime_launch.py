"""Authorize the MCP process before it serves tools.

Source hashes, the module allowlist, and the runtime pin stay in
``runtime_identity`` and ``runtime_pin``. This module decides whether the
process is running the agent code in the checkout that launched it. Git
metadata is diagnostic. A recorded baseline is not an allowlist.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INTEGRATION_BRANCH = "test"
BASELINE_RELATIVE = Path("config/runtime/integration_baseline.json")
LAUNCHER_RELATIVE = "scripts/run_yeti_mcp.sh"
SCHEMA_VERSION = 1
VERIFICATION_STATES = ("NOT_RUN", "PASS", "FAIL", "BLOCKED")
_COMMIT = r"^[0-9a-f]{40}$"


def repository_root() -> Path:
    """Checkout that launched this process, or the directory that contains this file."""
    from .runtime_identity import checkout_root

    return checkout_root()


def shared_python() -> Path:
    """Interpreter selected by the core lock. The checkout does not contain it."""
    from .runtime_resolver import env_prefix

    return env_prefix("core") / "bin" / "python"


def baseline_file(root: Path | None = None) -> Path:
    return (root or repository_root()) / BASELINE_RELATIVE


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _common_dir(root: Path, common: str) -> Path:
    path = Path(common)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def is_primary_worktree(root: Path) -> bool:
    """True only for the main worktree. Linked worktrees keep a private git dir."""
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    common = _git(root, "rev-parse", "--git-common-dir")
    if not git_dir or not common:
        return False
    return Path(git_dir).resolve() == _common_dir(root, common)


def authorize_repository(root: Path) -> list[str]:
    """Confirm this directory contains the agent code this process will run.

    The decision is the package on disk. A git worktree, a branch name, and a
    commit are not required.
    """
    root = root.resolve()
    package = root / "mcp-footprinting-agent" / "mcp_footprint"
    if (package / "runtime_launch.py").is_file() and (package / "runtime_identity.py").is_file():
        return []
    return [f"{root} does not contain this MCP agent's mcp_footprint package"]


def authorize_process() -> list[str]:
    """Confirm the imported package, interpreter, cwd, and checkout together."""
    import mcp_footprint
    from .runtime_identity import _capture_startup, runtime_identity

    root = repository_root()
    errors = authorize_repository(root)
    # A private snapshot does not latch the process that is running the tests.
    report = runtime_identity(_state=_capture_startup())
    package = Path(mcp_footprint.__file__).resolve().parent
    expected_package = (root / "mcp-footprinting-agent" / "mcp_footprint").resolve()
    if package != expected_package:
        errors.append(
            f"imported mcp_footprint from {package}, expected {expected_package}"
        )
    reported_package = Path(str(report.get("package") or "")).resolve()
    if reported_package != expected_package:
        errors.append(
            f"runtime identity package is {reported_package}, expected {expected_package}"
        )
    reported_root = Path(str(report.get("repository") or "")).resolve()
    if reported_root != root:
        errors.append(f"runtime identity repository is {reported_root}, expected {root}")
    from .runtime_resolver import assess_process_runtime

    errors.extend(assess_process_runtime())
    cwd = Path.cwd().resolve()
    if cwd != root:
        errors.append(f"working directory is {cwd}, expected {root}")
    if Path(str(report.get("cwd") or "")).resolve() != root:
        errors.append("runtime identity working directory is not this MCP agent checkout")
    mismatch = list((report.get("drift") or {}).get("path_mismatch") or [])
    if mismatch:
        errors.append("runtime identity path mismatch: " + ", ".join(mismatch))
    loaded = ""
    for row in report.get("modules") or []:
        if row.get("name") == "__init__.py":
            loaded = str(row.get("loaded_path") or "")
            break
    if loaded and Path(loaded).resolve().parent != expected_package:
        errors.append(f"loaded package path is {loaded}")
    return errors


def _status(value: str, label: str) -> str:
    if value not in VERIFICATION_STATES:
        raise ValueError(f"{label} must be one of {VERIFICATION_STATES}, got {value!r}")
    return value


def validate_baseline(data: Any) -> list[str]:
    """Schema check. A different HEAD is not an error; that is ``baseline_relation``."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["baseline is not an object"]
    blob = json.dumps(data)
    for banned in ("BEGIN OPENSSH PRIVATE KEY", "BEGIN PRIVATE KEY", "AKIA"):
        if banned in blob:
            errors.append("baseline contains credential material")
    required = (
        "schema_version",
        "repository_role",
        "integration_branch",
        "integration_commit",
        "runtime_source_root",
        "python_interpreter",
        "mcp_configuration",
        "launcher",
        "verification_timestamp",
        "CODE_VERIFIED",
        "PROTOCOL_VERIFIED",
        "RUNTIME_VERIFIED",
    )
    for key in required:
        if key not in data:
            errors.append(f"missing {key}")
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version is not 1")
    if data.get("repository_role") != "authoritative_integration_worktree":
        errors.append("repository_role is not the integration worktree")
    if data.get("integration_branch") != INTEGRATION_BRANCH:
        errors.append("integration_branch is not test")
    commit = str(data.get("integration_commit") or "")
    if len(commit) != 40 or any(ch not in "0123456789abcdef" for ch in commit):
        errors.append("integration_commit is not a full git commit")
    root = data.get("runtime_source_root")
    if not isinstance(root, str) or not Path(root).is_absolute():
        errors.append("runtime_source_root is not an absolute path")
    interpreter = data.get("python_interpreter")
    if not isinstance(interpreter, str) or not Path(interpreter).is_absolute():
        errors.append("python_interpreter is not an absolute path")
    lock = data.get("runtime_lock_sha256")
    if lock is not None:
        text = str(lock)
        if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
            errors.append("runtime_lock_sha256 is not a sha256 digest")
    if data.get("launcher") != LAUNCHER_RELATIVE:
        errors.append("launcher is not scripts/run_yeti_mcp.sh")
    if not isinstance(data.get("mcp_configuration"), str) or not data.get("mcp_configuration"):
        errors.append("mcp_configuration is empty")
    if not isinstance(data.get("verification_timestamp"), str) or not data.get("verification_timestamp"):
        errors.append("verification_timestamp is empty")
    for label in ("CODE_VERIFIED", "PROTOCOL_VERIFIED", "RUNTIME_VERIFIED"):
        if data.get(label) not in VERIFICATION_STATES:
            errors.append(f"{label} is not a verification state")
    if "head_policy" in data and "allowlist" not in str(data.get("head_policy")):
        errors.append("head_policy must say the commit is not an allowlist")
    return errors


def baseline_relation(path: Path, *, head: str | None = None) -> str:
    """MATCH, DIFFERENT, ABSENT, or INVALID. DIFFERENT does not block startup."""
    if not path.is_file():
        return "ABSENT"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "INVALID"
    if validate_baseline(data):
        return "INVALID"
    observed = head if head is not None else _git(repository_root(), "rev-parse", "HEAD")
    recorded = str(data.get("integration_commit") or "")
    if observed and observed == recorded:
        return "MATCH"
    if observed and recorded:
        return "DIFFERENT"
    return "INVALID"


def record_baseline(
    path: Path,
    *,
    code: str,
    protocol: str,
    runtime: str,
    mcp_configuration: str = ".cursor/mcp.json#yeti-footprint",
) -> dict[str, Any]:
    """Write one explicit baseline. Refuses a process that is not the official checkout."""
    errors = authorize_process()
    if errors:
        raise RuntimeError("refusing to record a baseline: " + "; ".join(errors))
    root = repository_root()
    head = _git(root, "rev-parse", "HEAD")
    if len(head) != 40:
        raise RuntimeError("cannot record a baseline without the integration HEAD")
    from .runtime_resolver import core_lock_sha256

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repository_role": "authoritative_integration_worktree",
        "integration_branch": INTEGRATION_BRANCH,
        "integration_commit": head,
        "runtime_source_root": str(root),
        "python_interpreter": str(Path(sys.executable)),
        "python_resolved": str(Path(sys.executable).resolve()),
        "runtime_lock_sha256": core_lock_sha256(),
        "mcp_configuration": mcp_configuration,
        "launcher": LAUNCHER_RELATIVE,
        "verification_timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "CODE_VERIFIED": _status(code, "CODE_VERIFIED"),
        "PROTOCOL_VERIFIED": _status(protocol, "PROTOCOL_VERIFIED"),
        "RUNTIME_VERIFIED": _status(runtime, "RUNTIME_VERIFIED"),
        "head_policy": (
            "Recorded when this file is explicitly updated. "
            "Startup does not treat the commit as an allowlist."
        ),
    }
    problems = validate_baseline(payload)
    if problems:
        raise RuntimeError("baseline failed validation: " + "; ".join(problems))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def startup_diagnostics() -> str:
    """Human lines for stderr. Does not include environment values or file bytes."""
    from .runtime_identity import runtime_identity

    report = runtime_identity()
    relation = baseline_relation(baseline_file())
    python = Path(sys.executable).resolve()
    lines = [
        f"repository={report.get('repository', '')}",
        f"branch={report.get('branch', '')}",
        f"head={report.get('head', '')}",
        f"interpreter={sys.executable}",
        f"interpreter_resolved={python}",
        f"python_prefix={Path(sys.prefix).resolve()}",
        f"pythonpath={os.environ.get('PYTHONPATH', '')}",
        f"runtime_lock={report.get('runtime_lock_sha256', '')}",
        f"package={report.get('package', '')}",
        f"workdir={report.get('cwd', '')}",
        f"config={os.environ.get('FOOTPRINT_MCP_CONFIG', '')}",
        f"baseline={relation}",
    ]
    return "\n".join(lines)


def run_startup_check() -> int:
    errors = authorize_process()
    print(startup_diagnostics(), file=sys.stderr)
    if errors:
        for item in errors:
            print(f"identity=rejected {item}", file=sys.stderr)
        return 1
    print("identity=ok", file=sys.stderr)
    return 0


def _tool_json(result: Any) -> Any:
    if getattr(result, "isError", False):
        text = "\n".join(getattr(block, "text", "") for block in result.content)
        raise RuntimeError(text or "tool call failed")
    chunks = [getattr(block, "text", "") for block in result.content if getattr(block, "text", "")]
    raw = "\n".join(chunks).strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}


def run_protocol_probe() -> int:
    """Speak MCP stdio to the official launcher. This does not reload a running client."""
    import asyncio

    from mcp import ClientSession, StdioServerParameters, stdio_client

    root = repository_root()
    os.chdir(root)
    errors = authorize_process()
    if errors:
        for item in errors:
            print(item, file=sys.stderr)
        return 1
    configured = json.loads((root / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    configured_env = dict(configured["mcpServers"]["yeti-footprint"].get("env") or {})
    env = os.environ.copy()
    for key in (
        "PYTHONPATH",
        "FOOTPRINT_MCP_WORKDIR",
        "FOOTPRINT_MCP_MODE",
        "FOOTPRINT_MCP_SSH_HOST",
        "FOOTPRINT_MCP_SCHEDULER",
        "FOOTPRINT_MCP_CONTAINER_RUNTIME",
        "FOOTPRINT_MCP_RUNS_ROOT",
        "FOOTPRINT_MCP_CONFIG",
    ):
        env.pop(key, None)
    for key, value in configured_env.items():
        if key in {"PYTHONPATH", "FOOTPRINT_MCP_WORKDIR"}:
            continue
        env[key] = str(value).replace("${workspaceFolder}", str(root))
    params = StdioServerParameters(
        command="/bin/sh",
        args=[str(root / LAUNCHER_RELATIVE)],
        env=env,
        cwd=str(root),
    )

    async def _run() -> dict[str, Any]:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=180) as session:
                await session.initialize()
                tools: list[str] = []
                cursor = None
                while True:
                    page = await session.list_tools() if cursor is None else await session.list_tools(cursor=cursor)
                    tools.extend(tool.name for tool in page.tools)
                    cursor = getattr(page, "nextCursor", None) or getattr(page, "next_cursor", None)
                    if not cursor:
                        break
                resources = await session.list_resources()
                registry = await session.read_resource("footprint://registry")
                callers = _tool_json(await session.call_tool("list_callers", {}))
                identity = _tool_json(await session.call_tool("runtime_identity", {}))
                route = _tool_json(await session.call_tool(
                    "plan_figure_route",
                    {"panel": "assay_footprint_length_ridges"},
                ))
                listed = _tool_json(await session.call_tool(
                    "list_figure_panels",
                    {},
                ))
                return {
                    "tools": tools,
                    "resources": [str(item.uri) for item in resources.resources],
                    "registry_parts": len(getattr(registry, "contents", []) or []),
                    "callers_ok": isinstance(callers, dict) and bool(callers),
                    "identity": identity,
                    "route": route.get("tool"),
                    "n_subplots": route.get("n_subplots"),
                    "catalog_subplots": listed.get("n_subplots"),
                    "drawable_subplots": listed.get("n_drawable_subplots"),
                }

    try:
        summary = asyncio.run(_run())
    except Exception as exc:
        print(f"protocol=FAIL {exc}", file=sys.stderr)
        return 1

    required = {
        "list_callers",
        "recommend_caller",
        "prepare_run",
        "submit_job",
        "plan_figure_route",
        "list_figure_panels",
        "runtime_identity",
        "server_config",
    }
    identity = summary["identity"]
    problems: list[str] = []
    missing = sorted(required - set(summary["tools"]))
    if missing:
        problems.append("missing tools " + ", ".join(missing))
    if "footprint://registry" not in summary["resources"] or summary["registry_parts"] < 1:
        problems.append("registry resource was not readable")
    if not summary["callers_ok"]:
        problems.append("list_callers returned nothing")
    if summary["route"] != "plot_length_ridges" or summary["n_subplots"] != 8:
        problems.append(
            f"figure route was {summary['route']} with {summary['n_subplots']} subplots"
        )
    if summary["catalog_subplots"] != 317 or summary["drawable_subplots"] != 20:
        problems.append(
            "figure catalog counts were "
            f"{summary['catalog_subplots']} / {summary['drawable_subplots']}"
        )
    package = str(identity.get("package") or "")
    if package != str((root / "mcp-footprinting-agent" / "mcp_footprint").resolve()):
        problems.append(f"protocol package is {package}")
    if Path(str(identity.get("cwd") or "")).resolve() != root:
        problems.append("protocol working directory is not this MCP agent checkout")
    expected_prefix = shared_python().parent.parent.resolve()
    if Path(str(identity.get("python_prefix") or "")).resolve() != expected_prefix:
        problems.append("protocol interpreter is not the shared core runtime")
    if (identity.get("drift") or {}).get("path_mismatch"):
        problems.append("protocol identity reported a path mismatch")
    report = {
        "protocol": "PASS" if not problems else "FAIL",
        "tool_count": len(summary["tools"]),
        "resource_count": len(summary["resources"]),
        "package": package,
        "cwd": identity.get("cwd"),
        "branch": identity.get("branch"),
        "head": identity.get("head"),
        "python": identity.get("python"),
        "route": summary["route"],
        "n_subplots": summary["n_subplots"],
        "catalog_subplots": summary["catalog_subplots"],
        "drawable_subplots": summary["drawable_subplots"],
        "problems": problems,
    }
    print(json.dumps(report, indent=2))
    if problems:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--protocol"]:
        return run_protocol_probe()
    if args:
        print(
            "usage: python -m mcp_footprint.runtime_launch [--protocol]",
            file=sys.stderr,
        )
        return 2
    return run_startup_check()


if __name__ == "__main__":
    raise SystemExit(main())
