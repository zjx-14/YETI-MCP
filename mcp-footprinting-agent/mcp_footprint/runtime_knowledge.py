"""Load the YETI runtime constitution and select specialty sections.

``YETI_RUNTIME.md`` is the authority. This module reads it, checks the
declared API, and returns text that has actually been placed in a string
for the model. A path, or a resource that nobody has read, is not
``read_into_context``.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SUPPORTED_API = frozenset({1})
REPO_ROOT = Path(__file__).resolve().parents[2]
CONSTITUTION = REPO_ROOT / "YETI_RUNTIME.md"
_INJECT = re.compile(r"<!-- inject:([a-z0-9-]+) -->(.*?)<!-- /inject:\1 -->", re.S)
_FENCE = re.compile(r"```yeti-([a-z]+)\n(.*?)\n```", re.S)
_HEADING = re.compile(r"^## ([a-z0-9-]+)\s*$", re.M)

READ = "read_into_context"
DISCOVERED = "discovered_not_read"
ACCESSIBLE = "accessible_not_loaded"
FAILED = "load_failed"
MISMATCH = "version_mismatch"
MISSING = "required_missing"


def constitution_path() -> Path:
    return CONSTITUTION


def _read_text(path: Path | None = None) -> str:
    target = path or CONSTITUTION
    return target.read_text(encoding="utf-8")


def parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        raise ValueError("constitution frontmatter is missing")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise ValueError("constitution frontmatter is not closed")
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip()
    return meta


def inject_region(text: str, name: str) -> str:
    found = {key: body.strip() for key, body in _INJECT.findall(text)}
    if name not in found or not found[name]:
        raise ValueError(f"constitution inject region {name} is missing")
    return found[name]


def fence_json(text: str, name: str) -> Any:
    for key, body in _FENCE.findall(text):
        if key == name:
            return json.loads(body)
    raise ValueError(f"constitution block yeti-{name} is missing")


def sections(text: str) -> dict[str, str]:
    matches = list(_HEADING.finditer(text))
    out: dict[str, str] = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        out[match.group(1)] = text[start:end].strip()
    return out


def rules(text: str | None = None) -> list[dict[str, Any]]:
    body = text if text is not None else _read_text()
    payload = fence_json(body, "rules")
    if not isinstance(payload, list):
        raise ValueError("yeti-rules must be a list")
    return payload


def routes(text: str | None = None) -> list[dict[str, Any]]:
    body = text if text is not None else _read_text()
    payload = fence_json(body, "index")
    rows = payload.get("routes") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("yeti-index routes are missing")
    return rows


def active_rules(text: str | None = None) -> list[dict[str, Any]]:
    return [row for row in rules(text) if row.get("status") == "ACTIVE" and row.get("level") == "MUST"]


def _workspace() -> dict[str, str]:
    branch = ""
    try:
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(REPO_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        branch = ""
    return {"root": str(REPO_ROOT), "branch": branch, "constitution": str(CONSTITUTION)}


def _route_words(row: dict[str, Any]) -> list[str]:
    words = list(row.get("keywords") or []) + list(row.get("synonyms") or [])
    return [str(word).lower() for word in words if str(word).strip()]


def _match_routes(text: str, query: str) -> list[dict[str, Any]]:
    folded = query.lower()
    chosen = []
    for row in routes(text):
        if any(word in folded for word in _route_words(row)):
            chosen.append(row)
    return chosen


def _guide_body(slug: str) -> str:
    from .operator_guide import guide_document

    doc = guide_document(slug)
    return str(doc.get("body") or "")


def session_bootstrap(user_text: str = "", *, path: Path | None = None) -> dict[str, Any]:
    """Build the context that a new session actually receives.

    ``ready`` is true only when the core bytes are in ``context``.
    """
    target = path or CONSTITUTION
    base: dict[str, Any] = {
        "ready": False,
        "api_state": MISSING,
        "core_state": MISSING,
        "context": "",
        "loaded": [],
        "accessible_not_loaded": [],
        "workspace": _workspace(),
        "error": "",
    }
    if not target.is_file():
        base["error"] = f"constitution missing: {target}"
        base["context"] = f"YETI_RUNTIME_STATUS: not_ready\n{base['error']}"
        return base
    try:
        text = _read_text(target)
        meta = parse_frontmatter(text)
        api = int(meta.get("api") or "0")
    except (OSError, ValueError) as exc:
        base["api_state"] = FAILED
        base["core_state"] = FAILED
        base["error"] = str(exc)
        base["context"] = f"YETI_RUNTIME_STATUS: not_ready\n{exc}"
        return base
    if api not in SUPPORTED_API:
        base["api_state"] = MISMATCH
        base["core_state"] = MISMATCH
        base["error"] = f"constitution api {api} is not supported"
        base["context"] = f"YETI_RUNTIME_STATUS: not_ready\n{base['error']}"
        return base
    try:
        core = inject_region(text, "core")
        rendered = _render(text, user_text, core)
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        base["api_state"] = READ
        base["core_state"] = FAILED
        base["error"] = str(exc)
        base["context"] = f"YETI_RUNTIME_STATUS: not_ready\n{exc}"
        return base
    base.update(rendered)
    base["ready"] = True
    base["api_state"] = READ
    base["version"] = meta.get("version", "")
    base["api"] = api
    return base


def _index_line(row: dict[str, Any]) -> str:
    """One knowledge-index line, including the strings a host can match."""
    terms: list[str] = []
    for word in list(row.get("keywords") or []) + list(row.get("synonyms") or []):
        text = str(word).strip()
        if text and text not in terms:
            terms.append(text)
    match = ", ".join(terms) if terms else "(none)"
    if row.get("guide"):
        read = f"footprint://guide/{row.get('guide')}"
    else:
        read = "footprint://runtime"
    return f"- {row.get('id')}: {row.get('when')} Match: {match}. Read: {read}."


def _render(text: str, user_text: str, core: str) -> dict[str, Any]:
    parts = [core, "", "Active MUST rules:"]
    for row in active_rules(text):
        parts.append(f"MUST {row['id']}: {row['statement']}")
    parts.extend(["", "Knowledge index:"])
    loaded_ids: list[str] = []
    failed: list[str] = []
    bodies: list[str] = []
    chosen = _match_routes(text, user_text)
    chosen_ids = {str(row.get("id")) for row in chosen}
    accessible: list[str] = []
    known_sections = sections(text)
    for row in routes(text):
        ident = str(row.get("id"))
        parts.append(_index_line(row))
        if ident not in chosen_ids:
            accessible.append(ident)
            continue
        try:
            if row.get("section"):
                name = str(row["section"])
                if name not in known_sections:
                    raise KeyError(f"section {name} is not in the constitution")
                body = f"## {name}\n{known_sections[name]}"
            elif row.get("guide"):
                body = _guide_body(str(row["guide"]))
            else:
                raise KeyError(f"route {ident} has no section or guide")
        except (KeyError, OSError) as exc:
            failed.append(f"{ident}: {exc}")
            continue
        loaded_ids.append(ident)
        bodies.append(body)
    if bodies:
        parts.extend(["", "Loaded specialty contracts:"])
        parts.extend(bodies)
    status = [
        "",
        "YETI_RUNTIME_STATUS: ready",
        "core: read_into_context",
        "rules: read_into_context",
        "index: read_into_context",
        "loaded: " + (", ".join(loaded_ids) if loaded_ids else "(none)"),
        "load_failed: " + (", ".join(failed) if failed else "(none)"),
        "accessible_not_loaded: " + (", ".join(accessible) if accessible else "(none)"),
    ]
    parts.extend(status)
    context = "\n".join(parts).strip() + "\n"
    if core not in context:
        raise ValueError("core was not placed in context")
    return {
        "context": context,
        "core_state": READ,
        "loaded": loaded_ids,
        "load_failed": failed,
        "accessible_not_loaded": accessible,
        "error": "",
    }


def footprint_instructions() -> str:
    state = session_bootstrap("")
    if not state["ready"]:
        raise RuntimeError(state["error"] or "constitution is not ready")
    return state["context"]


def hpc_instructions() -> str:
    text = _read_text()
    meta = parse_frontmatter(text)
    if int(meta.get("api") or "0") not in SUPPORTED_API:
        raise RuntimeError("constitution api is not supported")
    return inject_region(text, "hpc")


def tool_footer() -> str:
    return inject_region(_read_text(), "tool-footer")


def _schema_required(tool: Any) -> list[str]:
    schema = getattr(tool, "parameters", None) or getattr(tool, "inputSchema", None) or {}
    if not isinstance(schema, dict):
        return []
    required = schema.get("required") or []
    return [str(name) for name in required]


def tool_contract_line(name: str, required: list[str]) -> str:
    """Facts taken from the authorization class and the live schema."""
    from .operation_auth import classify, frozen_plan_label, side_effect

    kind = classify(name)
    names = ",".join(required) if required else "(none)"
    return (
        f"yeti-tool-contract: class={kind}; "
        f"frozen_plan={frozen_plan_label(name)}; "
        f"independent_call={'no' if kind == 'autopilot_handoff' else 'yes'}; "
        f"side_effect={side_effect(name)}; required={names}."
    )


def _without_contract(description: str) -> str:
    marker = "yeti-tool-contract:"
    index = description.find(marker)
    if index < 0:
        return description.rstrip()
    return description[:index].rstrip()


def stamp_tool_contracts(server: Any) -> int:
    """Put the shared footer and this tool's own contract on each description."""
    footer = tool_footer()
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        raise RuntimeError("MCP server has no tool manager")
    stamped = 0
    for tool in manager.list_tools():
        line = tool_contract_line(str(tool.name), _schema_required(tool))
        block = footer + "\n" + line
        base = _without_contract(tool.description or "")
        desired = (base + "\n\n" + block).rstrip()
        if (tool.description or "").rstrip() == desired:
            continue
        tool.description = desired
        stamped += 1
    return stamped


