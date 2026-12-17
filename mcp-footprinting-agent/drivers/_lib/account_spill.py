#!/usr/bin/env python3
"""Run a command and record RAM plus the peak size of its spill directory.

``sort-bed --max-mem`` keeps only part of the sort in RAM and writes the rest
under ``--tmpdir``. Those files are gone when the sort exits, so the recorded
figure is the sort's RSS plus the peak byte size of new files in that directory.
The record is one integer, KiB, written to ``--record``.
"""

from __future__ import annotations

import argparse
import os
import resource
import subprocess
import sys
import threading
from pathlib import Path


def _rss_kb(value: int) -> int:
    if sys.platform == "darwin":
        return int(value // 1024)
    return int(value)


def tree_new_bytes(root: Path, baseline: set[str]) -> int:
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if rel in baseline:
                continue
            try:
                total += os.path.getsize(full)
            except OSError:
                continue
    return total


class _Monitor:
    def __init__(self, directory: Path, interval_sec: float = 0.25) -> None:
        self.directory = directory
        self.interval_sec = interval_sec
        self.peak_bytes = 0
        self._baseline: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample(self) -> None:
        size = tree_new_bytes(self.directory, self._baseline)
        if size > self.peak_bytes:
            self.peak_bytes = size

    def __enter__(self) -> _Monitor:
        self.directory.mkdir(parents=True, exist_ok=True)
        for dirpath, _dirnames, filenames in os.walk(self.directory):
            for name in filenames:
                full = os.path.join(dirpath, name)
                self._baseline.add(os.path.relpath(full, self.directory))
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample()
            if self._stop.wait(self.interval_sec):
                break

    def __exit__(self, *exc: object) -> None:
        self._sample()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def accounted_kb(rss_kb: int, spill_bytes: int) -> int:
    """RSS plus spill when a temp directory was used, otherwise RSS alone."""
    if spill_bytes <= 0:
        return max(0, rss_kb)
    spill_kb = (int(spill_bytes) + 1023) // 1024
    return max(0, rss_kb) + spill_kb


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tmpdir", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("account_spill.py: command required after --", file=sys.stderr)
        return 2
    with _Monitor(args.tmpdir) as mon:
        proc = subprocess.run(cmd)
    rss_kb = _rss_kb(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    total = accounted_kb(rss_kb, mon.peak_bytes)
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.record.write_text(f"{total}\n", encoding="utf-8")
    print(
        f"[spill] rss_kb={rss_kb} tmpdir_bytes={mon.peak_bytes} accounted_kb={total}",
        file=sys.stderr,
    )
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
