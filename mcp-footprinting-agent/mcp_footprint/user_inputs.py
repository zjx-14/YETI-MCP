"""User-supplied parameters for one confirmed request.

This is not a second question ledger. The Q table still holds what is waiting
on the user. The session record still holds the conversation. This object only
stores the values the user provided or confirmed, and where each value came from.
"""

from __future__ import annotations

from typing import Any

PATH_FIELDS = (
    "bam",
    "cram",
    "peaks",
    "fragments",
    "phenotype_table",
    "sumstats",
    "chip_bed",
    "footprint_bed",
    "fastq_r1",
    "fastq_r2",
    "calling_track",
    "pip_bed",
)

SOURCE_USER_PROVIDED = "user_provided"
SOURCE_AGENT_INFERRED = "agent_inferred"
SOURCE_USER_CONFIRMED = "user_confirmed"
SOURCE_SYSTEM_DETECTED = "system_detected"
SOURCE_MIGRATED = "migrated_from_legacy_manifest"

# Older autopilot manifests used this key before ``user_inputs``.
_LEGACY_MANIFEST_KEY = "intake"


def empty_user_inputs() -> dict[str, Any]:
    return {"paths": {}, "sources": {}, "history": []}


def collect_user_inputs(
    *,
    assay: str | None = None,
    caller: str | None = None,
    genome: str | None = None,
    genome_status: str | None = None,
    paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Record values the caller actually passed.

    An inferred genome is kept in history only. It is not a confirmed value.
    """
    state = empty_user_inputs()
    if assay:
        state["assay"] = assay
        state["sources"]["assay"] = SOURCE_USER_PROVIDED
    if caller:
        state["caller"] = caller
        state["sources"]["caller"] = SOURCE_USER_PROVIDED
    for key, value in (paths or {}).items():
        text = str(value or "").strip()
        if not text:
            continue
        state["paths"][str(key)] = text
        state["sources"][f"paths.{key}"] = SOURCE_USER_PROVIDED
    if genome and genome_status == "confirmed":
        state["genome"] = genome
        state["sources"]["genome"] = SOURCE_USER_CONFIRMED
    elif genome:
        state["history"].append({
            "field": "genome",
            "value": genome,
            "source": SOURCE_AGENT_INFERRED,
            "status": "unconfirmed",
        })
        state["sources"]["genome"] = SOURCE_AGENT_INFERRED
    return state


def paths_of(state: dict[str, Any] | None) -> dict[str, str]:
    raw = (state or {}).get("paths") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items() if value}


def revise_user_input(
    state: dict[str, Any],
    field: str,
    value: Any,
    *,
    source: str = SOURCE_USER_CONFIRMED,
) -> dict[str, Any]:
    """Replace one field and keep the previous value in history."""
    updated = dict(state)
    updated["paths"] = dict(state.get("paths") or {})
    updated["sources"] = dict(state.get("sources") or {})
    updated["history"] = list(state.get("history") or [])
    if field.startswith("paths."):
        key = field.split(".", 1)[1]
        previous = updated["paths"].get(key)
        updated["paths"][key] = value
    else:
        previous = updated.get(field)
        updated[field] = value
    updated["sources"][field] = source
    updated["history"].append({
        "field": field,
        "previous": previous,
        "value": value,
        "source": source,
    })
    return updated


def migrate_legacy_manifest_fields(legacy: dict[str, Any]) -> dict[str, Any]:
    """Read-only copy of a legacy manifest slot (retired ``_LEGACY_MANIFEST_KEY``).

    Path strings are kept. Nothing here is treated as a confirmation made in
    the current session, and pending ledger rows are not copied into the Q table.
    """
    state = empty_user_inputs()
    state["migrated_from_legacy_manifest"] = True
    state["history"].append({
        "note": (
            "Read-only copy of legacy manifest fields. "
            "It is not a confirmation in the current session."
        ),
    })
    raw_paths = legacy.get("paths") if isinstance(legacy.get("paths"), dict) else {}
    for key, value in raw_paths.items():
        text = str(value or "").strip()
        if not text:
            continue
        state["paths"][str(key)] = text
        state["sources"][f"paths.{key}"] = SOURCE_MIGRATED
    for key, value in legacy.items():
        if key in {"paths", "table_a", "table_b", "pending", "questions"}:
            continue
        state[key] = value
        state["sources"][str(key)] = SOURCE_MIGRATED
    return state


def user_inputs_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Paths for one workflow manifest.

    A manifest written by the current code stores ``user_inputs``. An older
    manifest may still have the retired key; that copy is migrated and is not
    written back as a live ledger.
    """
    current = manifest.get("user_inputs")
    if isinstance(current, dict) and current:
        return current
    legacy = manifest.get(_LEGACY_MANIFEST_KEY)
    if isinstance(legacy, dict) and legacy:
        return migrate_legacy_manifest_fields(legacy)
    return empty_user_inputs()
