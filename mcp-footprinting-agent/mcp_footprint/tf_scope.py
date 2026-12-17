"""Propose / gate motif-caller TF (and motif) scope before prepare_run.

Motif-informed callers (PIQ / FLR / CENTIPEDE / …) default to a full JASPAR /
FIMO library unless scoped. That is unsafe for MCP: multi-hour single jobs and
results that are not cell-line matched. This module mirrors ``shift_plan``:

  plan_tf_scope(...)  → proposal the agent shows the user
  prepare_run(...)    → refuses until the user confirms a scope mode
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Iterable

from .motif_species import (
    filter_tf_names_by_fimo_species,
    motif_accessions_list_text,
    resolve_fimo_root,
    species_for_genome,
    species_motif_accessions,
    species_tf_symbols,
)

_BUILD = Path(__file__).resolve().parents[1] / "drivers" / "tf_list" / "build_cell_tf_list.py"
_spec = importlib.util.spec_from_file_location("build_cell_tf_list", _BUILD)
_builder = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_builder)
motif_name_index = _builder.motif_name_index
tfs_from_chip_and_motif = _builder.tfs_from_chip_and_motif
write_tf_list = _builder.write_tf_list

# Callers that scan many motifs / TFs inside one job and must be scoped.
_MULTI_MOTIF_STRATEGIES = {"motif-informed"}

# Single-TF supervised tools already take ``tf=`` — that *is* the scope.
_SINGLE_TF_REQUIRED = {"tf"}


def read_tf_names(path: str | Path | None) -> list[str]:
    """Load a TF list file (one name per line; ``#`` comments allowed)."""
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # ChIP BED col4 sometimes lands here as TF_ENCODEACCESSION — keep token.
        name = s.split("\t")[0].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def tfs_from_chip_bed(path: str | Path | None, *, limit: int | None = None) -> list[str]:
    """Unique TF labels from a ChIP BED (column 4). Case-preserved first occurrence."""
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    out: list[str] = []
    seen: set[str] = set()
    with p.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#") or line.startswith("track"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            raw = parts[3].strip()
            if not raw:
                continue
            # Prefer gene symbol before ENCODE accession suffixes.
            name = raw.split("_")[0].split("-")[0].strip()
            key = name.upper()
            if not name or key in seen:
                continue
            seen.add(key)
            out.append(name)
            if limit is not None and len(out) >= limit:
                break
    return sorted(out, key=str.upper)


def caller_needs_tf_scope(info: dict[str, Any], *, tf: str | None = None) -> bool:
    """True when prepare_run must gate on motif/TF scope confirmation."""
    strategy = str(info.get("strategy") or "").lower()
    if strategy not in _MULTI_MOTIF_STRATEGIES:
        return False
    required = set((info.get("inputs") or {}).get("required") or [])
    # BinDNase / MILLIPEDE: a single confirmed ``tf=`` is already a scope.
    if _SINGLE_TF_REQUIRED & required and tf and str(tf).strip() and not str(tf).startswith("{"):
        return False
    if _SINGLE_TF_REQUIRED & required and not (tf and str(tf).strip()):
        # Still need *some* TF decision, but that is the ``tf`` arg — not this gate.
        return False
    return True


def normalize_scope_mode(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower().replace("-", "_")
    if not v or v.startswith("{"):
        return None
    aliases = {
        "cell": "cell_chip",
        "cell_line": "cell_chip",
        "chip": "cell_chip",
        "chip_tfs": "cell_chip",
        "cell_chip": "cell_chip",
        "full": "full_library",
        "all": "full_library",
        "library": "full_library",
        "full_library": "full_library",
        "config": "config_tf_list",
        "config_list": "config_tf_list",
        "config_tf_list": "config_tf_list",
        "custom": "custom_tf_list",
        "tf_list": "custom_tf_list",
        "custom_tf_list": "custom_tf_list",
        "max": "max_motifs",
        "max_motifs": "max_motifs",
        "smoke": "max_motifs",
        "genome": "genome_species",
        "genome_species": "genome_species",
        "jaspar_species": "genome_species",
        "species": "genome_species",
    }
    return aliases.get(v, v)


def _choice(mode: str, n: int | None, meaning: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"scope_mode": mode, "n_tfs": n, "meaning": meaning}
    row.update(extra)
    return row


def plan_tf_scope(
    *,
    caller: str | None = None,
    caller_info: dict[str, Any] | None = None,
    cell_line: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    max_motifs: int | str | None = None,
    scope_mode: str | None = None,
    confirm_tf_scope: bool = False,
    skip_tf_scope_check: bool = False,
    config_tf_list: str | None = None,
    tf_list_by_cell_line: dict[str, str] | None = None,
    motif_accessions_by_cell_line: dict[str, str] | None = None,
    chip_bed_map: dict[str, str] | None = None,
    library_motif_count: int | None = None,
    tf: str | None = None,
    motif_db: str | None = None,
    fimo_root: str | None = None,
    genome: str | None = None,
    jaspar_metadata: str | None = None,
    tf_list_by_genome: dict[str, str] | None = None,
    cfg: Any | None = None,
) -> dict[str, Any]:
    """Build a TF/motif-scope plan for the agent/user to confirm.

    Returns ``needs_confirmation``, ``proposed_scope_mode``, ``n_tfs``,
    ``tf_names`` (sample or full when small), ``choices``, ``rationale``.
    """
    info = caller_info or {}
    needs_gate = caller_needs_tf_scope(info, tf=tf)
    cell = (cell_line or "").strip()
    chip_map = chip_bed_map or {}
    by_cell = tf_list_by_cell_line or {}
    by_cell_ma = motif_accessions_by_cell_line or {}
    species_info = species_for_genome(genome)
    fimo_eff = (fimo_root or "").strip()
    if cfg is not None and not fimo_eff:
        fimo_eff = resolve_fimo_root(cfg, genome)
    species_tfs, species_source = species_tf_symbols(
        genome=genome,
        jaspar_metadata=jaspar_metadata,
        tf_list_by_genome=tf_list_by_genome,
    )
    if fimo_eff and species_tfs:
        species_tfs = filter_tf_names_by_fimo_species(
            species_tfs,
            fimo_root=fimo_eff,
            jaspar_metadata=jaspar_metadata,
            tax_id=species_info["tax_id"],
        )
    species_ma = species_motif_accessions(
        fimo_root=fimo_eff,
        jaspar_metadata=jaspar_metadata,
        tax_id=species_info["tax_id"],
    )

    # Resolve cell-line curated list and/or ChIP-derived names.
    cell_list_path = ""
    ma_list_path = ""
    if cell:
        for key in (cell, cell.upper(), cell.split("_")[0], cell.split("_")[0].upper()):
            if key in by_cell and by_cell[key]:
                cell_list_path = str(by_cell[key])
            if key in by_cell_ma and by_cell_ma[key]:
                ma_list_path = str(by_cell_ma[key])
            if cell_list_path and ma_list_path:
                break
    cell_tfs = read_tf_names(cell_list_path) if cell_list_path else []

    chip_path = chip_bed or (chip_map.get(cell) if cell else "") or ""
    if not chip_path and cell:
        for key in (cell, cell.upper(), cell.split("_")[0]):
            if key in chip_map:
                chip_path = str(chip_map[key])
                break
    chip_tfs = tfs_from_chip_bed(chip_path) if chip_path and Path(chip_path).is_file() else []
    generated_tfs = (
        tfs_from_chip_and_motif(chip_path, motif_db, fimo_eff or fimo_root)
        if chip_path and Path(chip_path).is_file() and not cell_tfs
        else []
    )

    # Prefer a curated cell-line file. Otherwise ChIP column 4 intersect motif names.
    proposed_cell_tfs = cell_tfs or generated_tfs
    if cell_tfs:
        proposed_cell_source = f"curated list {cell_list_path}"
    elif generated_tfs:
        proposed_cell_source = f"ChIP BED column 4 intersect motifs ({chip_path})"
    else:
        proposed_cell_source = "unavailable"

    config_tfs = read_tf_names(config_tf_list) if config_tf_list else []
    custom_tfs = read_tf_names(tf_list) if tf_list else []

    try:
        max_n = int(max_motifs) if max_motifs not in (None, "", "{max_motifs}") else None
    except (TypeError, ValueError):
        max_n = None
    if max_n is not None and max_n <= 0:
        max_n = None

    lib_n = library_motif_count  # may be unknown offline

    choices = [
        _choice(
            "genome_species",
            len(species_tfs) or None,
            f"JASPAR CORE motifs for {species_info['species']} (genome "
            f"{species_info['genome_build']}, tax_id={species_info['tax_id']}). "
            "Uses species TF symbols; FIMO subdirs filtered by MA tax_id when metadata exists.",
            genome=species_info["genome_build"],
            source=species_source if species_tfs else None,
        ),
        _choice(
            "cell_chip",
            len(proposed_cell_tfs) or None,
            "Cell-line TFs. Use the curated list when it exists; otherwise generate it "
            "from ChIP column 4 intersect motif names. Do not use the TRACE list.",
            cell_line=cell or None,
            source=proposed_cell_source if proposed_cell_tfs else None,
        ),
        _choice(
            "config_tf_list",
            len(config_tfs) or None,
            "Config references.tf_list when that file is a cell-line list. "
            "Do not point it at TRACE/tf_list.txt.",
            path=config_tf_list or None,
        ),
        _choice(
            "custom_tf_list",
            len(custom_tfs) or None,
            "User-supplied tf_list file (one TF per line).",
            path=tf_list or None,
        ),
        _choice(
            "max_motifs",
            max_n,
            "Cap motif count only (first N in the library). Smoke/debug — not cell-matched.",
        ),
        _choice(
            "full_library",
            lib_n,
            "Entire motif library (~1k JASPAR / full FIMO tree). Expensive; requires "
            "explicit confirmation.",
        ),
    ]

    questions = [
        "Which TF / motif scope should this caller use?",
        "If this is K562 or GM12878, prefer scope_mode='cell_chip' (ChIP-matched TFs).",
        "Full library runs can take many hours in a single Slurm job — confirm only if intentional.",
    ]

    if not needs_gate:
        return {
            "needs_confirmation": False,
            "confirmed": True,
            "proposed_scope_mode": "not_applicable",
            "n_tfs": 1 if tf else None,
            "tf_names": [tf] if tf else [],
            "rationale": (
                f"Caller {caller or info.get('name') or '?'} does not need a multi-motif "
                "TF-scope gate (motif-agnostic or single-TF supervised)."
            ),
            "choices": [],
            "questions": [],
            "caller": caller,
            "gated": False,
        }

    if skip_tf_scope_check:
        return {
            "needs_confirmation": False,
            "confirmed": True,
            "proposed_scope_mode": normalize_scope_mode(scope_mode) or "skipped",
            "n_tfs": None,
            "tf_names": [],
            "rationale": "TF-scope gate bypassed (skip_tf_scope_check=True).",
            "choices": choices,
            "questions": [],
            "caller": caller,
            "gated": True,
            "skipped": True,
        }

    mode = normalize_scope_mode(scope_mode)

    # Explicit mode + materials → confirmed (or error if materials missing).
    if mode == "genome_species":
        if not species_tfs:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "genome_species",
                "n_tfs": 0,
                "tf_names": [],
                "rationale": (
                    f"scope_mode=genome_species but no TF list for genome={genome or 'unconfirmed'}. "
                    "Ensure references.jaspar_metadata or bundled human/mouse lists exist."
                ),
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
                "genome": species_info["genome_build"],
            }
        ma_text = motif_accessions_list_text(species_ma, genome=genome) if species_ma else ""
        return _confirmed(
            mode="genome_species",
            tfs=species_tfs,
            rationale=(
                f"Using genome-matched JASPAR scope ({species_info['genome_build']} / "
                f"{species_info['species']}): {len(species_tfs)} TFs from {species_source}."
            ),
            choices=choices,
            caller=caller,
            motif_accessions_text=ma_text or None,
            genome=species_info["genome_build"],
            tax_id=species_info["tax_id"],
        )

    if mode == "cell_chip":
        if not proposed_cell_tfs:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "cell_chip",
                "n_tfs": 0,
                "tf_names": [],
                "rationale": (
                    "scope_mode=cell_chip but no cell-line TF list or readable ChIP BED. "
                    "Pass cell_line='K562'|'GM12878', or chip_bed=/path, or a curated "
                    "tf_list_by_cell_line entry."
                ),
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
                "how_to_confirm": (
                    "Provide cell_line= or chip_bed= / tf_list=, then re-call with "
                    "scope_mode='cell_chip' (and confirm_tf_scope=True if already shown)."
                ),
            }
        # Explicit scope_mode=cell_chip with resolvable TFs = confirmation
        # (same pattern as passing pre_shifted= explicitly).
        return _confirmed(
            mode="cell_chip",
            tfs=proposed_cell_tfs,
            rationale=(
                f"Using cell-line scope ({cell or 'unspecified'}): "
                f"{len(proposed_cell_tfs)} TFs from {proposed_cell_source}."
            ),
            choices=choices,
            caller=caller,
            tf_list_path=cell_list_path or None,
            motif_accessions_path=ma_list_path or None,
            chip_bed=chip_path or None,
        )

    if mode == "custom_tf_list":
        if not custom_tfs:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "custom_tf_list",
                "n_tfs": 0,
                "tf_names": [],
                "rationale": "scope_mode=custom_tf_list requires a readable tf_list= file.",
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
                "how_to_confirm": "Pass tf_list=/path/to/tfs.txt with scope_mode='custom_tf_list'.",
            }
        return _confirmed(
            mode="custom_tf_list",
            tfs=custom_tfs,
            rationale=f"Using custom tf_list ({len(custom_tfs)} TFs): {tf_list}.",
            choices=choices,
            caller=caller,
            tf_list_path=str(tf_list),
        )

    if mode == "config_tf_list":
        if not config_tfs:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "config_tf_list",
                "n_tfs": 0,
                "tf_names": [],
                "rationale": "scope_mode=config_tf_list but references.tf_list is missing/unreadable.",
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
            }
        return _confirmed(
            mode="config_tf_list",
            tfs=config_tfs,
            rationale=(
                f"Using config tf_list ({len(config_tfs)} TFs)."
            ),
            choices=choices,
            caller=caller,
            tf_list_path=str(config_tf_list),
        )

    if mode == "max_motifs":
        if max_n is None:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "max_motifs",
                "n_tfs": None,
                "tf_names": [],
                "rationale": "scope_mode=max_motifs requires max_motifs=N > 0.",
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
            }
        return _confirmed(
            mode="max_motifs",
            tfs=[],
            rationale=f"Capping at max_motifs={max_n} (not cell-matched).",
            choices=choices,
            caller=caller,
            max_motifs=max_n,
        )

    if mode == "full_library":
        # Dangerous — require confirm_tf_scope=True even with explicit mode.
        if not confirm_tf_scope:
            return {
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_scope_mode": "full_library",
                "n_tfs": lib_n,
                "tf_names": [],
                "rationale": (
                    "Full motif library selected. Re-call with confirm_tf_scope=True "
                    "after the user explicitly accepts the cost."
                ),
                "choices": choices,
                "questions": questions,
                "caller": caller,
                "gated": True,
                "how_to_confirm": (
                    "Ask the user to confirm full-library cost, then "
                    "prepare_run(..., scope_mode='full_library', confirm_tf_scope=True)."
                ),
            }
        return _confirmed(
            mode="full_library",
            tfs=[],
            rationale="User confirmed full motif library (no TF filter).",
            choices=choices,
            caller=caller,
            max_motifs=0,
        )

    # Explicit materials without mode: treat as confirmed custom / max.
    if custom_tfs and not mode:
        return _confirmed(
            mode="custom_tf_list",
            tfs=custom_tfs,
            rationale=f"tf_list= provided ({len(custom_tfs)} TFs) — treating as confirmed custom scope.",
            choices=choices,
            caller=caller,
            tf_list_path=str(tf_list),
        )
    if max_n is not None and not mode:
        return _confirmed(
            mode="max_motifs",
            tfs=[],
            rationale=f"max_motifs={max_n} provided — treating as confirmed smoke scope.",
            choices=choices,
            caller=caller,
            max_motifs=max_n,
        )

    # Default proposal: cell_chip when possible, else ask.
    if proposed_cell_tfs:
        proposed = "cell_chip"
        rationale = (
            f"Proposing cell-line scope for {cell or 'this sample'}: "
            f"{len(proposed_cell_tfs)} TFs ({proposed_cell_source}). "
            "Show this to the user; then re-call with scope_mode='cell_chip' "
            "(or another choice)."
        )
        sample = proposed_cell_tfs
    elif species_tfs:
        proposed = "genome_species"
        rationale = (
            f"Proposing genome-matched JASPAR scope ({species_info['genome_build']}): "
            f"{len(species_tfs)} TFs ({species_source}). "
            "Re-call with scope_mode='genome_species' after user OK."
        )
        sample = species_tfs
    elif config_tfs:
        proposed = "config_tf_list"
        rationale = (
            f"No cell-line list resolved; config tf_list has {len(config_tfs)} TFs. "
            "Prefer cell_line= or scope_mode='genome_species' with genome=."
        )
        sample = config_tfs
    else:
        proposed = "custom_tf_list"
        rationale = (
            "No cell-line, genome-species, or config TF list available. Ask for "
            "genome=hg38|mm39|mm10, cell_line='K562'|'GM12878', tf_list=, or max_motifs."
        )
        sample = []

    if confirm_tf_scope and proposed == "cell_chip" and proposed_cell_tfs:
        return _confirmed(
            mode="cell_chip",
            tfs=proposed_cell_tfs,
            rationale=f"User accepted proposed cell-line scope via confirm_tf_scope=True. {rationale}",
            choices=choices,
            caller=caller,
            tf_list_path=cell_list_path or None,
            chip_bed=chip_path or None,
        )
    if confirm_tf_scope and proposed == "genome_species" and species_tfs:
        ma_text = motif_accessions_list_text(species_ma, genome=genome) if species_ma else ""
        return _confirmed(
            mode="genome_species",
            tfs=species_tfs,
            rationale=f"User accepted genome-matched JASPAR scope via confirm_tf_scope=True. {rationale}",
            choices=choices,
            caller=caller,
            motif_accessions_text=ma_text or None,
            genome=species_info["genome_build"],
            tax_id=species_info["tax_id"],
        )

    return {
        "needs_confirmation": True,
        "confirmed": False,
        "proposed_scope_mode": proposed,
        "n_tfs": len(sample) if proposed != "cell_chip" else len(proposed_cell_tfs),
        "tf_names": sample if proposed != "cell_chip" else list(proposed_cell_tfs),
        "tf_names_truncated": False,
        "rationale": rationale,
        "choices": choices,
        "questions": questions,
        "caller": caller,
        "gated": True,
        "cell_line": cell or None,
        "how_to_confirm": (
            "Show choices to the user, then re-call prepare_run / plan_tf_scope with "
            "scope_mode='genome_species'|'cell_chip'|'custom_tf_list'|'config_tf_list'|"
            "'max_motifs'|'full_library' "
            "(and tf_list= / max_motifs= / confirm_tf_scope=True as required)."
        ),
    }


