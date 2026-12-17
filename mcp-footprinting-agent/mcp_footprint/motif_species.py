"""Genome → JASPAR species (tax_id) motif / TF lists for MCP scope."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from .config import Config
from .genome_refs import canonical_genome_build, is_human_build, is_mouse_build

_HUMAN_TAX = "9606"
_MOUSE_TAX = "10090"

_PKG_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_HUMAN_LIST = _PKG_ROOT / "data/tf_lists/human_jaspar_core.txt"
_DEFAULT_MOUSE_LIST = _PKG_ROOT / "data/tf_lists/mouse_jaspar_core.txt"

_MA_ACCESSION = re.compile(r"^(MA\d+(?:\.\d+)?)$", re.I)


def normalize_genome_token(genome: str | None) -> str:
    """Canonical assembly id, or empty when the genome was not specified."""
    return canonical_genome_build(genome)


def species_for_genome(genome: str | None) -> dict[str, str]:
    """Return build_id, NCBI tax_id, species name, and bundled list key.

    A missing or unrecognized genome stays unresolved. It is not human and
    it is not hg38.
    """
    build = canonical_genome_build(genome)
    if is_mouse_build(build):
        return {
            "genome_build": build,
            "tax_id": _MOUSE_TAX,
            "species": "Mus musculus",
            "list_key": "mouse_jaspar",
            "status": "confirmed",
        }
    if is_human_build(build):
        return {
            "genome_build": build,
            "tax_id": _HUMAN_TAX,
            "species": "Homo sapiens",
            "list_key": "human_jaspar",
            "status": "confirmed",
        }
    return {
        "genome_build": "",
        "tax_id": "",
        "species": "",
        "list_key": "",
        "status": "unresolved",
    }


def resolve_fimo_root(cfg: Config, genome: str | None) -> str:
    from .genome_refs import resolve_fimo_root as _resolve

    return _resolve(cfg, genome)


def bundled_tf_list_path(genome: str | None) -> Path:
    info = species_for_genome(genome)
    if info["tax_id"] == _MOUSE_TAX:
        return _DEFAULT_MOUSE_LIST
    if info["tax_id"] == _HUMAN_TAX:
        return _DEFAULT_HUMAN_LIST
    return Path()


def load_core_metadata(path: str | Path | None) -> dict[str, dict[str, str]]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, dict[str, str]] = {}
    with p.open(encoding="utf-8", errors="replace") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            acc = (row.get("matrix_id") or "").strip()
            if acc:
                out[acc] = row
    return out


def accessions_for_tax_id(meta: dict[str, dict[str, str]], tax_id: str) -> set[str]:
    tid = str(tax_id).strip()
    return {
        acc
        for acc, row in meta.items()
        if str(row.get("tax_id") or "").strip() == tid
    }


def tf_symbols_for_tax_id(meta: dict[str, dict[str, str]], tax_id: str) -> list[str]:
    seen: set[str] = set()
    names: list[str] = []
    for row in meta.values():
        if str(row.get("tax_id") or "").strip() != str(tax_id).strip():
            continue
        tf = (row.get("tf_name") or "").strip()
        if not tf:
            continue
        key = tf.upper()
        if key in seen:
            continue
        seen.add(key)
        names.append(tf)
    return sorted(names, key=str.upper)


def read_bundled_tf_list(path: Path) -> list[str]:
    if not path.is_file():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        name = s.split("\t")[0].strip()
        key = name.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def species_tf_symbols(
    *,
    genome: str | None,
    jaspar_metadata: str | None = None,
    tf_list_by_genome: dict[str, str] | None = None,
) -> tuple[list[str], str]:
    """TF symbols for this genome's JASPAR species (metadata preferred, else bundled)."""
    info = species_for_genome(genome)
    if info.get("status") != "confirmed":
        return [], "genome is unresolved"
    tax_id = info["tax_id"]
    meta = load_core_metadata(jaspar_metadata)
    if meta:
        tfs = tf_symbols_for_tax_id(meta, tax_id)
        if tfs:
            return tfs, f"JASPAR CORE metadata tax_id={tax_id} ({info['species']})"
    by_genome = tf_list_by_genome or {}
    build = info["genome_build"]
    custom = (by_genome.get(build) or by_genome.get(build.upper()) or "").strip()
    path = Path(custom) if custom else bundled_tf_list_path(genome)
    if not path.is_absolute():
        path = _PKG_ROOT / path
    tfs = read_bundled_tf_list(path)
    return tfs, f"bundled list {path.name} (tax_id={tax_id})"


def filter_tf_names_by_fimo_species(
    tf_names: list[str],
    *,
    fimo_root: str | Path | None,
    jaspar_metadata: str | None,
    tax_id: str,
) -> list[str]:
    """Keep TFs that have ≥1 FIMO subdir accession matching ``tax_id``."""
    root = Path(fimo_root) if fimo_root else None
    meta = load_core_metadata(jaspar_metadata)
    if not root or not root.is_dir() or not meta:
        return list(tf_names)
    allowed = accessions_for_tax_id(meta, tax_id)
    if not allowed:
        return list(tf_names)
    kept: list[str] = []
    for tf in tf_names:
        tf_dir = root / tf
        if not tf_dir.is_dir():
            for child in root.iterdir():
                if child.is_dir() and child.name.upper() == tf.upper():
                    tf_dir = child
                    break
        if not tf_dir.is_dir():
            continue
        for sub in tf_dir.iterdir():
            if not sub.is_dir():
                continue
            acc = sub.name.strip()
            if _MA_ACCESSION.match(acc) and acc in allowed:
                kept.append(tf)
                break
    return sorted(kept, key=str.upper) if kept else list(tf_names)


def species_motif_accessions(
    *,
    fimo_root: str | Path | None,
    jaspar_metadata: str | None,
    tax_id: str,
) -> list[str]:
    root = Path(fimo_root) if fimo_root else None
    meta = load_core_metadata(jaspar_metadata)
    if not root or not root.is_dir() or not meta:
        return []
    allowed = accessions_for_tax_id(meta, tax_id)
    found: set[str] = set()
    for tf_dir in root.iterdir():
        if not tf_dir.is_dir() or tf_dir.name.startswith("."):
            continue
        for sub in tf_dir.iterdir():
            if sub.is_dir() and sub.name in allowed:
                found.add(sub.name)
    return sorted(found)


def motif_accessions_list_text(accessions: list[str], *, genome: str | None) -> str:
    info = species_for_genome(genome)
    header = (
        f"# JASPAR MA accessions for {info['species']} (tax_id={info['tax_id']})\n"
        f"# genome build {info['genome_build']}\n"
    )
    return header + "\n".join(accessions) + "\n"


def species_scope_summary(genome: str | None) -> dict[str, Any]:
    info = species_for_genome(genome)
    return {
        "genome": normalize_genome_token(genome),
        **info,
    }
