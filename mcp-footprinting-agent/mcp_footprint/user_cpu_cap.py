"""Keep one user's concurrent Slurm CPUs near an explicit cap.

A cap of 0 disables the check. A site that wants a limit sets it in
configuration or passes it in; this module does not assume a person or a node.
Array throttles share that budget with jobs that are already running, and a
held job is released only when it still fits.
"""

from __future__ import annotations

import os
import subprocess

USER_CPU_CAP = 0


def resolve_slurm_user(user: str | None = None) -> str:
    """Explicit username, otherwise the process USER. Never guess an account."""
    chosen = str(user or os.environ.get("USER") or "").strip()
    if not chosen:
        raise RuntimeError(
            "A Slurm user query needs an explicit username or the USER environment variable."
        )
    return chosen


def should_hold(running: int, cpus: int, cap: int = USER_CPU_CAP) -> bool:
    """True when starting this job would put the user over the cap."""
    if cap <= 0 or cpus <= 0:
        return False
    return running + cpus > cap


def array_throttle(cpus: int, *, running: int, reserved: int = 0,
                   cap: int = USER_CPU_CAP) -> int:
    """How many tasks of this array may run without crossing the cap."""
    if cpus <= 0:
        return 0
    room = cap - running - reserved
    if room < cpus:
        return 0
    return room // cpus


def release_plan(running: int, jobs: list[dict], cap: int = USER_CPU_CAP) -> list[dict]:
    """Choose held jobs that still fit.

    ``jobs`` items need ``id``, ``cpus``, ``name``, and ``array``. Finemapping
    is admitted first. An array contributes only as many tasks as the remaining
    room allows (``throttle``).
    """
    def sort_key(job: dict) -> tuple:
        return (
            0 if job.get("name") == "fp_finemapping" else 1,
            -int(job["cpus"]),
            str(job["id"]),
        )

    left = max(0, cap - running)
    chosen: list[dict] = []
    for job in sorted(jobs, key=sort_key):
        cpus = int(job["cpus"])
        if cpus <= 0 or cpus > left:
            continue
        if job.get("array"):
            n = left // cpus
            if n < 1:
                continue
            chosen.append({"id": str(job["id"]), "throttle": n, "cpus": n * cpus})
            left -= n * cpus
        else:
            chosen.append({"id": str(job["id"]), "throttle": None, "cpus": cpus})
            left -= cpus
    return chosen


def _squeue(user: str) -> str:
    return subprocess.check_output(
        ["squeue", "-u", user, "-r", "-h", "-o", "%i|%A|%C|%j|%t|%r|%E"],
        text=True,
    )


def _running_cpus(user: str) -> int:
    total = 0
    for line in _squeue(user).splitlines():
        parts = line.split("|")
        if len(parts) < 5 or parts[4] != "R":
            continue
        total += int(parts[2] or 0)
    return total


def _limited_arrays(user: str) -> list[dict]:
    """Arrays with tasks waiting only because the throttle is full."""
    running: dict[str, int] = {}
    pending: dict[str, dict] = {}
    for line in _squeue(user).splitlines():
        jid, parent, cpus, name, state, reason, dep = (line.split("|", 6) + [""] * 7)[:7]
        if dep and dep not in ("(null)", "null", "None"):
            continue
        if not parent:
            continue
        if state == "R":
            running[parent] = running.get(parent, 0) + 1
        elif state == "PD" and "arraytasklimit" in reason.lower().replace("_", ""):
            pending.setdefault(parent, {
                "id": parent, "cpus": int(cpus or 0), "name": name, "running_tasks": 0,
            })
    arrays = []
    for parent, item in pending.items():
        item["running_tasks"] = running.get(parent, 0)
        arrays.append(item)
    return arrays


def _held_jobs(user: str) -> list[dict]:
    """Pending user-held jobs with no dependency, one record per array."""
    arrays: dict[str, dict] = {}
    singles: list[dict] = []
    for line in _squeue(user).splitlines():
        jid, parent, cpus, name, state, reason, dep = (line.split("|", 6) + [""] * 7)[:7]
        if state != "PD" or "held" not in reason.lower():
            continue
        if dep and dep not in ("(null)", "null", "None"):
            continue
        task_cpus = int(cpus or 0)
        if "_" in jid and parent and parent != jid:
            arrays.setdefault(parent, {
                "id": parent, "cpus": task_cpus, "name": name, "array": True,
            })
        else:
            singles.append({"id": jid, "cpus": task_cpus, "name": name, "array": False})
    return list(arrays.values()) + singles


def array_room_plan(running: int, arrays: list[dict], cap: int = USER_CPU_CAP) -> list[dict]:
    """Raise an array throttle so waiting tasks fill the remaining CPU cap.

    ``arrays`` items need ``id``, ``cpus`` (per task), and ``running_tasks``.
    """
    left = max(0, cap - running)
    plan: list[dict] = []
    for arr in sorted(arrays, key=lambda item: str(item["id"])):
        cpus = int(arr["cpus"])
        if cpus <= 0 or left < cpus:
            continue
        extra = left // cpus
        plan.append({
            "id": str(arr["id"]),
            "throttle": int(arr["running_tasks"]) + extra,
            "cpus": extra * cpus,
        })
        left -= extra * cpus
    return plan


def release_held(user: str | None = None, cap: int = USER_CPU_CAP) -> list[dict]:
    """Raise array throttles and release held jobs that fit under the cap."""
    user = resolve_slurm_user(user)
    if cap <= 0:
        return []
    running = _running_cpus(user)
    plan = array_room_plan(running, _limited_arrays(user), cap)
    for item in plan:
        subprocess.check_call([
            "scontrol", "update", f"JobId={item['id']}",
            f"ArrayTaskThrottle={item['throttle']}",
        ])
    running += sum(int(item["cpus"]) for item in plan)
    held = release_plan(running, _held_jobs(user), cap)
    for item in held:
        if item["throttle"] is not None:
            subprocess.check_call([
                "scontrol", "update", f"JobId={item['id']}",
                f"ArrayTaskThrottle={item['throttle']}",
            ])
        subprocess.check_call(["scontrol", "release", item["id"]])
    return plan + held


def main() -> None:
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "release":
        plan = release_held()
        print("released", len(plan))
        for item in plan:
            print(item["id"], item["cpus"], item["throttle"])
        return
    raise SystemExit("usage: user_cpu_cap.py release")


if __name__ == "__main__":
    main()
