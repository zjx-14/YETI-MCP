"""Choose Slurm CPUs, memory, and command threads for one job.

The task supplies how many threads it can run and how much memory that work
needs. The machine supplies memory per CPU. The request uses every thread the
task can fill. When one thread needs more than the machine's per-CPU share,
extra CPUs are added and left idle so memory per CPU stays within that share.
"""

from __future__ import annotations

import math

# Measured SuSiE peak on the GSE244618 loci, GiB for one single-threaded fit.
FINEMAP_LOCUS_GIB = 6.2


def gib_per_cpu(node_mem_mb: int, node_cpus: int) -> float | None:
    """Memory per CPU from a Slurm node. None when the node size is unknown."""
    if node_mem_mb <= 0 or node_cpus <= 0:
        return None
    return (node_mem_mb / 1024) / node_cpus


def read_host_gib_per_cpu() -> float | None:
    """MemTotal / present CPUs. None off Linux."""
    try:
        mem_kib = None
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_kib = float(line.split()[1])
                    break
        present = open("/sys/devices/system/cpu/present", encoding="utf-8").read().strip()
        n_cpu = 0
        for part in present.split(","):
            if not part:
                continue
            if "-" in part:
                start, end = part.split("-", 1)
                n_cpu += int(end) - int(start) + 1
            else:
                n_cpu += 1
        if mem_kib and n_cpu:
            return (mem_kib / 1024 / 1024) / n_cpu
    except OSError:
        return None
    return None


def fit_cpu_request(
    mem_gb: float,
    threads: int,
    machine_gb_per_cpu: float | None = None,
    cpu_cap: int = 0,
) -> tuple[int, int, int]:
    """Return ``(cpus, mem_gb, command_threads)``.

    ``threads`` is the parallelism the task can use. ``mem_gb`` is the memory
    that work needs. ``command_threads`` is what the program should be told,
    which stays at ``threads`` when extra CPUs are only there for memory.
    """
    work = max(1, int(threads))
    mem = max(1, int(math.ceil(mem_gb)))
    if machine_gb_per_cpu and machine_gb_per_cpu > 0 and (mem / work) > machine_gb_per_cpu:
        cores_each = math.ceil((mem / work) / machine_gb_per_cpu)
        cpus = work * cores_each
    else:
        cpus = work
    if cpu_cap > 0 and cpus > cpu_cap:
        cpus = cpu_cap
        work = min(work, cpus)
    return cpus, mem, work
