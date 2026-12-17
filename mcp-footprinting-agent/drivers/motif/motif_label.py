"""Map BINDetect JASPAR motif labels to canonical TF symbols."""

from __future__ import annotations

import re
from pathlib import Path


def build_canonical_tf_map(tf_list: list[str]) -> dict[str, str]:
    return {tf.upper(): tf for tf in tf_list}


def build_motif_accession_to_tf(fimo_root: Path, tf_list: list[str] | None = None) -> dict[str, str]:
    canon = build_canonical_tf_map(tf_list or [])
    acc_to_tf: dict[str, str] = {}
    if not fimo_root.is_dir():
        return acc_to_tf
    for tf_dir in sorted(fimo_root.iterdir()):
        if not tf_dir.is_dir():
            continue
        tf_name = canon.get(tf_dir.name.upper(), tf_dir.name)
        acc_to_tf[tf_dir.name.upper()] = tf_name
        for ma_dir in tf_dir.iterdir():
            if ma_dir.is_dir() and ma_dir.name.upper().startswith("MA"):
                acc_to_tf[ma_dir.name.upper()] = tf_name
    return acc_to_tf


def motif_label_to_tf(label: str, canon: dict[str, str], acc_to_tf: dict[str, str]) -> str | None:
    raw = str(label or "").strip()
    if not raw:
        return None
    if raw.upper() in canon:
        return canon[raw.upper()]
    m = re.match(r"^([A-Za-z0-9]+)_MA", raw)
    if m:
        gene = m.group(1)
        if gene.upper() in canon:
            return canon[gene.upper()]
    if "_MA" in raw.upper():
        acc = raw.split("_", 1)[1].upper()
        if acc in acc_to_tf:
            return acc_to_tf[acc]
    if raw.upper() in acc_to_tf:
        return acc_to_tf[raw.upper()]
    return None
