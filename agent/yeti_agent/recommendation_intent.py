"""Recognize a recommendation objective before ``recommend_caller`` runs.

The existing recommender already accepts one goal, an unordered objective list
(Pareto), or an explicit priority order (the first decides, later names break
ties). This module only decides which of those existing arguments to send.
It does not score callers and it does not fill an omitted objective with
``balanced``.
"""

from __future__ import annotations

import re
from typing import Any

from .clarification import remember_fact

_ASK = (
    "Should this recommendation use a balance of accuracy, robustness, runtime, "
    "and memory (Integrated Score / Balanced), or one of those on its own? "
    "I will not use a balanced ranking until you choose."
)
_UNRECOGNIZED = (
    "I could not map that sentence to accuracy, robustness, runtime, memory, "
    "or a balanced recommendation. I will not switch to a balanced ranking. "
    "Name the objective to optimize."
)
_AMBIGUOUS = (
    "That sentence looks like both a balanced recommendation and one separate "
    "objective. Say whether you want the balanced ranking or only that objective."
)

_OBJECTIVES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("accuracy", (
        r"\baccuracy\b", r"most accurate", r"more accurate",
    )),
    ("robustness", (
        r"\brobustness\b", r"more stable", r"\bstability\b",
    )),
    ("speed", (
        r"\bruntime\b", r"\bfastest\b", r"wall time", r"\bspeed\b", r"faster", r"less time",
    )),
    ("memory", (
        r"\bmemory\b", r"peak memory", r"less memory",
    )),
    ("balanced", (
        r"\bbalanced\b", r"\boverall\b", r"integrated score", r"\bintegrated_score\b",
    )),
)

_PRIORITY: tuple[tuple[str, str], ...] = (
    (r"accuracy first|prefer accuracy", "accuracy"),
    (r"robustness first|prefer robustness|prefer stability", "robustness"),
    (r"runtime first|prefer speed|speed first|prefer less time", "speed"),
    (r"memory first|prefer memory", "memory"),
)

_RECOMMEND = re.compile(r"recommend|footprint caller|which method", re.I)
_NEGATION = re.compile(r"\b(do not|don't|not|without)\b.{0,24}", re.I)
_REPLACE = re.compile(
    r"instead|actually[, ]+priorit|switch to|change to",
    re.I,
)
_ADD = re.compile(
    r"as well|also consider|also important",
    re.I,
)
_REVISION_ASK = (
    "That would change the recommendation objective, but I cannot tell whether "
    "it replaces the previous objective or adds to it. Say which objective comes first."
)


def _visible(text: str) -> str:
    return _NEGATION.sub(" ", text or "")


def _mentions(text: str) -> list[str]:
    found: list[tuple[int, str]] = []
    for name, patterns in _OBJECTIVES:
        positions = [match.start() for pattern in patterns if (match := re.search(pattern, text, re.I))]
        if positions:
            found.append((min(positions), name))
    found.sort()
    ordered: list[str] = []
    for _pos, name in found:
        if name not in ordered:
            ordered.append(name)
    return ordered


def _priority(text: str, mentioned: list[str]) -> str | None:
    for pattern, name in _PRIORITY:
        if re.search(pattern, text, re.I) and name in mentioned:
            return name
    return None


def parse_recommendation_intent(text: str, *, answering: bool = False) -> dict[str, Any]:
    """Parse one user text. ``balanced`` is returned only when the user asked for it."""
    visible = _visible(text)
    mentioned = _mentions(visible)
    primary = _priority(visible, mentioned)
    balanced = "balanced" in mentioned
    specific = [name for name in mentioned if name != "balanced"]
    if balanced and specific:
        return _ask("ambiguous", _AMBIGUOUS)
    if balanced and not specific:
        return _call("balanced", goal="balanced")
    if primary and specific:
        rest = [name for name in specific if name != primary]
        if not rest:
            return _call("single", goal=primary)
        return _call("priority", priorities=[primary, *rest])
    if len(specific) == 1:
        return _call("single", goal=specific[0])
    if len(specific) > 1:
        return _call("pareto", objectives=specific)
    if answering and (text or "").strip():
        return _ask("unrecognized", _UNRECOGNIZED)
    if _RECOMMEND.search(visible) or answering:
        return _ask("missing", _ASK)
    return _ask("missing", _ASK)


