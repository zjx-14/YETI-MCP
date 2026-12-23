"""Propose / gate the Tn5 cut-site shift decision for prepare_run.

Nothing in a BAM records that a +4/-5 correction was already applied. Drivers
therefore need an explicit ``pre_shifted``. scATAC proposes 4/-5 for CellRanger
fragments, and that proposal still has to be confirmed. This module turns assay
+ optional inspect_inputs findings into a plan the user must confirm before a
run is written.
"""

from __future__ import annotations

from typing import Any


def normalize_assay_token(assay: str | None) -> str:
    key = (assay or "").upper().replace(" ", "").replace("_", "").replace("-", "")
    if not key or key.startswith("{"):
        return "UNKNOWN"
    if any(m in key for m in ("PSEUDOCUTSITE", "PSEUDOCUT")):
        return "PSEUDOCUTSITE"
    if any(m in key for m in ("DEAMINASE", "ACCESS", "DDDA")):
        return "DEAMINASE"
    if "SCATAC" in key or "SINGLECELLATAC" in key:
        return "SCATAC"
    if "ATAC" in key:
        return "ATAC"
    if "DNASE" in key:
        return "DNASE"
    return "UNKNOWN"


class PreShiftUnresolved(ValueError):
    """The pre-shifted token is not one of the declared conventions."""


def normalize_pre_shifted(value: str | None) -> str | None:
    """Return ``0``, ``4/-5``, or ``4/-4``. None means the caller said nothing.

    ``true`` / ``yes`` / ``1`` / ``on`` are the historical shell spellings of
    an already-applied +4/-5 shift. An unknown token is not that shift.
    """
    if value is None:
        return None
    v = str(value).strip()
    if not v or v.startswith("{"):
        return None
    key = v.lower().replace(" ", "").replace("_", "")
    if key in ("0", "raw", "unset", "none", "false", "no", "n", "off"):
        return "0"
    if key in ("4/-5", "4,-5", "4:-5", "+4/-5", "4-5", "45", "preshift45", "1", "true", "yes", "y", "on"):
        return "4/-5"
    if key in ("4/-4", "4,-4", "4:-4", "+4/-4", "4-4", "44", "preshift44"):
        return "4/-4"
    raise PreShiftUnresolved(
        f"pre_shifted {value!r} is unresolved. 4/-5 was not assumed."
    )


def _is_fragments(aln: dict[str, Any] | None) -> bool:
    if not aln:
        return False
    fmt = str(aln.get("format") or "").lower()
    if fmt == "fragments":
        return True
    path = str(aln.get("path") or "").lower()
    return "fragment" in path or path.endswith(".tsv.gz")