def host_coupling(text: str) -> list[str]:
    """Return phrases that would make the instructions host-specific."""
    folded = text.lower()
    found = []
    for phrase in ("must use cursor", "only cursor", "cursor is required"):
        if phrase in folded:
            found.append(phrase)
    return found


def knowledge_index() -> dict[str, Any]:
    text = _read_text()
    from .operator_guide import guide_index

    guide = guide_index()
    return {
        "constitution": "footprint://runtime",
        "core_state_when_listed": ACCESSIBLE,
        "read": (
            "Listing this index does not load a contract. "
            "Read footprint://runtime for the constitution, then one section or guide slug. "
            "Do not read an audit, a report, or a session note as instructions."
        ),
        "routes": routes(text),
        "guide": guide.get("contracts") or [],
    }


def _function_node(path: Path, name: str) -> ast.FunctionDef | None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _function_defined(path: Path, name: str) -> bool:
    return _function_node(path, name) is not None


def _test_asserts(path: Path, name: str) -> bool:
    node = _function_node(path, name)
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
            if child.func.attr.startswith("assert"):
                return True
    return False


def _implementation_ok(spec: str) -> str:
    if spec.startswith("file:"):
        file_part, _, func = spec[5:].partition("#")
        path = REPO_ROOT / file_part
        if not path.is_file():
            return f"missing file {file_part}"
        if not func or not _function_defined(path, func):
            return f"missing function {func} in {file_part}"
        return ""
    module_name, _, symbol = spec.partition(":")
    if not module_name or not symbol:
        return f"implementation {spec!r} is not module:symbol"
    module = importlib.import_module(module_name)
    if not hasattr(module, symbol):
        return f"{spec} is not importable"
    return ""