def _call(mode: str, **fields: Any) -> dict[str, Any]:
    intent = {
        "action": "call",
        "mode": mode,
        "goal": fields.get("goal"),
        "objectives": list(fields.get("objectives") or []),
        "priorities": list(fields.get("priorities") or []),
        "question": None,
        "source": "user",
    }
    return intent


def _ask(reason: str, question: str) -> dict[str, Any]:
    return {
        "action": "ask",
        "mode": reason,
        "goal": None,
        "objectives": [],
        "priorities": [],
        "question": question,
        "source": "unresolved",
    }


def revision_kind(text: str) -> str:
    """``replace``, ``add``, or ``none``. A priority phrase is not an addition."""
    if _REPLACE.search(text or ""):
        return "replace"
    if _ADD.search(text or ""):
        return "add"
    return "none"


def recommendation_revision_continues(task: dict[str, Any] | None, text: str) -> bool:
    """A completed task continues only for an explicit revision of its objective."""
    stored = (task or {}).get("recommendation_intent") or {}
    if stored.get("action") != "call":
        return False
    if (task or {}).get("status") == "awaiting_user":
        return False
    kind = revision_kind(text)
    if kind in {"replace", "add"}:
        return True
    latest = parse_recommendation_intent(text, answering=False)
    return latest.get("mode") == "priority"


def _snapshot(intent: dict[str, Any], kind: str, text: str) -> dict[str, Any]:
    return {
        "revision": kind,
        "text": text,
        "mode": intent.get("mode"),
        "goal": intent.get("goal"),
        "priorities": list(intent.get("priorities") or []),
        "objectives": list(intent.get("objectives") or []),
    }


def _stamp(intent: dict[str, Any], previous: dict[str, Any] | None,
           kind: str, text: str) -> dict[str, Any]:
    out = dict(intent)
    history = list((previous or {}).get("history") or [])
    if previous and previous.get("action") == "call" and not history:
        history.append(_snapshot(previous, "initial", str(previous.get("original_text") or "")))
    history.append(_snapshot(out, kind, text))
    out["history"] = history
    out["latest_text"] = text
    out["original_text"] = (previous or {}).get("original_text") or text
    out["revision"] = kind
    out["resolved"] = out.get("action") == "call"
    return out


def _primary_of(intent: dict[str, Any]) -> str | None:
    if intent.get("mode") == "priority" and intent.get("priorities"):
        return intent["priorities"][0]
    if intent.get("mode") in {"single", "balanced"}:
        return intent.get("goal")
    if intent.get("mode") == "pareto" and intent.get("objectives"):
        return intent["objectives"][0]
    return None


def _add_objective(previous: dict[str, Any], added: list[str], text: str) -> dict[str, Any]:
    """Keep the current primary and append newly named objectives after it."""
    primary = _primary_of(previous)
    if previous.get("mode") == "balanced" or primary in {None, "balanced"}:
        return _stamp(_ask("ambiguous", _REVISION_ASK), previous, "ambiguous", text)
    ordered = [primary]
    for name in list(previous.get("priorities") or []) + list(previous.get("objectives") or []):
        if name not in ordered and name != "balanced":
            ordered.append(name)
    for name in added:
        if name not in ordered and name != "balanced":
            ordered.append(name)
    if len(ordered) == 1:
        updated = _call("single", goal=ordered[0])
    else:
        updated = _call("priority", priorities=ordered)
    updated["source"] = "user"
    return _stamp(updated, previous, "add", text)


