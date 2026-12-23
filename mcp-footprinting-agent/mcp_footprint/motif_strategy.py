"""Motif-agnostic vs motif-informed — Q-table fields and registry grouping for recommendations."""

from __future__ import annotations

from typing import Any

MOTIF_STRATEGY_CHOICES = ("motif-agnostic", "motif-informed", "any")

_STRATEGY_LABELS: dict[str, dict[str, str]] = {
    "motif-agnostic": {
        "label_zh": "Motif-agnostic — footprint signal without motif-specific models at call time",
        "label_en": "Motif-agnostic — footprint signal without motif-specific models at call time",
        "explanation_zh": "Calling does not use a known motif or PWM. Examples: RGT-HINT, Wellington, DNase2TF, Footprint-tools, ChromBPNet, scPrinter.",
        "explanation_en": "Calling does not use a known motif or PWM. Examples: RGT-HINT, Wellington, DNase2TF, Footprint-tools, ChromBPNet, scPrinter.",
        "judgment_zh": "Choose this when the question is where the signal is. Before evaluate, the usual path is FIMO plus motif annotation, not the caller's own motif labels.",
        "examples": "RGT-HINT, Wellington, DNase2TF, Footprint-tools, ChromBPNet, scPrinter, …",
        "downstream_motif": "Before evaluate, the usual path is FIMO intersected with motif annotation (the motif stage).",
    },
    "motif-informed": {
        "label_zh": "Motif-informed — caller uses motif databases during footprint detection",
        "label_en": "Motif-informed — caller uses motif databases during footprint detection",
        "explanation_zh": "The caller uses a motif or PWM while detecting footprints. Examples: TOBIAS, PIQ, CENTIPEDE, msCentipede, BinDNase, MILLIPEDE.",
        "explanation_en": "The caller uses a motif or PWM while detecting footprints. Examples: TOBIAS, PIQ, CENTIPEDE, msCentipede, BinDNase, MILLIPEDE.",
        "judgment_zh": "Choose this when the question is whether a motif is occupied. Before evaluate, use motif_import and keep the caller's column-4 labels. Do not run FIMO again.",
        "examples": "TOBIAS, PIQ, CENTIPEDE, msCentipede, BinDNase, MILLIPEDE, …",
        "downstream_motif": "Before evaluate, use motif_import (keep the caller's column-4 labels; do not run FIMO again).",
    },
    "any": {
        "label_zh": "Undecided — show separate ranked lists for both method categories",
        "label_en": "Undecided — show separate ranked lists for both method categories",
        "explanation_zh": "Keep both method categories. Ranks stay inside each category and are not merged into one list.",
        "explanation_en": "Keep both method categories. Ranks stay inside each category and are not merged into one list.",
        "judgment_zh": "Choose this when the biological question is not yet signal location versus motif occupancy. Read suggested_caller in each group. Do not write the two leaders as rank 1 and rank 2 of one list.",
        "examples": "",
        "downstream_motif": "",
    },
}


def prompt_motif_strategy() -> dict[str, Any]:
    """Narrow by motif-agnostic vs motif-informed after recommend_caller."""
    return {
        "ok": True,
        "must_ask_before_recommend": False,
        "question_zh": "Which method category do you need — motif-agnostic or motif-informed?",
        "question_en": "Which method category do you need — motif-agnostic or motif-informed?",
        "options": [
            {"id": key, **_STRATEGY_LABELS[key]}
            for key in ("motif-agnostic", "motif-informed", "any")
        ],
        "q_table_field": "motif_strategy",
        "allowed_values": list(MOTIF_STRATEGY_CHOICES),
        "default_if_unclear": None,
        "present": (
            "Show question_en and every option's label_en, explanation_zh, and judgment_zh. The text is English. Do not omit the judgment and do not pre-select an option."
        ),
        "judgment_zh": (
            "This is the method category. It is not a motif family, not one caller, not the Q3 motif-annotation scope, and not the Q10b evaluate metric. "
            "There is no default category. When the user has not named a category, show both ranked lists first. Pass strategy to recommend_caller only when narrowing. "
            "Deaminase cut-site callers, including Footprint-tools, use the expanded pseudo-cutsite BAM. ACCESS-ATAC reads the original deaminase BAM."
        ),
        "next_zh": (
            "By default, call recommend_caller first and show the ranks and suggested_caller, then ask the user to confirm the caller. "
            "To narrow between the two categories, call this tool or recommend_caller(..., strategy="
            "'motif-agnostic'|'motif-informed'). When strategy='any', read strategy_groups."
        ),
    }


def strategy_bucket(info: dict[str, Any]) -> str:
    """Map registry ``strategy`` to motif-agnostic or motif-informed.

    There is no deep-learning method category. ChromBPNet and scPrinter do not
    use a known motif at call time, so that old tag stays with motif-agnostic.
    """
    raw = str(info.get("strategy") or "").strip().lower().replace("_", "-")
    if raw in {"motif-informed", "informed", "supervised"}:
        return "motif-informed"
    return "motif-agnostic"


def strategy_matches(info: dict[str, Any], choice: str | None) -> bool:
    """Filter registry rows when the user picked one method category."""
    if not choice or choice == "any":
        return True
    if choice not in ("motif-agnostic", "motif-informed"):
        return True
    return strategy_bucket(info) == choice


def split_recommendations(
    scored: list[dict[str, Any]],
    *,
    top_k: int,
) -> dict[str, list[dict[str, Any]]]:
    """Rank within motif-agnostic and motif-informed."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "motif-agnostic": [],
        "motif-informed": [],
    }
    for row in scored:
        bucket = strategy_bucket({"strategy": row.get("strategy")})
        buckets.setdefault(bucket, []).append(row)
    return {key: rows[:top_k] for key, rows in buckets.items() if rows}
