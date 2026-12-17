"""Gate k-mer bias correction for ACCESS-ATAC (pipeline: skip unless naked BAM)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

BIAS_SOURCE_SKIP = "skip"
BIAS_SOURCE_NAKED = "naked"
VALID_BIAS_SOURCES = frozenset({BIAS_SOURCE_SKIP, BIAS_SOURCE_NAKED})


def normalize_bias_source(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower().replace("_", "-")
    if not v or v.startswith("{"):
        return None
    if v in ("skip", "none", "no", "off", "skip-bias", "skip-bias-correction"):
        return BIAS_SOURCE_SKIP
    if v in ("naked", "supply", "provide", "naked-bam", "bias"):
        return BIAS_SOURCE_NAKED
    return v if v in VALID_BIAS_SOURCES else None


def assess_naked_control(
    *,
    sample_id: str = "",
    control_id: str = "",
    sample_bam: str = "",
    naked_bam: str = "",
    sample_genome: str = "",
    control_genome: str = "",
) -> list[str]:
    """Check an explicit naked-DNA pair. Missing fields are not filled in."""
    errors: list[str] = []
    sample_id = sample_id.strip()
    control_id = control_id.strip()
    sample_bam = sample_bam.strip()
    naked_bam = naked_bam.strip()
    sample_genome = sample_genome.strip()
    control_genome = control_genome.strip()
    if sample_id and control_id and sample_id == control_id:
        errors.append(
            f"naked control identity {control_id!r} is the same as the sample. "
            "A control library was not invented."
        )
    if sample_bam and naked_bam and sample_bam == naked_bam:
        errors.append(
            f"naked BAM {naked_bam} is the sample BAM. The sample was not reused as its control."
        )
    if sample_genome and control_genome and sample_genome != control_genome:
        errors.append(
            f"naked control genome {control_genome} does not match sample genome {sample_genome}. "
            "The sample genome was not substituted."
        )
    if naked_bam:
        path = Path(naked_bam)
        if path.is_file() and path.stat().st_size == 0:
            errors.append(f"naked BAM {naked_bam} is empty.")
    return errors


def access_bias_gate_applies(*, caller: str | None) -> bool:
    name = (caller or "").strip().casefold().replace("_", "-")
    return name in ("access-atac", "accessatac")


def plan_access_bias(
    *,
    stage: str,
    caller: str | None = None,
    naked_bam: str | None = None,
    bias_source: str | None = None,
    confirm_bias_strategy: bool = False,
    sample_id: str = "",
    control_id: str = "",
    sample_bam: str = "",
    sample_genome: str = "",
    control_genome: str = "",
) -> dict[str, Any]:
    """Ask whether enzyme-matched naked DNA BAM is available; default skip (benchmark deaminase)."""
    choices = [
        {
            "bias_source": BIAS_SOURCE_SKIP,
            "meaning": (
                "Skip k-mer bias correction (access_atac_benchmark default for deaminase: "
                "footprint uses access.raw + atac.raw). Do not use a uniform k-mer table."
            ),
        },
        {
            "bias_source": BIAS_SOURCE_NAKED,
            "meaning": (
                "Run bias correction from a user-supplied enzyme-matched naked DNA BAM "
                "(DNase/ATAC negative controls — not deaminase FOODIE data)."
            ),
        },
    ]
    base: dict[str, Any] = {
        "stage": stage,
        "caller": caller,
        "choices": choices,
        "benchmark_note": (
            "K562_deaminase / GM12878_deaminase units use skip_bias_correction=true in "
            "config.global.toml. Only enable naked bias when the user explicitly provides "
            "a matched naked BAM."
        ),
    }

    explicit = normalize_bias_source(bias_source)
    nb = (naked_bam or "").strip()
    if nb and not nb.startswith("{"):
        if not confirm_bias_strategy:
            return {
                **base,
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_bias_source": BIAS_SOURCE_NAKED,
                "naked_bam": nb,
                "questions": [
                    "Confirm bias_source=naked with this naked BAM path, or bias_source=skip "
                    "to match the deaminase benchmark (skip bias correction)."
                ],
                "next": (
                    "Show bias_plan to the user, then re-call with confirm_bias_strategy=True "
                    "and bias_source='naked' + naked_bam=..., or bias_source='skip'."
                ),
            }
        errors = assess_naked_control(
            sample_id=sample_id,
            control_id=control_id,
            sample_bam=sample_bam,
            naked_bam=nb,
            sample_genome=sample_genome,
            control_genome=control_genome,
        )
        if errors:
            return {
                **base,
                "needs_confirmation": True,
                "confirmed": False,
                "bias_source": BIAS_SOURCE_NAKED,
                "naked_bam": nb,
                "error": " ".join(errors),
            }
        return {
            **base,
            "needs_confirmation": False,
            "confirmed": True,
            "bias_source": BIAS_SOURCE_NAKED,
            "naked_bam": nb,
            "skip_bias_correction": False,
            "rationale": "User-supplied naked BAM for k-mer bias correction.",
        }

    if not confirm_bias_strategy:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "proposed_bias_source": BIAS_SOURCE_SKIP,
            "questions": [
                "No naked DNA BAM was given. Deaminase ACCESS-ATAC benchmark skips k-mer "
                "bias correction unless you supply an enzyme-matched naked BAM. "
                "Confirm skip, or provide naked_bam= and bias_source=naked."
            ],
            "next": (
                "Re-call with confirm_bias_strategy=True and bias_source='skip' (default), "
                "or bias_source='naked' + naked_bam=/path/to/naked.bam."
            ),
        }

    if explicit is None:
        explicit = BIAS_SOURCE_SKIP

    if explicit not in VALID_BIAS_SOURCES:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "error": f"unknown bias_source {bias_source!r}",
        }

    if explicit == BIAS_SOURCE_NAKED:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "bias_source": BIAS_SOURCE_NAKED,
            "error": "bias_source=naked requires naked_bam=/path",
            "questions": ["Provide naked_bam= on the execution host."],
            "next": "Re-call with naked_bam= set and confirm_bias_strategy=True.",
        }

    return {
        **base,
        "needs_confirmation": False,
        "confirmed": True,
        "bias_source": BIAS_SOURCE_SKIP,
        "skip_bias_correction": True,
        "rationale": "Skip k-mer bias (pipeline deaminase default).",
    }
