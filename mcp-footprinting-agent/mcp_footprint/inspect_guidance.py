"""Turn inspect_inputs issues into user-facing repair or ask guidance."""

from __future__ import annotations

from typing import Any


def inspect_issue_guidance(issues: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Inform the user, then name a repair tool or ask about a contig mismatch.

    Sorting and peak calling stay unrun until the user is told and confirms.
    A contig mismatch is explained and asked. It is not rewritten here.
    """
    rows = [row for row in (issues or []) if isinstance(row, dict)]
    asks: list[str] = []
    next_steps: list[dict[str, str]] = []
    needs_input: list[str] = []
    needs_confirmation = False

    sort_hit = any(str(row.get("field") or "") == "sort_order" for row in rows)
    zero_peaks = any(
        str(row.get("field") or "") == "peaks"
        and "zero" in str(row.get("message") or "").lower()
        for row in rows
    )
    contig_hit = any(
        str(row.get("field") or "") in {"chromosome_compatibility", "reference"}
        or "contig" in str(row.get("message") or "").lower()
        for row in rows
    )

    if sort_hit:
        needs_confirmation = True
        asks.append(
            "The alignment is not coordinate-sorted. Tell the user, then sort it "
            "with prepare_inputs or samtools sort after they agree."
        )
        next_steps.append({
            "tool": "prepare_run",
            "reason": "prepare_inputs can coordinate-sort the alignment after the user is told",
        })
    if zero_peaks:
        needs_confirmation = True
        asks.append(
            "The peak file parsed to zero usable intervals. Tell the user, then "
            "re-call peaks with plan_peaks_source and run_peak_calling after they agree."
        )
        next_steps.append({
            "tool": "plan_peaks_source / run_peak_calling",
            "reason": "zero peaks can be replaced by calling peaks again after the user is told",
        })
        needs_input.append("peaks")
    if contig_hit:
        needs_confirmation = True
        asks.append(
            "Peak or FASTA contigs do not match the alignment. Explain the mismatch "
            "and ask the user to confirm and change the peaks, FASTA, or alignment."
        )
        needs_input.extend(["bam", "peaks", "reference"])

    ask = " ".join(asks)
    return {
        "needs_confirmation": needs_confirmation,
        "needs_input": list(dict.fromkeys(needs_input)),
        "ask": ask,
        "next_steps": next_steps,
        "inform_user": bool(asks),
    }
