"""CLI: list / call MCP tools without an LLM.

Examples::

    PYTHONPATH=agent python -m yeti_mcp list-tools
    PYTHONPATH=agent python -m yeti_mcp call-tool list_callers
    PYTHONPATH=agent python -m yeti_mcp call-tool server_config '{}'
    PYTHONPATH=agent python -m yeti_mcp dump-schemas --format openai
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from .client import McpClient, McpClientError
from .config import load_config


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yeti_mcp",
        description="YETI MCP client (no LLM): list and call footprint / hpc-slurm tools.",
    )
    p.add_argument(
        "--config",
        help="Path to mcp_servers.json (default: agent/mcp_servers.json)",
    )
    p.add_argument(
        "--root",
        help="Monorepo root for {root} expansion (default: parent of agent/)",
    )
    p.add_argument(
        "--server",
        action="append",
        dest="servers",
        help="Only connect this server (repeatable). Default: all in config.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-tools", help="Connect and print tool names")

    call = sub.add_parser("call-tool", help="Call one tool and print JSON result")
    call.add_argument("name", help="Tool name")
    call.add_argument(
        "arguments",
        nargs="?",
        default="{}",
        help='JSON object of arguments (default: "{}")',
    )
    call.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-call timeout in seconds",
    )

    dump = sub.add_parser(
        "dump-schemas",
        help="Print OpenAI or Anthropic function schemas from live list_tools",
    )
    dump.add_argument(
        "--format",
        choices=("openai", "anthropic", "raw"),
        default="openai",
        dest="fmt",
    )

    sub.add_parser("show-config", help="Print resolved server launch commands")
    return p


async def _run(args: argparse.Namespace) -> int:
    if args.cmd == "show-config":
        cfg = load_config(args.config, root=args.root)
        out = {
            "root": str(cfg.root),
            "servers": {
                name: {
                    "command": spec.command,
                    "args": spec.args,
                    "env": spec.env,
                }
                for name, spec in cfg.servers.items()
                if args.servers is None or name in args.servers
            },
        }
        print(json.dumps(out, indent=2))
        return 0

    try:
        async with McpClient(
            config_path=args.config,
            root=args.root,
            servers=args.servers,
        ) as client:
            if args.cmd == "list-tools":
                print(json.dumps(client.summarize_tools(), indent=2))
                return 0
            if args.cmd == "dump-schemas":
                if args.fmt == "openai":
                    payload: Any = client.as_openai_tools()
                elif args.fmt == "anthropic":
                    payload = client.as_anthropic_tools()
                else:
                    payload = client.tool_dicts()
                print(json.dumps(payload, indent=2))
                return 0
            if args.cmd == "call-tool":
                try:
                    arguments = json.loads(args.arguments)
                except json.JSONDecodeError as exc:
                    print(f"Invalid JSON arguments: {exc}", file=sys.stderr)
                    return 2
                if not isinstance(arguments, dict):
                    print("arguments must be a JSON object", file=sys.stderr)
                    return 2
                result = await client.call_tool(
                    args.name,
                    arguments,
                    timeout_seconds=args.timeout,
                )
                print(json.dumps(result, indent=2, default=str))
                return 0 if result.get("ok", True) is not False else 1
    except FileNotFoundError as exc:
        print(f"Config/binary missing: {exc}", file=sys.stderr)
        return 2
    except McpClientError as exc:
        print(f"Client error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Failed: {exc}", file=sys.stderr)
        return 1

    print(f"Unknown command: {args.cmd}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
