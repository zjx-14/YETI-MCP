"""Per-step progress and heartbeat for the agent loop.

Every tool call emits step_start and step_end. While the call is still running,
a heartbeat is emitted on a fixed interval so a long Slurm or container step is
visible without waiting for it to finish.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .trace_policy import feature_on


def _stderr(event: dict[str, Any]) -> None:
    print(json.dumps(event, default=str), file=sys.stderr, flush=True)


class StepMonitor:
    def __init__(
        self,
        *,
        heartbeat_seconds: float = 15,
        sink: Callable[[dict[str, Any]], None] | None = None,
        session_path: str | Path | None = None,
    ) -> None:
        if not feature_on("heartbeat"):
            self.heartbeat_seconds = 0.0
        elif heartbeat_seconds > 0:
            self.heartbeat_seconds = float(heartbeat_seconds)
        else:
            self.heartbeat_seconds = 15.0
        self.sink = sink or _stderr
        # A file is this conversation's resume log only when the caller names it.
        # The shared config/agent_session.json is not written.
        if session_path and feature_on("record"):
            self.session_path: Path | None = Path(session_path)
        else:
            self.session_path = None
        self.session: dict[str, Any] = {"run_dir": None, "job_id": None}
        self.events: list[dict[str, Any]] = []
        self._step = 0

    def emit(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        self.sink(event)
        self.save_session(self.session)

    def save_session(self, session: dict[str, Any]) -> None:
        if self.session_path is None:
            return
        self.session = session
        payload = {"session": session, "events": self.events}
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(payload, indent=2, default=str)
        tmp = self.session_path.with_suffix(self.session_path.suffix + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, self.session_path)

    async def run(self, tool: str, awaitable: Any) -> Any:
        self._step += 1
        step = self._step
        started = time.monotonic()
        self.emit({"event": "step_start", "step": step, "tool": tool, "ts": time.time()})
        task = asyncio.ensure_future(awaitable)
        try:
            while True:
                timeout = self.heartbeat_seconds if self.heartbeat_seconds and self.heartbeat_seconds > 0 else None
                done, _pending = await asyncio.wait({task}, timeout=timeout)
                if task in done:
                    result = task.result()
                    break
                self.emit({
                    "event": "heartbeat",
                    "step": step,
                    "tool": tool,
                    "elapsed_s": round(time.monotonic() - started, 1),
                    "ts": time.time(),
                })
        except Exception as exc:
            self.emit({
                "event": "step_end",
                "step": step,
                "tool": tool,
                "ok": False,
                "error": str(exc),
                "elapsed_s": round(time.monotonic() - started, 3),
                "ts": time.time(),
            })
            raise
        ok = not (isinstance(result, dict) and result.get("ok") is False)
        self.emit({
            "event": "step_end",
            "step": step,
            "tool": tool,
            "ok": ok,
            "elapsed_s": round(time.monotonic() - started, 3),
            "ts": time.time(),
        })
        return result
