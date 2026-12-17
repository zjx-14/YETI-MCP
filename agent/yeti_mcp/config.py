"""Load MCP server launch configs aligned with `.cursor/mcp.json`."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


def default_repo_root() -> Path:
    """Monorepo root: parent of `agent/`."""
    return Path(__file__).resolve().parents[2]


def default_config_path() -> Path:
    return Path(__file__).resolve().parents[1] / "mcp_servers.json"


@dataclass(frozen=True)
class ServerSpec:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    def to_stdio_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        merged = dict(base or os.environ)
        merged.update(self.env)
        return merged


@dataclass(frozen=True)
class ClientConfig:
    root: Path
    servers: dict[str, ServerSpec]

    def server_names(self) -> list[str]:
        return list(self.servers.keys())


def _expand(value: str, root: Path) -> str:
    root_s = str(root)
    return (
        value.replace("{root}", root_s)
        .replace("${workspaceFolder}", root_s)
        .replace("$workspaceFolder", root_s)
    )


def load_config(
    path: str | Path | None = None,
    *,
    root: str | Path | None = None,
) -> ClientConfig:
    """Load `mcp_servers.json` and expand `{root}` / `${workspaceFolder}`."""
    config_path = Path(path) if path else default_config_path()
    repo_root = Path(root) if root else default_repo_root()
    raw: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8"))

    if "root" in raw and raw["root"]:
        repo_root = Path(_expand(str(raw["root"]), repo_root)).resolve()

    servers_raw = raw.get("servers") or raw.get("mcpServers") or {}
    if not isinstance(servers_raw, dict) or not servers_raw:
        raise ValueError(f"No servers defined in {config_path}")

    servers: dict[str, ServerSpec] = {}
    for name, spec in servers_raw.items():
        if not isinstance(spec, dict):
            raise ValueError(f"Server {name!r} must be an object")
        command = spec.get("command")
        if not command:
            raise ValueError(f"Server {name!r} missing command")
        args = [_expand(str(a), repo_root) for a in (spec.get("args") or [])]
        env = {
            str(k): _expand(str(v), repo_root)
            for k, v in (spec.get("env") or {}).items()
        }
        servers[name] = ServerSpec(
            name=name,
            command=_expand(str(command), repo_root),
            args=args,
            env=env,
        )

    return ClientConfig(root=repo_root.resolve(), servers=servers)
