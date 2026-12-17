"""Record one local job's exit code and the peak RSS of its process tree.

Uploaded next to ``job.sh`` and run with ``python3``. No package imports.
"""

from __future__ import annotations

import os
import resource
import subprocess
import sys
import time


def _rss_kb(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
    except (OSError, IndexError, ValueError):
        return 0
    return pages * (os.sysconf("SC_PAGE_SIZE") // 1024)


def _descendants(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return [root]
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
                text = handle.read()
        except OSError:
            continue
        cut = text.rfind(")")
        if cut < 0:
            continue
        fields = text[cut + 2:].split()
        if not fields:
            continue
        children.setdefault(int(fields[0]), []).append(pid)
    seen = {root}
    stack = [root]
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return list(seen)


def tree_rss_kb(root: int) -> int:
    """Sum of current RSS for this pid and its descendants. 0 without /proc."""
    if not os.path.isdir("/proc"):
        return 0
    return sum(_rss_kb(pid) for pid in _descendants(root))


def main(argv: list[str]) -> int:
    script, log_path, rc_path, rss_path = argv[1:5]
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(["bash", script], stdout=log, stderr=subprocess.STDOUT)
    while proc.poll() is None:
        time.sleep(0.5)
    code = proc.wait()
    # The exit code has to land even if a later RSS sample is slow or killed.
    with open(rc_path, "w", encoding="ascii") as handle:
        handle.write(f"{code}\n")
    peak = 0
    try:
        peak = tree_rss_kb(proc.pid)
    except Exception:
        peak = 0
    if peak <= 0:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        rss = int(usage.ru_maxrss)
        if sys.platform == "darwin":
            rss //= 1024
        peak = max(peak, rss)
    with open(rss_path, "w", encoding="ascii") as handle:
        handle.write(f"{peak}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