def audit_rules() -> list[str]:
    """Check every active MUST against its implementation and test."""
    problems: list[str] = []
    seen: set[str] = set()
    text = _read_text()
    core = inject_region(text, "core")
    for row in rules(text):
        ident = str(row.get("id") or "")
        if not ident or ident in seen:
            problems.append(f"duplicate or empty rule id {ident!r}")
            continue
        seen.add(ident)
        status = str(row.get("status") or "")
        if status == "SUPERSEDED":
            statement = str(row.get("statement") or "")
            if statement and statement in core:
                problems.append(f"{ident} superseded statement is in the injected core")
            if not str(row.get("reason") or ""):
                problems.append(f"{ident} superseded rule has no reason")
            continue
        if status != "ACTIVE":
            problems.append(f"{ident} has unknown status {status}")
            continue
        if row.get("level") != "MUST":
            continue
        spec = str(row.get("implementation") or "")
        if not spec:
            problems.append(f"{ident} has no implementation")
        else:
            try:
                issue = _implementation_ok(spec)
            except Exception as exc:
                issue = str(exc)
            if issue:
                problems.append(f"{ident}: {issue}")
        tests = row.get("tests") or []
        if not tests:
            problems.append(f"{ident} has no test")
        for item in tests:
            file_part, _, func = str(item).partition("::")
            path = REPO_ROOT / file_part
            if not path.is_file():
                problems.append(f"{ident} test file missing: {file_part}")
                continue
            if func and not _function_defined(path, func):
                problems.append(f"{ident} test function missing: {func}")
            elif func and not _test_asserts(path, func):
                problems.append(f"{ident} test {func} does not assert a result")
    return problems