def merge_revision(previous: dict[str, Any], text: str, latest: dict[str, Any]) -> dict[str, Any]:
    """Apply one later sentence to an existing objective. Do not always overwrite it."""
    if previous.get("action") == "call" and str(previous.get("latest_text") or "") == text:
        reused = dict(previous)
        reused["resolved"] = True
        reused["question"] = None
        return reused
    kind = revision_kind(text)
    if latest.get("mode") in {"ambiguous", "unrecognized"}:
        return _stamp(latest, previous, latest["mode"], text)
    if latest.get("action") != "call":
        if kind == "replace":
            return _stamp(_ask("unrecognized", _UNRECOGNIZED), previous, "replace", text)
        reused = dict(previous)
        reused["source"] = "reused"
        reused["question"] = None
        reused["resolved"] = True
        return reused
    if kind == "add":
        added = [latest["goal"]] if latest.get("goal") and latest["goal"] != "balanced" else []
        added.extend(latest.get("objectives") or [])
        added.extend(name for name in (latest.get("priorities") or []) if name not in added)
        return _add_objective(previous, added, text)
    if kind == "replace" or latest.get("mode") == "priority":
        return _stamp(latest, previous, "replace" if kind == "replace" else "priority", text)
    if latest.get("mode") == "balanced":
        return _stamp(_ask("ambiguous", _REVISION_ASK), previous, "ambiguous", text)
    new_primary = _primary_of(latest)
    old_primary = _primary_of(previous)
    if new_primary and old_primary and new_primary != old_primary:
        return _stamp(_ask("ambiguous", _REVISION_ASK), previous, "ambiguous", text)
    if new_primary == old_primary:
        reused = dict(previous)
        reused["source"] = "reused"
        reused["resolved"] = True
        return reused
    return _stamp(latest, previous, "replace", text)


def resolve_recommendation_intent(
    corpus: str,
    latest: str,
    stored: dict[str, Any] | None = None,
    *,
    answering: bool = False,
) -> dict[str, Any]:
    """Use the latest sentence to revise a stored objective. Do not keep a stale primary."""
    previous = stored if stored and stored.get("action") == "call" else None
    if stored and stored.get("action") != "call" and isinstance(stored.get("previous"), dict):
        if stored["previous"].get("action") == "call":
            previous = stored["previous"]
    latest_intent = parse_recommendation_intent(latest, answering=answering)
    if previous is not None:
        return merge_revision(previous, latest, latest_intent)
    if latest_intent["action"] == "call":
        stamped = _stamp(latest_intent, None, "initial", latest)
        stamped["original_text"] = latest
        return stamped
    if latest_intent["mode"] in {"ambiguous", "unrecognized"}:
        return latest_intent
    corpus_intent = parse_recommendation_intent(corpus, answering=False)
    if corpus_intent["action"] == "call":
        stamped = _stamp(corpus_intent, None, "initial", corpus)
        stamped["original_text"] = corpus
        return stamped
    if answering:
        return latest_intent
    return corpus_intent


def apply_recommendation_intent(arguments: dict[str, Any], intent: dict[str, Any]) -> None:
    """Replace a model-supplied goal with the recognized existing-backend arguments."""
    arguments.pop("goal", None)
    arguments.pop("objectives", None)
    arguments.pop("priorities", None)
    arguments.pop("tradeoffs_ok", None)
    mode = intent.get("mode")
    if mode == "single" or mode == "balanced":
        arguments["goal"] = intent["goal"]
    elif mode == "priority":
        arguments["priorities"] = list(intent["priorities"])
    elif mode == "pareto":
        arguments["objectives"] = list(intent["objectives"])


def remember_recommendation(task: dict[str, Any], intent: dict[str, Any]) -> None:
    """Keep the recognized objective on the task so a later turn does not ask again."""
    source = "answer" if intent.get("source") == "user" else str(intent.get("source") or "prompt")
    if source == "reused":
        source = "answer"
    mode = intent.get("mode")
    if mode in {"single", "balanced"} and intent.get("goal"):
        remember_fact(task, "priority", intent["goal"], source)
    elif mode == "priority":
        remember_fact(task, "priorities", list(intent["priorities"]), source)
        remember_fact(task, "priority", intent["priorities"][0], source)
    elif mode == "pareto":
        remember_fact(task, "objectives", list(intent["objectives"]), source)
    task["recommendation_intent"] = dict(intent)
