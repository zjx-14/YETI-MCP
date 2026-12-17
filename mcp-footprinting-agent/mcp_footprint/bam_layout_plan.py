"""Gate synthetic / pseudo-bulk BAM layout (paired-end vs single-end).

The default is PER STAGE, because the two stages have opposite conventions
upstream — a single global default silently diverges from the benchmark on one
of them:

  pseudocutsite       -> single. Upstream utils/deaminase_pseudocutsite.py builds
                         its BAM only ever through bed_to_bam_and_index
                         (``bedtools bedtobam``); there is no paired branch to
                         opt into. Measured on the benchmark's own artifact:
                         every sampled record in pseudo_cutsite_expanded.bam
                         carries FLAG 0 (single-end). Offering "paired" here is
                         an MCP-only construct, not a benchmark option.
  scatac_pseudobulk   -> paired. Upstream does have both: fragments are BEDPE
                         (BEDPE -> bedpetobam), selected per sample by
                         ``pseudo_bulk_paired_end``, and the outputs are named
                         pseudo_bulk.paired.bam / pseudo_bulk.bam.

Note the layout is NOT inherited from the input: a deaminase BAM is always
paired, yet the pseudo-cutsite BAM synthesised from a BED is single-end. The
question is what the downstream caller/benchmark expects, not what the input is.
"""

from __future__ import annotations

from typing import Any

VALID_LAYOUTS = frozenset({"paired", "single"})

# Stage -> the layout that matches the validated pipeline. Unknown stages fall
# back to "paired", which is the scATAC/pseudo-bulk convention.
DEFAULT_BAM_LAYOUT = "paired"
DEFAULT_BAM_LAYOUT_BY_STAGE: dict[str, str] = {
    "pseudocutsite": "single",
    "scatac_pseudobulk": "paired",
}


def default_bam_layout(stage: str | None) -> str:
    """Layout to use when the caller does not choose one."""
    return DEFAULT_BAM_LAYOUT_BY_STAGE.get(str(stage or "").strip(),
                                           DEFAULT_BAM_LAYOUT)


def normalize_bam_layout(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower().replace("_", "-")
    if not v or v.startswith("{"):
        return None
    if v in ("paired", "paired-end", "pe", "pair", "true", "1", "yes"):
        return "paired"
    if v in ("single", "single-end", "se", "unpaired", "false", "0", "no"):
        return "single"
    return v if v in VALID_LAYOUTS else None


def plan_bam_layout(
    *,
    stage: str,
    bam_layout: str | None = None,
    confirm_bam_layout: bool = False,
    source_hint: str | None = None,
) -> dict[str, Any]:
    """Build a layout plan; caller submits only after ``confirm_bam_layout=True``."""
    explicit = normalize_bam_layout(bam_layout)
    stage_default = default_bam_layout(stage)
    proposed = explicit or stage_default
    choices = [
        {
            "bam_layout": "paired",
            "meaning": (
                "Paired-end pseudo-BAM (bedpetobam / BEDPE / BAMPE peaks). This is "
                "the validated convention for scatac_pseudobulk; for pseudocutsite "
                "it is an MCP-only construct the benchmark never used."
            ),
        },
        {
            "bam_layout": "single",
            "meaning": (
                "Single-end pseudo-BAM (bedtobam). This is the validated convention "
                "for pseudocutsite — upstream builds it no other way."
            ),
        },
    ]
    base: dict[str, Any] = {
        "stage": stage,
        "proposed_bam_layout": proposed,
        "bam_layout": proposed,
        "choices": choices,
        "default": stage_default,
    }
    if source_hint:
        base["source_hint"] = source_hint

    if not confirm_bam_layout:
        ask = (
            f"Confirm BAM layout for {stage}. Default is {stage_default} "
            f"(the stage's validated convention)."
        )
        if explicit and explicit != stage_default:
            ask = (
                f"Non-default {explicit} layout selected for {stage} — the validated "
                f"convention is {stage_default}. Confirm before submitting: the "
                f"synthetic BAM's read structure differs, which changes what a "
                f"cut-site caller reads."
            )
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "questions": [ask],
            "next": (
                "Re-call with bam_layout='paired'|'single' and confirm_bam_layout=True."
            ),
        }

    if explicit is None:
        explicit = stage_default
    if explicit not in VALID_LAYOUTS:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "error": f"unknown bam_layout {bam_layout!r}",
            "questions": ["Use bam_layout='paired' or 'single'."],
        }

    return {
        **base,
        "needs_confirmation": False,
        "confirmed": True,
        "bam_layout": explicit,
        "rationale": (
            f"{explicit}-end pseudo-BAM "
            + ("(this stage's validated convention)"
               if explicit == stage_default
               else f"(non-default; {stage} is validated as {stage_default})")
        ),
    }
