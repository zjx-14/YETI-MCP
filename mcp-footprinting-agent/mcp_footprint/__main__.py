"""Official MCP entry. The server starts only after runtime authorization."""

from __future__ import annotations

import sys
from typing import Sequence


def _reject(errors: list[str]) -> int:
    for item in errors:
        print(f"identity=rejected {item}", file=sys.stderr)
    return 1


def run(argv: Sequence[str] | None = None) -> int:
    """Authorize this process, then start the server or the autopilot CLI.

    Failure returns 1. The server module is imported only after authorization
    succeeds, so a rejected process does not call ``server.main``.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    from .runtime_launch import authorize_process

    errors = authorize_process()
    if errors:
        return _reject(errors)
    print("identity=ok", file=sys.stderr)
    if args and args[0] == "autopilot":
        from .workflow_autopilot import cli_main

        return cli_main(args[1:])
    from .server import main as serve

    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
