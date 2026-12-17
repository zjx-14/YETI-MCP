"""Fixed tool sequences with no LLM. Used to smoke the MCP servers."""

from __future__ import annotations

from typing import Any

CHAINS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    # Read-only. Does not SSH into a heavy job and does not sbatch.
    "smoke-readonly": [
        ("server_config", {}),
        ("list_callers", {}),
        ("list_benchmark_datasets", {}),
    ],
    # Connectivity check only. Opt-in; not part of CI level A.
    "hpc-connect": [
        ("connect_hpc", {}),
    ],
}


async def run_chain(client: Any, name: str, *, timeout_seconds: float | None = 120) -> dict[str, Any]:
    if name not in CHAINS:
        known = ", ".join(sorted(CHAINS))
        raise KeyError(f"Unknown chain {name!r}. Known: {known}")
    calls = []
    ok = True
    for tool, arguments in CHAINS[name]:
        result = await client.call_tool(tool, arguments, timeout_seconds=timeout_seconds)
        step_ok = bool(result.get("ok", True)) if isinstance(result, dict) else False
        ok = ok and step_ok
        calls.append({"name": tool, "arguments": arguments, "blocked": False, "ok": step_ok, "result": result})
    return {"chain": name, "ok": ok, "calls": calls}
