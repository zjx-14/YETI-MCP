"""One method id for user input, recommendation, configuration, and dispatch.

The registry key is the internal id. It is the id stored on benchmark catalog
rows and the id whose command list ``prepare_run`` renders. Display names,
paper labels, and historical spellings are aliases of that id.

These aliases do not rename container images, SIF files, or in-container
executables. The everyday method name is ``RGT-HINT``. ``HINT`` remains the
registry id and an accepted alias. RGT-HINT still runs ``rgt-hint`` inside
``yetifootprint/hint``. scPrinter still runs the scPrinter command list.
PRINT and seq2PRINT are output branches of that one method, not a second
caller.
"""

from __future__ import annotations

# Internal registry id -> names a user or an old table may use.
# Lookup is case-insensitive. Hyphens and underscores are the same.
_ALIAS_TO_ID: dict[str, str] = {}

_GROUPS: dict[str, tuple[str, ...]] = {
    "HINT": (
        "HINT",
        "RGT-HINT",
        "RGT_HINT",
        "rgt-hint",
        "rgt_hint",
        "HINT-ATAC",
        "HINT_ATAC",
        "HINT(RGT)",
        "RGT HINT",
    ),
    "scPrinter": (
        "scPrinter",
        "scprinter",
        "PRINT",
        "scPrinter-PRINT",
        "scprinter-print",
        "scPrinter_PRINT",
        "seq2PRINT",
        "scPrinter-seq2PRINT",
        "scprinter-seq2print",
        "scPrinter-Fi-NeMo",
        "scPrinter-finemo",
        "PRINT / seq2PRINT",
    ),
}

# User-facing label. The registry key stays the internal id so existing
# command templates, image keys, and catalog ``caller`` columns do not move.
_DISPLAY: dict[str, str] = {
    "HINT": "RGT-HINT",
    "scPrinter": "scPrinter",
}


def _fold(name: str) -> str:
    return " ".join(str(name or "").strip().lower().replace("_", "-").split())


for _method_id, _aliases in _GROUPS.items():
    for _alias in _aliases:
        _ALIAS_TO_ID[_fold(_alias)] = _method_id


def canonical_method_id(name: str | None) -> str | None:
    """Registry id for a known alias, or None when ``name`` is not one of them."""
    folded = _fold(name or "")
    if not folded:
        return None
    return _ALIAS_TO_ID.get(folded)


def display_name(method_id: str | None) -> str:
    """Name shown to the user. Unknown ids are returned unchanged."""
    text = str(method_id or "").strip()
    canon = canonical_method_id(text) or text
    return _DISPLAY.get(canon, canon)


def aliases_for(method_id: str | None) -> list[str]:
    """Input spellings that resolve to this method, excluding the id itself."""
    canon = canonical_method_id(method_id) or str(method_id or "").strip()
    if canon not in _GROUPS:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for alias in _GROUPS[canon]:
        if alias == canon or alias in seen:
            continue
        seen.add(alias)
        found.append(alias)
    return found


def same_method(left: str | None, right: str | None) -> bool:
    a = canonical_method_id(left)
    b = canonical_method_id(right)
    if a and b:
        return a == b
    return str(left or "").strip() == str(right or "").strip()