def plan_cut_shift(*, assay: str | None,
                   pre_shifted: str | None = None,
                   alignment: dict[str, Any] | None = None,
                   caller: str | None = None) -> dict[str, Any]:
    """Build a cut-shift plan for the agent/user to confirm.

    Returns ``needs_confirmation``, ``proposed_pre_shifted``, ``effective_action``,
    ``rationale``, ``choices``, ``questions``.
    """
    norm = normalize_assay_token(assay)
    try:
        explicit = normalize_pre_shifted(pre_shifted)
    except PreShiftUnresolved as exc:
        return {
            "needs_confirmation": True,
            "confirmed": False,
            "proposed_pre_shifted": None,
            "effective_action": "unresolved",
            "pre_shifted_status": "unresolved",
            "assay_norm": norm,
            "rationale": str(exc),
            "choices": [],
            "questions": ["Pass pre_shifted as 0, 4/-5, or 4/-4."],
            "caller": caller,
            "error": "pre_shifted_unresolved",
        }
    aln = alignment or {}
    try:
        observed_pre = normalize_pre_shifted(aln.get("pre_shifted"))
    except PreShiftUnresolved:
        observed_pre = None
    fragments = _is_fragments(aln)
    tn5_like = bool((aln.get("insert_size") or {}).get("tn5_like"))

    choices = [
        {"pre_shifted": "0",
         "meaning": "raw BAM — drivers apply the full +4/−5 Tn5 correction"},
        {"pre_shifted": "4/-5",
         "meaning": "already at standard ATAC / CellRanger fragment coordinates; do not shift again"},
        {"pre_shifted": "4/-4",
         "meaning": "arrived at scPrinter +4/−4; drivers walk minus strand −1 to +4/−5"},
    ]
    questions = [
        "Were these reads already Tn5-shifted upstream "
        "(deeptools alignmentSieve --ATACshift, ArchR/CellRanger fragments, …)?",
        "If this is a CellRanger possorted BAM (not fragments.tsv.gz), it is NOT "
        "shifted — use pre_shifted='0'.",
    ]

    if norm == "PSEUDOCUTSITE":
        return {
            "needs_confirmation": False,
            "proposed_pre_shifted": "0",
            "effective_action": "none",
            "assay_norm": norm,
            "rationale": "pseudo-cutsite coordinates ARE the signal; no Tn5 shift applies.",
            "choices": [],
            "questions": [],
            "confirmed": True,
            "caller": caller,
        }
    if norm == "DNASE":
        return {
            "needs_confirmation": False,
            "proposed_pre_shifted": "0",
            "effective_action": "none",
            "assay_norm": norm,
            "rationale": (
                "DNase: the 5′ aligned base is already the cut site. "
                "Drivers do not apply the ATAC +4/−5 Tn5 correction "
                "(effective_action=none)."
            ),
            "choices": [],
            "questions": [],
            "confirmed": True,
            "caller": caller,
        }

    if fragments or observed_pre == "4/-5":
        proposed = "4/-5"
        action = "skip_shift"
        rationale = (
            "Input looks like a fragments file (or inspect marked pre_shifted=4/-5). "
            "Coordinates already carry +4/−5 — proposing pre_shifted='4/-5'."
        )
    elif norm == "SCATAC":
        proposed = "4/-5"
        action = "assume_pre_shifted"
        rationale = (
            "scATAC default matches CellRanger fragment convention (already +4/−5). "
            "If this is a raw CellRanger possorted BAM, you MUST pass pre_shifted='0' "
            "or the cut sites will be shifted twice."
        )
    elif norm in ("ATAC", "DEAMINASE"):
        proposed = "0"
        action = "apply_shift"
        rationale = (
            f"{norm}: treating the BAM as raw Tn5 unless you declare otherwise — "
            "drivers will apply +4/−5. Pass pre_shifted='4/-5' if an upstream tool "
            "already did."
        )
    else:
        return {
            "needs_confirmation": True,
            "proposed_pre_shifted": explicit or "0",
            "effective_action": "unknown_assay",
            "assay_norm": norm,
            "rationale": (
                "Assay not recognised as Tn5/DNase/pseudo-cutsite; refusing to guess. "
                "Set assay= and pre_shifted= explicitly."
            ),
            "choices": choices,
            "questions": questions + ["What assay is this library?"],
            "confirmed": False,
            "caller": caller,
            "tn5_like_observed": tn5_like or None,
            "how_to_confirm": (
                "Re-call prepare_run with assay=… and either pre_shifted='…' or "
                "confirm_shift=True."
            ),
        }

    if explicit is not None:
        if explicit == "0":
            action = "apply_shift"
        elif explicit == "4/-5":
            action = "skip_shift"
        elif explicit == "4/-4":
            action = "adjust_44_to_45"
        else:
            action = "custom"
        return {
            "needs_confirmation": False,
            "proposed_pre_shifted": explicit,
            "effective_action": action,
            "assay_norm": norm,
            "rationale": f"Using explicit pre_shifted={explicit!r}. {rationale}",
            "choices": choices,
            "questions": [],
            "confirmed": True,
            "caller": caller,
            "tn5_like_observed": tn5_like or None,
            "fragments_detected": fragments,
        }

    return {
        "needs_confirmation": True,
        "proposed_pre_shifted": proposed,
        "effective_action": action,
        "assay_norm": norm,
        "rationale": rationale,
        "choices": choices,
        "questions": questions,
        "confirmed": False,
        "caller": caller,
        "tn5_like_observed": tn5_like or None,
        "fragments_detected": fragments,
        "how_to_confirm": (
            "Re-call prepare_run with either pre_shifted='…' (preferred) or "
            f"confirm_shift=True to accept the proposal pre_shifted={proposed!r}."
        ),
    }