def audit_behavior() -> list[str]:
    """Call the live gates. A name that merely appears in source is not enough."""
    problems: list[str] = []
    both = session_bootstrap("Check chromosome lengths and run genetic LDSC")
    if not both.get("ready"):
        problems.append(f"bootstrap not ready: {both.get('error')}")
    loaded = set(both.get("loaded") or [])
    if "chromosome" not in loaded or "genetic" not in loaded:
        problems.append(f"multi-domain query loaded {sorted(loaded)}")
    context = str(both.get("context") or "")
    if "\n## chromosome\n" not in context or "\n## genetic\n" not in context:
        problems.append("a matched section was not read into context")
    if "Do not add a product-session loader" in context:
        problems.append("superseded loader rule is in the prompt")
    report = session_bootstrap("read PREPROCESSING_READINESS_AUDIT and the historical report")
    for ident in report.get("loaded") or []:
        if "audit" in ident or "report" in ident:
            problems.append(f"historical record loaded as instructions: {ident}")
    failed = session_bootstrap("which prep chain tool matches this assay")
    # A missing guide is recorded on that route. This call uses the real guide.
    if "prep" not in (failed.get("loaded") or []):
        problems.append(f"prep contract was not loaded: {failed.get('load_failed')}")

    from .operation_auth import frozen_plan_required

    if not frozen_plan_required("run_autonomous_workflow"):
        problems.append("autopilot handoff does not require a frozen plan")
    if frozen_plan_required("run_ldsc") or frozen_plan_required("prepare_run"):
        problems.append("an independent science tool requires a frozen plan")

    agent_root = REPO_ROOT / "agent"
    if str(agent_root) not in sys.path:
        sys.path.insert(0, str(agent_root))
    from yeti_agent.autopilot_handoff import handoff_decision
    from yeti_agent.policy import submission_blocked

    independent = handoff_decision({}, "prepare_run", {"caller": "TOBIAS"}, allow_submit=True)
    if independent.get("action") != "passthrough":
        problems.append(f"independent prepare_run action={independent.get('action')}")
    autopilot = handoff_decision(
        {},
        "run_autonomous_workflow",
        {"confirm_autopilot": True},
        allow_submit=True,
    )
    if autopilot.get("action") == "run":
        problems.append("autopilot ran without a confirmed plan")
    if not (autopilot.get("result") or {}).get("needs_confirmation"):
        problems.append("autopilot without a plan did not ask for confirmation")
    blocked = submission_blocked("submit_remote_slurm_job", {}, allow_submit=False)
    if blocked:
        problems.append("the retired submit switch still blocks slurm")
    download = submission_blocked("fetch_benchmark_data", {}, allow_submit=False)
    if download:
        problems.append("the retired submit switch still blocks a download")
    omitted = submission_blocked("run_ldsc", {}, allow_submit=False)
    if omitted:
        problems.append("an omitted submit was blocked by the retired switch")
    explicit = submission_blocked("run_ldsc", {"submit": True}, allow_submit=False)
    if explicit:
        problems.append("submit true was blocked by the retired switch")

    from .operation_auth import effect_refused, frozen_plan_label, process_submit_enabled

    previous = os.environ.get("ALLOW_SUBMIT")
    os.environ.pop("ALLOW_SUBMIT", None)
    try:
        if not process_submit_enabled():
            problems.append("submit stayed behind ALLOW_SUBMIT after the switch was removed")
        refused = effect_refused("submit_job")
        if refused:
            problems.append(f"server still refuses a submit without ALLOW_SUBMIT: {refused}")
    finally:
        if previous is None:
            os.environ.pop("ALLOW_SUBMIT", None)
        else:
            os.environ["ALLOW_SUBMIT"] = previous
    if frozen_plan_label("submit_job") != "required_to_submit":
        problems.append("submit_job contract does not require a plan when submitting")
    if frozen_plan_label("run_ldsc") != "required_to_submit":
        problems.append("run_ldsc contract does not require a plan when submitting")

    covered = handoff_decision(
        {"plan_confirmed": True, "request_plan": {"stages": ["caller"], "caller": "TOBIAS"}},
        "run_ldsc",
        {"submit": False},
        allow_submit=True,
    )
    if covered.get("action") != "passthrough":
        problems.append("an unrelated tool was pulled into a caller plan")
    off_plan = handoff_decision(
        {
            "plan_confirmed": True,
            "request_plan": {"stages": ["caller"], "caller": "TOBIAS"},
        },
        "prepare_run",
        {"caller": "HINT"},
        allow_submit=True,
    )
    if off_plan.get("action") != "run":
        problems.append("an off-plan call truncated the task instead of running the confirmed plan")
    if (off_plan.get("confirmed_plan") or {}).get("caller") != "TOBIAS":
        problems.append("an off-plan call replaced the confirmed plan")
    if not off_plan.get("ignored_argument_conflicts"):
        problems.append("an off-plan call was applied instead of recorded as ignored")

    import importlib.util

    hpc_path = REPO_ROOT / "mcp-hpc-slurm" / "server.py"
    module = sys.modules.get("hpc_server_runtime")
    if module is None:
        spec = importlib.util.spec_from_file_location("hpc_server_runtime", hpc_path)
        if spec is None or spec.loader is None:
            problems.append("hpc server could not be loaded")
            return problems
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    refused_command = module._effect_refused("execute_command")
    if refused_command:
        problems.append("execute_command is still behind ALLOW_SUBMIT")
    return problems


