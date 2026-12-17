"""TF list filtering (replaces trace_tf_list_filters.inc.sh when missing).

Each non-comment line labels one TF run. For motif pipelines, that string must match the first path
component under the FIMO output root (`…/<THIS>/<MA*.x>/fimo.tsv`), including ASCII case on Linux — see
pipelines/motif_lists/tf_list.example.txt header comments and [chip_motif] / tool tf_list in config.global.toml.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def read_tf_lines(path: Path) -> list[str]:
    """Strip ``# …`` comments and blanks; retained lines must match on-disk FIMO directory names exactly."""
    raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    for line in raw:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    return out


def build_effective_tf_list(
    canonical: Path,
    dest: Path,
    *,
    run_only_tf: str | None = None,
    limit: int | None = None,
) -> Path:
    """
    Read canonical TF list, apply run_only_tf (exact match) and limit (first N), write dest.
    Returns dest.
    """
    names = read_tf_lines(canonical)
    if run_only_tf and str(run_only_tf).strip():
        ro = str(run_only_tf).strip()
        names = [x for x in names if x == ro]
        if not names:
            raise ValueError(f"TRACE_RUN_ONLY_TF={ro!r} not found in {canonical}")
    if limit is not None and int(limit) > 0:
        names = names[: int(limit)]
    if not names:
        raise ValueError(f"No TF lines after filters: {canonical}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(names) + "\n", encoding="utf-8")
    logger.info("Wrote effective TF list (%d TFs) → %s", len(names), dest)
    return dest
