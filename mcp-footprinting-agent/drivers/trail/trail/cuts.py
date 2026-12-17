"""Assay-aware cut/insertion extraction.

The single most consequential choice a footprint caller makes is where it thinks
the enzyme acted. The three assays differ fundamentally, and a coordinate shift
alone does NOT make a DNase method correct on ATAC — it only makes the positions
agree. The bias model has to change too (see bias.py).

  DNase-seq   DNase I nicks; the 5'-most aligned base IS the cut.
  ATAC/scATAC Tn5 inserts a dimer with a 9bp stagger; the insertion sites are
              reference_start+4 and reference_end-5.
  deaminase   Tn5-tagmented, so the read ENDS behave as ATAC. The C->T edits —
              the signal the assay actually measures — are a separate channel
              this module does not read. To score edits, convert first with the
              pseudocutsite stage and pass assay="pseudo-cutsite".
  pseudo-cutsite
              Each record IS the signal (an edit site, or any pre-extracted
              cut). No offset, and no Tn5 bias model applies.
"""

from __future__ import annotations

from collections import defaultdict

import numpy as np

# (plus, minus) offsets applied to the strand-specific 5'-most ALIGNED base.
# reference_end is exclusive, so -4 here IS the "+4/-5" convention: the minus
# insertion lands on reference_end-5.
_OFFSETS = {"DNASE": (0, 0), "ATAC": (4, -4), "SCATAC": (4, -4), "DEAMINASE": (4, -4),
            "PRESHIFTED": (0, 0), "PSEUDOCUTSITE": (0, 0)}


def normalize_assay(assay: str | None) -> str:
    key = (assay or "").upper().replace(" ", "").replace("-", "").replace("_", "")
    if not key or key.startswith("{"):
        return "UNRESOLVED"
    if "PRESHIFT" in key:
        return "PRESHIFTED"
    # Must precede the DEAMINASE test: "deaminase pseudo-cutsite" is a real
    # spelling, and matching DEAMINASE first would apply the +4/-5 Tn5 offset to
    # coordinates that are already the signal.
    if "PSEUDOCUT" in key:
        return "PSEUDOCUTSITE"
    if any(m in key for m in ("DEAMINASE", "ACCESS", "DDDA")):
        return "DEAMINASE"
    if "SCATAC" in key or "SINGLECELLATAC" in key:
        return "SCATAC"
    if "ATAC" in key:
        return "ATAC"
    if "DNASE" in key:
        return "DNASE"
    return "UNRESOLVED"


def cut_offsets(assay: str | None) -> tuple[int, int]:
    norm = normalize_assay(assay)
    if norm not in _OFFSETS:
        raise ValueError(f"assay {assay!r} is unresolved. DNASE was not assumed.")
    return _OFFSETS[norm]


def cut_position(read, offsets: tuple[int, int]) -> int:
    plus, minus = offsets
    if read.is_reverse:
        return (read.reference_end or 0) - 1 + minus
    return read.reference_start + plus


def cut_counts(bam, chrom: str, start: int, end: int, *, assay: str,
               mapq: int = 1, pad: int = 0) -> np.ndarray:
    """Per-base cut counts over [start, end). Strand-collapsed.

    `pad` widens the fetch so a read whose raw 5' end sits just outside the
    window still contributes once the assay shift moves its cut inside.
    """
    offsets = cut_offsets(assay)
    width = end - start
    counts = np.zeros(width, dtype=np.float64)
    slack = pad or max(abs(offsets[0]), abs(offsets[1]))
    try:
        reads = bam.fetch(chrom, max(0, start - slack), end + slack)
    except (ValueError, KeyError):
        return counts
    for read in reads:
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        idx = cut_position(read, offsets) - start
        if 0 <= idx < width:
            counts[idx] += 1.0
    return counts


def cut_positions_by_chrom(bam, *, assay: str, mapq: int = 1,
                           chroms: list[str] | None = None) -> dict[str, np.ndarray]:
    """All cut positions per chromosome — used to fit the bias model."""
    offsets = cut_offsets(assay)
    out: dict[str, list[int]] = defaultdict(list)
    for read in bam.fetch(until_eof=True):
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        ref = read.reference_name
        if chroms and ref not in chroms:
            continue
        out[ref].append(cut_position(read, offsets))
    return {c: np.asarray(sorted(v), dtype=np.int64) for c, v in out.items()}
