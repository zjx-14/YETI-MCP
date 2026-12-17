"""Assay-aware cut-site normalization for the Python drivers.

Python counterpart of ``_lib/assay.sh`` — read that file for why the correction
exists and how the three parameterizations relate. Keep the two in sync.

Summary: DNase I nicks the DNA so the 5'-most aligned base is the cut site,
while Tn5 (ATAC-seq, scATAC, and the tagmented deaminase/ACCESS libraries)
inserts its two adapters 9 bp apart. We target the standard +4/-5 insertion
coordinates: reference_start + 4 and reference_end - 5. Because reference_end is
exclusive, the minus offset below reads -4 relative to the 5'-most aligned base
(reference_end - 1) while the convention is still +4/-5 — do not "fix" it to -5.

NOT +4/-4: PRINT/scPrinter converts +4/-5 to +4/-4 internally, which is its own
business and must not be duplicated here.
"""

from __future__ import annotations

# assay -> (plus_offset, minus_offset) applied to the strand-specific 5'-most
# ALIGNED BASE, 0-based:
#     plus  cut = read.reference_start + plus_offset
#     minus cut = (read.reference_end - 1) + minus_offset
# (4, -4) here IS the +4/-5 convention; see the module docstring.
_TN5_OFFSETS = (4, -4)
_DNASE_OFFSETS = (0, 0)

_DEAMINASE_MARKERS = ("DEAMINASE", "ACCESS", "DDDA")
# A record whose coordinate IS ALREADY the signal position (a deaminase edit
# rewritten as a synthetic cut). Nothing left to correct — shifting it by 4 bp
# would move the signal off the base that was measured.
_PSEUDO_MARKERS = ("PSEUDOCUTSITE", "PSEUDOCUT")
# Emitted by assay.sh's assay_resolve when the caller passed --pre-shifted.
# PRESHIFT45: already at our +4/-5 target, nothing to do. PRESHIFT44: arrived at
# scPrinter's internal convention, one base past the target on the minus strand.
_PRESHIFT_45_OFFSETS = (0, 0)
_PRESHIFT_44_OFFSETS = (0, -1)


def normalize_assay(assay: str | None) -> str:
    """Map any assay spelling to ``DNASE`` | ``ATAC`` | ``SCATAC`` |
    ``DEAMINASE`` | ``PSEUDOCUTSITE`` | ``PRESHIFT45`` | ``PRESHIFT44``.

    Accepts the registry tokens (DNase, ATAC, scATAC, deaminase) and the
    registry labels (DNase-seq, ATAC-seq). An empty value, an unsubstituted
    ``{assay}`` placeholder, or an unknown token is ``UNRESOLVED``. It is not
    DNase.
    """
    key = (assay or "").upper().replace(" ", "").replace("_", "").replace("-", "")
    if not key or key.startswith("{"):
        return "UNRESOLVED"
    if "PRESHIFT45" in key:
        return "PRESHIFT45"
    if "PRESHIFT44" in key or "PRESHIFTED" in key:
        return "PRESHIFT44"
    # Tested first: some spellings ("deaminase pseudo-cutsite") match both lists.
    if any(m in key for m in _PSEUDO_MARKERS):
        return "PSEUDOCUTSITE"
    # "ACCESS-ATAC" contains "ATAC", so deaminase has to be tested before ATAC.
    if any(m in key for m in _DEAMINASE_MARKERS):
        return "DEAMINASE"
    # scATAC is distinguished only so resolve_assay() can default it to the
    # CellRanger convention; it is Tn5 and shifts exactly like ATAC.
    if "SCATAC" in key or "SINGLECELLATAC" in key:
        return "SCATAC"
    if "ATAC" in key:
        return "ATAC"
    if "DNASE" in key:
        return "DNASE"
    return "UNRESOLVED"


class AssayUnresolved(ValueError):
    """The assay token is empty or not a known alias."""


def require_assay(assay: str | None) -> str:
    """Return the canonical token, or raise when it is unresolved."""
    norm = normalize_assay(assay)
    if norm == "UNRESOLVED":
        raise AssayUnresolved(
            f"assay {assay!r} is unresolved. DNASE was not assumed."
        )
    return norm


def is_tn5(assay: str | None) -> bool:
    """True when the library was Tn5-tagmented and needs the stagger correction."""
    return require_assay(assay) in ("ATAC", "SCATAC", "DEAMINASE")


def cut_offsets(assay: str | None) -> tuple[int, int]:
    """``(plus, minus)`` offsets on the 5'-most aligned base for *assay*."""
    norm = require_assay(assay)
    if norm in ("ATAC", "SCATAC", "DEAMINASE"):
        return _TN5_OFFSETS
    if norm == "PRESHIFT45":
        return _PRESHIFT_45_OFFSETS
    if norm == "PRESHIFT44":
        return _PRESHIFT_44_OFFSETS
    if norm in ("DNASE", "PSEUDOCUTSITE"):
        return _DNASE_OFFSETS
    raise AssayUnresolved(f"assay {assay!r} is unresolved. DNASE was not assumed.")


def cut_position(read, offsets: tuple[int, int]) -> int:
    """0-based cut/insertion site of *read* under the given *offsets*.

    ``read`` is a ``pysam.AlignedSegment``. Pass ``offsets`` from
    :func:`cut_offsets` once per run rather than re-deriving it per read.
    """
    plus, minus = offsets
    if read.is_reverse:
        return (read.reference_end or 0) - 1 + minus
    return read.reference_start + plus


def describe(assay: str | None, designed_for: str = "") -> str:
    """One-line log record of the correction in force."""
    norm = require_assay(assay)
    tail = f" (this caller assumes {designed_for})" if designed_for else ""
    if is_tn5(assay):
        return f"assay={norm} (Tn5): applying the +4/-5 insertion-site correction{tail}"
    if norm == "PRESHIFT45":
        return f"assay={norm}: reads already at +4/-5 (our target), nothing to do{tail}"
    if norm == "PRESHIFT44":
        return (f"assay={norm}: reads arrived at scPrinter's +4/-4; walking the "
                f"minus strand back -1 to +4/-5{tail}")
    if norm == "PSEUDOCUTSITE":
        return f"assay={norm}: the record coordinate is already the signal, no shift{tail}"
    return f"assay={norm}: 5' aligned base is the cut site, no shift{tail}"