def _confirmed(
    *,
    mode: str,
    tfs: list[str],
    rationale: str,
    choices: list[dict[str, Any]],
    caller: str | None,
    tf_list_path: str | None = None,
    motif_accessions_path: str | None = None,
    motif_accessions_text: str | None = None,
    chip_bed: str | None = None,
    max_motifs: int | None = None,
    genome: str | None = None,
    tax_id: str | None = None,
) -> dict[str, Any]:
    return {
        "needs_confirmation": False,
        "confirmed": True,
        "proposed_scope_mode": mode,
        "scope_mode": mode,
        "n_tfs": len(tfs) if tfs else max_motifs,
        "tf_names": tfs,
        "rationale": rationale,
        "choices": choices,
        "questions": [],
        "caller": caller,
        "gated": True,
        "tf_list_path": tf_list_path,
        "motif_accessions_path": motif_accessions_path,
        "motif_accessions_text": motif_accessions_text,
        "chip_bed": chip_bed,
        "max_motifs": max_motifs,
        "genome": genome,
        "tax_id": tax_id,
        "effective_tf_list_text": _tf_list_text(tfs) if tfs else "",
    }


def _tf_list_text(tfs: Iterable[str]) -> str:
    lines = ["# MCP effective TF scope (one TF per line)", *[str(t) for t in tfs], ""]
    return "\n".join(lines)
