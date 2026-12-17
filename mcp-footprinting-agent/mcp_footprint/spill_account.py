"""Add a sort-bed temp-directory spill to a recorded memory figure."""

from __future__ import annotations


def accounted_peak_mem_gb(peak_mem_gb: float | None, account_kb: int) -> float | None:
    """``account_kb`` is RSS + temp-dir bytes for one spill, already in KiB.

    The recorded peak is the larger of the job RSS and that spill total.
    Later steps that already exceed the spill total stay at their own RSS.
    """
    if account_kb <= 0:
        return peak_mem_gb
    account_gb = account_kb / (1024 ** 2)
    if peak_mem_gb is None:
        return round(account_gb, 3)
    return round(max(float(peak_mem_gb), account_gb), 3)
