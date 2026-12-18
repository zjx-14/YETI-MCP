#!/usr/bin/env python3
"""Per-caller footprint-score direction (BED column 5).

WHY THIS EXISTS
---------------
Column 5 does not mean the same thing from one caller to the next. Wellington
writes a log p-value where a MORE NEGATIVE number is the STRONGER footprint;
other callers write scores where higher is stronger. Ranking Wellington's raw
column puts its strongest calls last, and every AUPRC built on that ranking is
inverted — a number that looks plausible and means nothing.

Upstream does not run the evaluate core unmodified either. It selects a tool
package per caller, and two of the nineteen packages re-define the shared hooks
before delegating to the core:

    pipelines/wellington_benchmark/evaluate.py   -> negates a negative col5
    pipelines/neph_benchmark/evaluate.py         -> restates the default

Only wellington's changes behaviour; neph's is the identity. Vendoring the core
alone silently dropped wellington's wrapper — which is the bug this module fixes.

The rules below are copied from upstream rather than re-derived. Measured on a
real K562 Wellington run: 44178/44178 rows carry a negative col5, so the branch
that matters is the negative one.

    if raw == 0.0: return 0.0     # "no overlap" sentinel — left alone
    if raw < 0.0:  return -raw
    return raw

A MEASURED TRADE-OFF, RECORDED SO IT IS NOT REDISCOVERED AS A "FIX"
------------------------------------------------------------------
The negation restores the benchmark's definition; it does not maximise AUPRC.
A controlled A/B on 10716 real Wellington footprints (chr1/chr19/chrX, K562 GT,
TFs CEBPB/CTCF/IKZF1 — every count, precision, recall and F1 identical between
arms, only the ranking differing) measured:

    negated (this module, = upstream):  auprc_per_tf 0.591  median 0.474
    identity (no negation):             auprc_per_tf 0.684  median 0.615

i.e. ranking the STRONGEST footprints first scored ~0.14 LOWER per TF than
ranking the weakest first. Two readings are possible and the distinction matters:
the negation may rank by footprint strength while TF-specific AUPRC rewards
something else (Wellington's strongest calls skew to nucleosomes, which no TF
ChIP GT contains), or upstream's wrapper may simply be mis-calibrated.

It is kept as-is deliberately. Upstream's own recorded evaluation uses it
(metrics.json: footprint_score_kind = "wellington_log_pvalue"). The rank
function still only flips a negative column. ``footprints_scored.bed`` stores
that flipped value, so evaluate leaves it unchanged and the caller BED, which
is still negative, is flipped once if it is ranked directly. Deviating from
this rank would make this MCP's Wellington numbers incomparable to the rest of
the benchmark — a worse failure than a conservative number. Treat the A/B above
as an open question about the benchmark's definition, to be settled at full
scale (185 K562 TFs, genome-wide GT), not by flipping this function.

HOW THE DIRECTION IS DECIDED
----------------------------
Two sources, in this order:

1. An explicit caller name (`--caller wellington`). Used when supplied, because
   the caller knows what it called.
2. Otherwise the sibling ``footprints.summary.json`` that
   ``_lib/finalize_outputs.py`` writes next to every caller's ``footprints.bed``.
   It records the direction verified against that caller's own conversion step.

The second source is why this works even when the caller name never reaches the
driver: ``run_downstream`` did not expose a ``caller`` argument, so evaluate's
``--caller`` arrived empty and the first source alone would never have fired.
Reading the data's own provenance avoids depending on that plumbing.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable

LOWER_IS_STRONGER = "lower_is_stronger"
HIGHER_IS_STRONGER = "higher_is_stronger"

# Callers whose column 5 is stronger when MORE NEGATIVE. Upstream defines a rank
# override for exactly one caller that changes behaviour (wellington). Adding a
# name here is a claim about that caller's driver output — verify it against the
# driver's own conversion step first, the way finalize_outputs.SCORE_SEMANTICS is
# documented to be verified.
_LOWER_IS_STRONGER_CALLERS: frozenset[str] = frozenset({"wellington"})

# Upstream's FOOTPRINT_SCORE_KIND for wellington; recorded in metrics.json so the
# semantics travel with the number.
_SCORE_KIND: dict[str, str] = {
    "wellington": "wellington_log_pvalue",
    "neph": "neph_neg_fos",
    "dnase2tf": "dnase2tf_footprint",
    "footprint-tools": "detect_neglog_fdr",
    "footprint_tools": "detect_neglog_fdr",
    "access-atac": "neg_log10_pvalue",
    "access_atac": "neg_log10_pvalue",
    "chrombpnet": "Fi-NeMo hit_coefficient",
    "scprinter": "scprinter_print_multiscale",
    "scprinter-print": "scprinter_print_multiscale",
    "piq": "piq_purity",
    "centipede": "posterior",
    "mscentipede": "posterior",
    "flr": "footprint_likelihood_ratio",
    "tobias": "tobias_bindetect",
    "hint": "hint_score",
    "millipede": "millipede_probability",
    "bindnase": "bindnase_probability",
}

# Upstream chrombpnet/scprinter evaluate.read_*_bed drops score <= 0.
_DROP_NONPOSITIVE: frozenset[str] = frozenset({
    "chrombpnet", "scprinter", "scprinter-print",
})

# finalize_outputs.py writes this file next to footprints.bed.
_SUMMARY_NAME = "footprints.summary.json"
# The BED that summary describes. It is written for exactly this filename, so the
# name is what licenses reading it from a directory.
_SUMMARY_BED_NAME = "footprints.bed"


def normalize_caller(caller: str | None) -> str:
    """Fold the spellings this registry actually sees onto one token.

    Callers arrive as "Wellington" (registry name), "wellington" (CLI flag) and
    "wellington_benchmark" (upstream's tool-package directory name).
    """
    name = str(caller or "").strip().lower().replace("-", "_")
    if name.endswith("_benchmark"):
        name = name[: -len("_benchmark")]
    if name == "footprint_tools":
        name = "footprint-tools"
    if name == "access_atac":
        name = "access-atac"
    if name in {
        "scprinter_print", "print", "seq2print", "scprinter_seq2print",
        "scprinter_finemo", "scprinter_fi_nemo",
    }:
        name = "scprinter"
    if name in {"rgt_hint", "hint_atac", "rgthint"}:
        name = "hint"
    return name


def is_lower_is_stronger(caller: str | None) -> bool:
    """True when a more negative column 5 is the stronger call."""
    return normalize_caller(caller) in _LOWER_IS_STRONGER_CALLERS


def drops_nonpositive_scores(caller: str | None) -> bool:
    """True when evaluate omits intervals with col5 <= 0 (ChromBPNet / scPrinter)."""
    return normalize_caller(caller) in _DROP_NONPOSITIVE


def _summary_paths(bed_path: str | os.PathLike[str] | None) -> list[str]:
    if not bed_path:
        return []
    bed = os.path.abspath(os.fspath(bed_path))
    directory, base = os.path.split(bed)
    stem = os.path.splitext(base)[0]
    paths: list[str] = []
    # finalize_outputs writes footprints.summary.json describing <dir>/footprints.bed,
    # and only for that file. Reading it for a different BED in the same directory
    # would borrow another file's semantics — a container probe caught exactly that,
    # so the directory-wide lookup is gated on the BED's own name.
    if base == _SUMMARY_BED_NAME:
        paths.append(os.path.join(directory, _SUMMARY_NAME))
    # The per-BED form: <stem>.summary.json. This is how the motif stage records the
    # direction it used for footprints_scored.bed, which is what evaluate consumes.
    paths.append(os.path.join(directory, f"{stem}.summary.json"))
    return paths


def _summaries(bed_path: str | os.PathLike[str] | None):
    """Yield each parseable sibling summary payload, in preference order.

    Unreadable or malformed files are skipped rather than raised: a summary is
    provenance, and its absence must degrade to the historical default instead of
    failing a stage that would otherwise run correctly.
    """
    for path in _summary_paths(bed_path):
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            yield payload


def direction_from_summary(bed_path: str | os.PathLike[str] | None) -> str | None:
    """Read the direction finalize_outputs recorded, or None if unavailable.

    A missing, unreadable or unrecognised summary is not an error: it means the
    caller did not come from this registry (a hand-built BED, a legacy run), and
    the historical default applies.
    """
    for payload in _summaries(bed_path):
        direction = (payload.get("score") or {}).get("direction")
        if direction in (LOWER_IS_STRONGER, HIGHER_IS_STRONGER):
            return direction
    return None


def caller_from_summary(bed_path: str | os.PathLike[str] | None) -> str | None:
    """Read the caller name the provenance chain recorded, or None.

    Two shapes are in play, and both are this registry's own:
      * the caller's own run dir — ``_lib/finalize_outputs.py`` writes a top-level
        ``"caller"`` (it was invoked with ``--caller wellington``);
      * a downstream stage — ``motif_annotate_cli.py`` nests it under ``score``.

    This is what lets a stage recover the score KIND (not just its direction) when
    the caller name never reached it as an argument. Without it the direction is
    still applied correctly from provenance, but metrics.json cannot say WHAT the
    score column was, which defeats the point of recording the semantics at all.
    """
    for payload in _summaries(bed_path):
        for candidate in (payload.get("caller"),
                          (payload.get("score") or {}).get("caller")):
            if candidate:
                return str(candidate)
    return None


def resolve_direction(caller: str | None = None,
                      bed_path: str | os.PathLike[str] | None = None) -> str:
    """Direction in force, from the explicit caller or the BED's own provenance."""
    if normalize_caller(caller):
        return (LOWER_IS_STRONGER if is_lower_is_stronger(caller)
                else HIGHER_IS_STRONGER)
    return direction_from_summary(bed_path) or HIGHER_IS_STRONGER


def _identity(raw: float) -> float:
    return raw


def _negate_negative(raw: float) -> float:
    """Upstream wellington_benchmark.evaluate.footprint_rank_score, verbatim."""
    if raw == 0.0:
        return 0.0
    if raw < 0.0:
        return -raw
    return raw


def rank_for_direction(direction: str) -> Callable[[float], float]:
    return _negate_negative if direction == LOWER_IS_STRONGER else _identity


def emit_for_direction(direction: str) -> Callable[[float], float] | None:
    """Score written into ``footprints_scored.bed``.

    Wellington stores the rank value, so a negative log p-value is negated once
    at write time. Evaluate uses the same function and leaves a non-negative
    column unchanged, so that file is not negated again. Other callers store
    the raw column.
    """
    if direction != LOWER_IS_STRONGER:
        return None
    return _negate_negative


def rank_score(caller: str | None = None,
               bed_path: str | os.PathLike[str] | None = None) -> Callable[[float], float]:
    """Map a raw column-5 value onto an AP ranking score (higher = stronger)."""
    return rank_for_direction(resolve_direction(caller, bed_path))


def _raw_is_not_zero(raw: float) -> bool:
    return raw != 0.0


def overlap(caller: str | None = None,
            bed_path: str | os.PathLike[str] | None = None) -> Callable[[float], bool]:  # noqa: ARG001
    """Whether a raw overlap score counts as a footprint hit.

    Both upstream packages define this as `raw != 0.0`, identical to the core
    default, so the direction does not change the answer. It is kept here so the
    two hooks are always installed together.
    """
    return _raw_is_not_zero


def score_kind(caller: str | None) -> str | None:
    """Upstream's FOOTPRINT_SCORE_KIND label for this caller, if it has one."""
    return _SCORE_KIND.get(normalize_caller(caller))


def wins_for_direction(direction: str) -> Callable[[float, float], bool]:
    """`new` beats `old`? Mirrors upstream's `rank(new) > rank(old)`."""
    rank = rank_for_direction(direction)

    def _wins(new: float, old: float) -> bool:
        return rank(new) > rank(old)

    return _wins


def wins(caller: str | None = None,
         bed_path: str | os.PathLike[str] | None = None) -> Callable[[float, float], bool]:
    """Representative-score comparison for one interval.

    Used where a single score is kept per interval
    (footprint_motif.evaluate_bed.build_scored_bed). With the default
    `new > old`, a duplicated Wellington interval keeps its LEAST negative —
    i.e. weakest — score. Measured on a real K562 run: 127 duplicated intervals
    out of 44178 rows, so this is not hypothetical.
    """
    return wins_for_direction(resolve_direction(caller, bed_path))
