"""Defaults when the user has not supplied ready-made input paths."""

from __future__ import annotations

from typing import Any

def apply_omitted_plan_defaults(
    *,
    input_mode: str | None,
    data_source: str | None,
    genome: str | None,
) -> tuple[str | None, str | None, dict[str, str]]:
    """Keep only values the caller supplied.

    An omitted genome is not hg38, and an omitted data source is not the
    benchmark template. The caller asks before either value is stored.
    ``input_mode`` is accepted so existing call sites stay stable.
    """
    del input_mode
    applied: dict[str, str] = {}
    ds = (data_source or "").strip() or None
    gm = (genome or "").strip() or None
    return ds, gm, applied