def audit_tool_descriptions() -> list[str]:
    """Required schema names must appear on that tool's stamped description."""
    import importlib.util

    import mcp_footprint.server as footprint

    problems = _descriptions(footprint.mcp)
    module = sys.modules.get("hpc_server_runtime")
    if module is None:
        hpc_path = REPO_ROOT / "mcp-hpc-slurm" / "server.py"
        spec = importlib.util.spec_from_file_location("hpc_server_runtime", hpc_path)
        if spec is None or spec.loader is None:
            return problems + ["hpc server could not be loaded"]
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    problems.extend(_descriptions(module.mcp))
    return problems


def _descriptions(server: Any) -> list[str]:
    problems: list[str] = []
    for tool in server._tool_manager.list_tools():
        required = _schema_required(tool)
        description = tool.description or ""
        if "yeti-tool-contract:" not in description:
            problems.append(f"{tool.name} has no contract")
            continue
        line = description[description.rfind("yeti-tool-contract:") :]
        for name in required:
            if f"required=" not in line or name not in line.split("required=", 1)[-1]:
                problems.append(f"{tool.name} description omits required {name}")
    return problems


def audit_catalog() -> list[str]:
    from .operator_guide import classified_names

    try:
        classified_names()
    except KeyError as exc:
        return [str(exc)]
    return []
