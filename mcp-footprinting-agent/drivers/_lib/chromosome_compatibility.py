"""Chromosome identity, reference metadata, and coordinate compatibility.

One implementation shared by readiness, plan validation, the peaks gate,
MACS2 peak products, and input profiling. It does not rewrite BED, BAM, or
FASTA bytes and it does not lift coordinates.

Assembly tokens match ``genome_refs.explicit_genome_build``. An omitted genome
is not hg38. An inferred assembly is never reported as user-confirmed.
"""

from __future__ import annotations

import gzip
import json
import struct
from pathlib import Path
from typing import Any, Iterable, Iterator

# UCSC assembly tokens. No species-word fallback and no default build.
_ASSEMBLY_ALIASES = {
    "hg38": "hg38",
    "grch38": "hg38",
    "hg19": "hg19",
    "grch37": "hg19",
    "hs37": "hg19",
    "mm39": "mm39",
    "grcm39": "mm39",
    "mm10": "mm10",
    "grcm38": "mm10",
}

_PRIMARY = {
    "hg38": {str(i) for i in range(1, 23)} | {"X", "Y"},
    "hg19": {str(i) for i in range(1, 23)} | {"X", "Y"},
    "mm10": {str(i) for i in range(1, 20)} | {"X", "Y"},
    "mm39": {str(i) for i in range(1, 20)} | {"X", "Y"},
}

# Lengths used only to infer or reject an assembly. They are not a substitute
# reference: two files still have to agree with each other. Chromosomes absent
# from this table do not create an assembly conflict.
_KNOWN_LENGTHS: dict[str, dict[str, int]] = {
    "hg38": {"1": 248956422, "19": 58617616, "X": 156040895, "Y": 57227415, "M": 16569},
    "hg19": {"1": 249250621, "19": 59128983, "X": 155270560, "Y": 59373566, "M": 16571},
    "mm10": {"1": 195471971, "19": 61431566, "M": 16299},
    "mm39": {"1": 195154279, "19": 61420004, "M": 16299},
}

_MITO = ("chrM", "M", "MT", "chrMT")
_DECOY = {"chrEBV", "EBV", "hs38d1", "hs37d5"}
_HEADER_CAP = 5_000_000
_EXAMPLE_CAP = 32

_CACHE: dict[tuple[str, str, int, int], dict[str, int]] = {}
_CACHE_HITS = 0
_CACHE_MISSES = 0


def clear_reference_cache() -> None:
    """Drop parsed reference tables. The key includes path, size, and mtime."""
    global _CACHE_HITS, _CACHE_MISSES
    _CACHE.clear()
    _CACHE_HITS = 0
    _CACHE_MISSES = 0


def cache_stats() -> dict[str, int]:
    return {"entries": len(_CACHE), "hits": _CACHE_HITS, "misses": _CACHE_MISSES}


def canonical_assembly(token: str | None) -> str | None:
    """Return hg38, hg19, mm39, or mm10. Anything else, including empty, is unset."""
    text = (token or "").strip().lower().replace("_", "")
    if not text:
        return None
    return _ASSEMBLY_ALIASES.get(text)


def contig_class(name: str) -> str:
    """Classify a non-primary contig without rewriting its name."""
    low = name.lower()
    if low.endswith("_alt") or "_alt_" in low or low.endswith(".alt"):
        return "alternate"
    if "random" in low or low.startswith("chrun") or "unlocalized" in low:
        return "unlocalized"
    if "decoy" in low or name in _DECOY:
        return "decoy"
    if "_ki" in low or "_gl" in low or low.startswith(("ki", "gl")):
        return "assembly_specific"
    return "other"


def _primary_bare(name: str) -> str | None:
    if name.startswith("chr"):
        bare = name[3:]
    else:
        bare = name
    if bare in {"X", "Y"} or (bare.isdigit() and bare == str(int(bare)) and 1 <= int(bare) <= 22):
        if name in {bare, f"chr{bare}"}:
            return bare
    return None


def _is_mito(name: str) -> bool:
    return name in _MITO


def resolve_contig(
    name: str,
    *,
    genome: str | None,
    catalog: dict[str, int | None],
) -> dict[str, Any]:
    """Resolve one contig name against an optional genome and reference catalog.

    Exact catalog names stay themselves. Primary ``chrN`` / ``N`` aliases require
    a known genome whose primary set contains ``N``, or a reference catalog that
    contains exactly one of the two spellings. Mitochondrial names alias only
    when the catalog contains exactly one of chrM, M, MT, and chrMT. Other
    contigs are never identified by stripping ``chr``.
    """
    original = name
    assembly = canonical_assembly(genome)
    has_catalog = bool(catalog)

    if has_catalog and original in catalog:
        bare = _primary_bare(original)
        if bare and (assembly is None or bare in _PRIMARY[assembly]):
            identity = f"primary:{bare}"
            klass = "primary"
        elif _is_mito(original):
            identity = "mito"
            klass = "mito"
        else:
            identity = f"contig:{original}"
            klass = contig_class(original)
        return _resolved(original, original, identity, klass, "reference_exact")

    bare = _primary_bare(original)
    if bare:
        allowed = _PRIMARY.get(assembly) if assembly else None
        if assembly and bare not in _PRIMARY[assembly]:
            return _unresolved(original, "not a primary chromosome of the stated genome")
        spellings = (bare, f"chr{bare}")
        present = [item for item in spellings if item in catalog]
        if len(present) == 1:
            return _resolved(original, present[0], f"primary:{bare}", "primary", "reference_alias")
        if len(present) > 1:
            return _ambiguous(original, "reference lists both chr-prefixed and bare spellings")
        if not has_catalog and allowed and bare in allowed:
            return _resolved(original, f"chr{bare}", f"primary:{bare}", "primary", "genome_primary")
        if has_catalog:
            return _unresolved(original, "no matching reference contig")
        return _unresolved(original, "primary alias needs a genome or a reference catalog")

    if _is_mito(original):
        present = [item for item in _MITO if item in catalog]
        if len(present) == 1:
            return _resolved(original, present[0], "mito", "mito", "reference_mito")
        if len(present) > 1:
            return _ambiguous(original, "reference lists more than one mitochondrial name")
        return _ambiguous(original, "mitochondrial alias needs a reference contig")

    if has_catalog:
        return _unresolved(original, "contig is not in the reference")
    return _unresolved(original, "contig is not a primary chromosome and no reference catalog was loaded")


def _resolved(original: str, canonical: str, identity: str, klass: str, how: str) -> dict[str, Any]:
    return {
        "original_name": original,
        "canonical_name": canonical,
        "identity": identity,
        "class": klass,
        "status": "resolved",
        "how": how,
    }


def _unresolved(original: str, reason: str) -> dict[str, Any]:
    return {
        "original_name": original,
        "canonical_name": None,
        "identity": None,
        "class": contig_class(original),
        "status": "unresolved",
        "reason": reason,
    }


def _ambiguous(original: str, reason: str) -> dict[str, Any]:
    return {
        "original_name": original,
        "canonical_name": None,
        "identity": None,
        "class": "mito" if _is_mito(original) else contig_class(original),
        "status": "ambiguous",
        "reason": reason,
    }


def catalog_collisions(catalog: dict[str, int | None]) -> list[dict[str, Any]]:
    """Names that would collapse to one identity inside a single reference."""
    found: list[dict[str, Any]] = []
    for bare in {str(i) for i in range(1, 23)} | {"X", "Y"}:
        spellings = [item for item in (bare, f"chr{bare}") if item in catalog]
        if len(spellings) > 1:
            found.append({
                "identity": f"primary:{bare}",
                "names": spellings,
                "reason": "reference lists both spellings of one primary chromosome",
            })
    mito = [item for item in _MITO if item in catalog]
    if len(mito) > 1:
        found.append({
            "identity": "mito",
            "names": mito,
            "reason": "reference lists more than one mitochondrial name",
        })
    return found


def caller_chromosome_profile(caller: str | None, declared: dict[str, Any] | None = None) -> dict[str, Any]:
    """Global checks allow a chromosome subset. Stricter rules are declared here."""
    profile = {
        "caller": caller,
        "require_all_chromosomes": False,
        "require_chromosomes": [],
    }
    if not isinstance(declared, dict):
        return profile
    if declared.get("require_all_chromosomes") is True:
        profile["require_all_chromosomes"] = True
    required = declared.get("require_chromosomes") or []
    if isinstance(required, str):
        required = [part.strip() for part in required.split(",") if part.strip()]
    profile["require_chromosomes"] = [str(item) for item in required if str(item).strip()]
    return profile


def _stat_key(path: Path, kind: str) -> tuple[str, str, int, int]:
    st = path.stat()
    return (str(path.resolve()), kind, int(st.st_size), int(st.st_mtime_ns))


def _cached_table(path: Path, kind: str, loader) -> dict[str, int]:
    global _CACHE_HITS, _CACHE_MISSES
    key = _stat_key(path, kind)
    hit = _CACHE.get(key)
    if hit is not None:
        _CACHE_HITS += 1
        return dict(hit)
    _CACHE_MISSES += 1
    table = loader()
    _CACHE[key] = dict(table)
    return table


def read_fasta_fai(path: str | Path) -> dict[str, int]:
    """Parse a FASTA index. Sequence bases are not read."""
    file = Path(path)
    if file.suffix != ".fai" and Path(str(file) + ".fai").is_file():
        file = Path(str(file) + ".fai")

    def load() -> dict[str, int]:
        return _read_name_length(file)

    return _cached_table(file, "fai", load)


def read_chrom_sizes(path: str | Path) -> dict[str, int]:
    file = Path(path)
    return _cached_table(file, "chrom_sizes", lambda: _read_name_length(file))


def parse_name_length_lines(lines: Iterable[str]) -> dict[str, int]:
    """Parse ``name length`` rows. The caller streams; this does not reread a file."""
    table: dict[str, int] = {}
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split()
        if len(parts) < 2:
            continue
        table[parts[0]] = int(parts[1])
    return table


def parse_sq_header(text: str) -> dict[str, int]:
    """Parse ``@SQ`` SN and LN from header text. Alignment records are ignored."""
    table: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = {}
        for item in line.split("\t")[1:]:
            if ":" in item:
                key, value = item.split(":", 1)
                fields[key] = value
        if "SN" in fields and "LN" in fields:
            table[fields["SN"]] = int(fields["LN"])
    return table


def _read_name_length(path: Path) -> dict[str, int]:
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        return parse_name_length_lines(handle)


def read_bam_header(path: str | Path) -> dict[str, int]:
    """Read ``@SQ`` SN and LN only. Alignment records are not scanned."""
    file = Path(path)

    def load() -> dict[str, int]:
        return parse_sq_header(_header_text(file))

    return _cached_table(file, "bam_header", load)


def _header_text(path: Path) -> str:
    with path.open("rb") as handle:
        magic = handle.read(4)
        if magic == b"BAM\x01":
            raw = handle.read(4)
            if len(raw) < 4:
                raise ValueError(f"truncated BAM header: {path}")
            length = struct.unpack("<i", raw)[0]
            if length < 0 or length > _HEADER_CAP:
                raise ValueError(f"BAM header length is not usable: {path}")
            return handle.read(length).decode("utf-8", errors="replace")
        if magic[:2] == b"\x1f\x8b":
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle_gz:
                return _text_header(handle_gz)
        rest = magic + handle.read(_HEADER_CAP)
    text = rest.decode("utf-8", errors="replace")
    if text.startswith("@HD") or text.startswith("@SQ") or text.startswith("@CO"):
        return _text_header(text.splitlines())
    raise ValueError(f"not a BAM or SAM header: {path}")


def _text_header(lines: Iterable[str]) -> str:
    kept: list[str] = []
    for line in lines:
        if line.startswith("@"):
            kept.append(line.rstrip("\n"))
            continue
        break
    return "\n".join(kept)


def read_manifest(source: dict[str, Any] | str | Path) -> tuple[dict[str, int], dict[str, Any]]:
    if isinstance(source, dict):
        payload = source
        origin = str(source.get("reference_identity") or source.get("path") or "manifest")
    else:
        file = Path(source)
        payload = json.loads(file.read_text(encoding="utf-8"))
        origin = str(file)
    contigs = payload.get("contigs") or payload.get("chromosomes") or {}
    table: dict[str, int] = {}
    if isinstance(contigs, dict):
        table = {str(name): int(length) for name, length in contigs.items()}
    elif isinstance(contigs, list):
        for row in contigs:
            table[str(row["name"])] = int(row["length"])
    meta = {
        "reference_identity": payload.get("reference_identity") or origin,
        "genome_assembly": canonical_assembly(str(payload.get("genome_assembly") or "")) or (
            str(payload.get("genome_assembly")).strip() if payload.get("genome_assembly") else None
        ),
        "path": origin,
    }
    stated = payload.get("genome_assembly")
    if stated and canonical_assembly(str(stated)) is None:
        meta["genome_assembly_unparsed"] = str(stated)
        meta["genome_assembly"] = None
    return table, meta


def _iter_text(path: Path) -> Iterator[str]:
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            yield line


def _looks_like_contig(token: str) -> bool:
    if _primary_bare(token) or _is_mito(token):
        return True
    if token.startswith("chr") or token.startswith("KI") or token.startswith("GL"):
        return True
    if any(mark in token for mark in ("_alt", "_random", "chrUn", "decoy")):
        return True
    return False


def _fimo_columns(header: list[str]) -> tuple[int, int, int] | None:
    lowered = [item.strip().lower() for item in header]
    if "sequence_name" in lowered and "start" in lowered and "stop" in lowered:
        return lowered.index("sequence_name"), lowered.index("start"), lowered.index("stop")
    if "chrom" in lowered and "start" in lowered and ("end" in lowered or "stop" in lowered):
        end_key = "end" if "end" in lowered else "stop"
        return lowered.index("chrom"), lowered.index("start"), lowered.index(end_key)
    return None


def validate_inputs(
    *,
    genome: str | None = None,
    genome_confirmation: str | None = None,
    bam: str | None = None,
    beds: list[dict[str, Any]] | None = None,
    peaks: str | None = None,
    peaks_origin: str = "user",
    fai: str | None = None,
    fasta: str | None = None,
    chrom_sizes: str | None = None,
    fimo: str | None = None,
    manifest: dict[str, Any] | str | None = None,
    caller: str | None = None,
    caller_profile: dict[str, Any] | None = None,
    requested_chromosomes: list[str] | str | None = None,
    require_reference: bool = False,
    preloaded_catalogs: list[tuple[str, str, dict[str, int]]] | None = None,
) -> dict[str, Any]:
    """Validate chromosome identity, lengths, and coordinates across inputs.

    ``genome_confirmation`` is recorded as given. This function does not change
    ``inferred`` or ``missing`` into ``confirmed``, and it does not fill a
    missing genome with hg38.
    """
    profile = caller_chromosome_profile(caller, caller_profile)
    stated = canonical_assembly(genome)
    confirmation = genome_confirmation if genome_confirmation in {"confirmed", "inferred", "missing"} else (
        "confirmed" if stated and genome_confirmation is None else "missing"
    )
    if not stated:
        confirmation = "missing" if genome_confirmation != "inferred" else "inferred"

    sources: list[dict[str, Any]] = []
    catalogs: list[tuple[str, dict[str, int]]] = []
    warnings: list[str] = []
    block_reasons: list[str] = []
    mismatches: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    collisions: list[dict[str, Any]] = []
    alias_rows: list[dict[str, Any]] = []
    length_rows: list[dict[str, Any]] = []
    inputs_checked: list[dict[str, Any]] = []
    coordinate_failed: list[dict[str, Any]] = []
    coordinate_counts = {"checked": 0, "passed": 0, "failed": 0}
    systems: set[str] = set()

    def remember_source(kind: str, path: str, table: dict[str, int] | None, detail: str) -> None:
        sources.append({
            "kind": kind,
            "path": path,
            "contigs": None if table is None else len(table),
            "detail": detail,
        })

    def add_catalog(kind: str, path: str, table: dict[str, int]) -> None:
        catalogs.append((f"{kind}:{path}", table))
        remember_source(kind, path, table, "length table")
        inputs_checked.append({"kind": kind, "path": path, "readable": True, "contigs": len(table)})

    if fasta and not fai:
        side = Path(str(fasta) + ".fai")
        if side.is_file():
            fai = str(side)
        elif str(fasta).endswith(".fai"):
            fai = fasta
    if fai:
        try:
            add_catalog("fasta_fai", str(fai), read_fasta_fai(fai))
        except (OSError, ValueError) as exc:
            block_reasons.append(f"FASTA index unreadable: {fai} ({exc})")
            inputs_checked.append({"kind": "fasta_fai", "path": str(fai), "readable": False})
    if chrom_sizes:
        try:
            add_catalog("chrom_sizes", str(chrom_sizes), read_chrom_sizes(chrom_sizes))
        except (OSError, ValueError) as exc:
            block_reasons.append(f"chrom.sizes unreadable: {chrom_sizes} ({exc})")
            inputs_checked.append({"kind": "chrom_sizes", "path": str(chrom_sizes), "readable": False})
    manifest_assembly = None
    manifest_identity = None
    bam_table: dict[str, int] | None = None
    if preloaded_catalogs:
        for kind, path, table in preloaded_catalogs:
            copied = dict(table)
            add_catalog(kind, str(path), copied)
            if kind == "bam_header":
                bam_table = copied
    else:
        if fasta and not fai:
            side = Path(str(fasta) + ".fai")
            if side.is_file():
                fai = str(side)
            elif str(fasta).endswith(".fai"):
                fai = fasta
        if fai:
            try:
                add_catalog("fasta_fai", str(fai), read_fasta_fai(fai))
            except (OSError, ValueError) as exc:
                block_reasons.append(f"FASTA index unreadable: {fai} ({exc})")
                inputs_checked.append({"kind": "fasta_fai", "path": str(fai), "readable": False})
        if chrom_sizes:
            try:
                add_catalog("chrom_sizes", str(chrom_sizes), read_chrom_sizes(chrom_sizes))
            except (OSError, ValueError) as exc:
                block_reasons.append(f"chrom.sizes unreadable: {chrom_sizes} ({exc})")
                inputs_checked.append({"kind": "chrom_sizes", "path": str(chrom_sizes), "readable": False})
        if manifest:
            try:
                table, meta = read_manifest(manifest)
                manifest_assembly = meta.get("genome_assembly")
                manifest_identity = meta.get("reference_identity")
                add_catalog("manifest", str(meta.get("path")), table)
                if meta.get("genome_assembly_unparsed"):
                    warnings.append(
                        "manifest genome_assembly is not a supported build and was not used: "
                        + str(meta["genome_assembly_unparsed"])
                    )
            except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                block_reasons.append(f"reference manifest unreadable ({exc})")
        if bam:
            bam_path = Path(bam)
            if bam_path.is_file():
                try:
                    bam_table = read_bam_header(bam_path)
                    add_catalog("bam_header", str(bam_path), bam_table)
                except (OSError, ValueError) as exc:
                    block_reasons.append(f"BAM header unreadable: {bam_path} ({exc})")
                    inputs_checked.append({"kind": "bam", "path": str(bam_path), "readable": False})
            else:
                inputs_checked.append({"kind": "bam", "path": str(bam_path), "readable": False})
                warnings.append(f"BAM is not readable on this host: {bam_path}")

    reference: dict[str, int | None] = {}
    for _label, table in catalogs:
        if _label.startswith("bam_header:") and any(not item[0].startswith("bam_header:") for item in catalogs):
            continue
        for name, length in table.items():
            reference.setdefault(name, length)
    # Prefer FASTA / chrom.sizes / manifest as the reference catalog. A BAM
    # header is the catalog only when no external reference table was loaded.
    external = [table for label, table in catalogs if not label.startswith("bam_header:")]
    if external:
        reference = {}
        for table in external:
            for name, length in table.items():
                reference.setdefault(name, length)

    for kind, path, table in ((label.split(":", 1)[0], label.split(":", 1)[1], table) for label, table in catalogs):
        dup = _duplicate_names(path, kind)
        collisions.extend(dup)
        for row in dup:
            block_reasons.append(f"{path}: duplicate contig {row['names'][0]}")
        for row in catalog_collisions(table):
            collisions.append({**row, "path": path, "kind": kind})
            block_reasons.append(
                f"{path}: unsafe chromosome alias collision ({', '.join(row['names'])})"
            )

    length_by_identity: dict[str, list[dict[str, Any]]] = {}
    seen_identity_names: dict[str, set[str]] = {}

    def note_length(identity: str, length: int | None, name: str, source: str) -> None:
        if length is None:
            return
        length_by_identity.setdefault(identity, [])
        bucket = length_by_identity[identity]
        if not any(item["length"] == length and item["source"] == source for item in bucket):
            bucket.append({"length": int(length), "source": source, "contig": name})
        seen_identity_names.setdefault(identity, set()).add(name)

    for label, table in catalogs:
        for name, length in table.items():
            resolved = resolve_contig(name, genome=stated, catalog=reference or table)
            _collect_resolution(
                resolved, source=label, alias_rows=alias_rows,
                unresolved=unresolved, ambiguous=ambiguous,
            )
            if resolved["status"] == "resolved" and resolved["identity"]:
                note_length(resolved["identity"], length, name, label)

    interval_inputs: list[dict[str, Any]] = []
    for item in beds or []:
        interval_inputs.append(item)
    if peaks:
        interval_inputs.append({"path": peaks, "role": "peaks", "origin": peaks_origin, "system": "bed"})
    if fimo:
        interval_inputs.append({"path": fimo, "role": "fimo", "origin": "fimo", "system": "fimo"})

    file_identities: dict[str, set[str]] = {}
    for item in interval_inputs:
        path = Path(str(item.get("path") or ""))
        role = str(item.get("role") or "bed")
        origin = str(item.get("origin") or peaks_origin)
        system = "fimo_1based_inclusive" if item.get("system") == "fimo" or role == "fimo" else "bed_half_open"
        line_source = item.get("lines")
        if line_source is None and not path.is_file():
            inputs_checked.append({"kind": role, "path": str(path), "readable": False, "origin": origin})
            warnings.append(f"{role} file is not readable on this host: {path}")
            continue
        systems.add(system)
        if line_source is None:
            before = path.stat().st_mtime_ns
        identities, failures, checked, passed = _stream_intervals(
            path,
            genome=stated,
            catalog=reference,
            system=system,
            unresolved=unresolved,
            ambiguous=ambiguous,
            alias_rows=alias_rows,
            collisions=collisions,
            block_reasons=block_reasons,
            lines=line_source,
        )
        if line_source is None:
            after = path.stat().st_mtime_ns
            if before != after:
                block_reasons.append(f"{path} changed while it was being read")
        coordinate_counts["checked"] += checked
        coordinate_counts["passed"] += passed
        coordinate_counts["failed"] += len(failures)
        coordinate_failed.extend(failures[:_EXAMPLE_CAP])
        file_identities[str(path)] = identities
        inputs_checked.append({
            "kind": role,
            "path": str(path),
            "readable": True,
            "origin": origin,
            "coordinate_system": system,
            "identities": len(identities),
        })
        remember_source(role, str(path), None, f"{origin}; {system}; streamed")

    for identity, rows in length_by_identity.items():
        lengths = sorted({int(row["length"]) for row in rows})
        record = {"identity": identity, "lengths": rows, "agree": len(lengths) == 1}
        length_rows.append(record)
        if len(lengths) > 1:
            shown = ", ".join(
                f"{row['length']} from {row['source']} ({row['contig']})" for row in rows[:6]
            )
            reason = f"length conflict for {identity}: {shown}"
            block_reasons.append(reason)
            mismatches.append({"kind": "length", "identity": identity, "detail": reason, "lengths": rows})

    inferred, inference_conflicts = _infer_assembly(length_by_identity, stated, manifest_assembly)
    for row in inference_conflicts:
        mismatches.append(row)
        block_reasons.append(str(row["detail"]))
    if genome and str(genome).strip() and stated is None:
        inferred = None

    observed_assembly = stated or inferred
    if confirmation != "confirmed":
        observed_confirmation = "inferred" if inferred else confirmation
    else:
        observed_confirmation = "confirmed"
    if not stated and not inferred:
        observed_assembly = None
        observed_confirmation = "missing"

    reference_identity = manifest_identity
    if reference_identity is None:
        for row in sources:
            if row["kind"] in {"fasta_fai", "chrom_sizes", "manifest", "bam_header"} and row.get("contigs"):
                reference_identity = row["path"]
                break

    catalog_loaded = bool(reference) or bam_table is not None
    critical_unresolved = [row for row in unresolved if row.get("critical", True)]
    if critical_unresolved:
        for row in critical_unresolved[:_EXAMPLE_CAP]:
            block_reasons.append(
                f"{row.get('path') or 'input'}: unresolved contig {row['original_name']}"
                + (f" ({row.get('reason')})" if row.get("reason") else "")
            )
    if ambiguous:
        for row in ambiguous[:_EXAMPLE_CAP]:
            block_reasons.append(
                f"{row.get('path') or 'input'}: ambiguous chromosome alias {row['original_name']}"
                + (f" ({row.get('reason')})" if row.get("reason") else "")
            )

    requested = _split_requested(requested_chromosomes)
    if requested and catalog_loaded:
        requested_ids = set()
        for name in requested:
            resolved = resolve_contig(name, genome=stated or inferred, catalog=reference)
            if resolved["status"] == "resolved":
                requested_ids.add(resolved["identity"])
        present_ids = set(length_by_identity) | set().union(*file_identities.values()) if file_identities else set(length_by_identity)
        extra = []
        for path, identities in file_identities.items():
            for identity in identities:
                if identity not in requested_ids and not str(identity).startswith("contig:"):
                    extra.append(identity)
        if extra:
            warnings.append(
                "inputs include chromosomes outside the requested subset: "
                + ", ".join(sorted(set(extra))[:12])
            )

    assay_identities: set[str] = set()
    for identities in file_identities.values():
        assay_identities |= identities
    if bam_table:
        for name in bam_table:
            resolved = resolve_contig(name, genome=stated or inferred, catalog=reference or bam_table)
            if resolved["status"] == "resolved" and resolved.get("identity"):
                assay_identities.add(str(resolved["identity"]))
    if (profile["require_chromosomes"] or profile["require_all_chromosomes"]) and assay_identities:
        needed: set[str] = set()
        for name in profile["require_chromosomes"]:
            resolved = resolve_contig(name, genome=stated or inferred, catalog=reference)
            if resolved["status"] != "resolved":
                block_reasons.append(
                    f"caller {caller or 'profile'} requires chromosome {name}, which did not resolve"
                )
            else:
                needed.add(str(resolved["identity"]))
        if profile["require_all_chromosomes"] and stated:
            for bare in sorted(_PRIMARY[stated], key=lambda item: (len(item), item)):
                needed.add(f"primary:{bare}")
        missing = sorted(identity for identity in needed if identity not in assay_identities)
        if missing:
            block_reasons.append(
                f"caller {caller or 'profile'} chromosome profile requires {', '.join(missing[:12])}"
            )

    readable_assay = [
        row for row in inputs_checked
        if row.get("readable") and row["kind"] in {"bam", "peaks", "bed", "fimo", "footprints"}
    ]
    if require_reference and readable_assay and not catalog_loaded:
        block_reasons.append(
            "reference compatibility is not confirmed: no FASTA index, chrom.sizes, "
            "BAM @SQ lengths, or reference manifest was loaded"
        )
    elif readable_assay and not catalog_loaded:
        warnings.append("reference length table was not loaded; coordinate bounds were not confirmed")

    if observed_assembly is None:
        warnings.append("genome assembly is missing and was not defaulted to hg38")
    if stated is None and genome and str(genome).strip():
        block_reasons.append(
            f"genome {genome!r} is not a supported assembly and was not treated as hg38"
        )

    # Names alone never count as an assembly.
    if not length_rows and stated is None and not manifest_assembly:
        if any(row.get("readable") for row in inputs_checked):
            warnings.append("chromosome names alone were not treated as a reference assembly")

    deduped_blocks = list(dict.fromkeys(block_reasons))
    if deduped_blocks:
        status = "BLOCKED"
    elif warnings:
        status = "WARNING"
    else:
        status = "PASS"

    return {
        "status": status,
        "execution_gate": "block" if status == "BLOCKED" else "allow",
        "genome_assembly": observed_assembly,
        "genome_confirmation": observed_confirmation,
        "reference_identity": reference_identity,
        "inputs_checked": inputs_checked,
        "chromosome_aliases_resolved": _cap(alias_rows),
        "chromosome_alias_count": len(alias_rows),
        "chromosome_renames": _rename_pairs(alias_rows),
        "chromosome_lengths_checked": _cap(length_rows),
        "chromosome_length_count": len(length_rows),
        "coordinate_checks": {**coordinate_counts, "systems": sorted(systems), "failures": coordinate_failed},
        "unresolved_contigs": _cap(unresolved),
        "ambiguous_aliases": _cap(ambiguous),
        "collisions": _cap(collisions),
        "mismatches": mismatches,
        "warnings": warnings,
        "block_reasons": deduped_blocks,
        "source_provenance": sources,
        "caller_profile": profile,
        "peaks_origin": peaks_origin if peaks else None,
        "cache": cache_stats(),
    }


def validate_generated_peaks(
    peaks: str,
    *,
    genome: str | None = None,
    genome_confirmation: str | None = None,
    bam: str | None = None,
    fai: str | None = None,
    fasta: str | None = None,
    chrom_sizes: str | None = None,
    manifest: dict[str, Any] | str | None = None,
    caller: str | None = None,
    caller_profile: dict[str, Any] | None = None,
    require_reference: bool = True,
) -> dict[str, Any]:
    """Run the same gate on a peak file produced by MACS2 or an internal caller."""
    report = validate_inputs(
        genome=genome,
        genome_confirmation=genome_confirmation,
        bam=bam,
        peaks=peaks,
        peaks_origin="macs2",
        fai=fai,
        fasta=fasta,
        chrom_sizes=chrom_sizes,
        manifest=manifest,
        caller=caller,
        caller_profile=caller_profile,
        require_reference=require_reference,
    )
    report["peaks_origin"] = "macs2"
    return report


def execution_allowed(report: dict[str, Any]) -> bool:
    return report.get("execution_gate") == "allow" and report.get("status") in {"PASS", "WARNING"}


def _cap(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) <= _EXAMPLE_CAP:
        return rows
    return rows[:_EXAMPLE_CAP]


def _rename_pairs(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Every rename the decision made. The example list above is display-only."""
    pairs: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        original = str(row.get("original_name") or "")
        canonical = str(row.get("canonical_name") or "")
        if not original or original == canonical or original in seen:
            continue
        seen.add(original)
        pairs.append({"original_name": original, "canonical_name": canonical})
    return pairs


def _split_requested(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def _duplicate_names(path: str, kind: str) -> list[dict[str, Any]]:
    """Duplicate contig names in a length file. Cached tables already collapsed them."""
    file = Path(path)
    if not file.is_file():
        return []
    seen: set[str] = set()
    dups: list[dict[str, Any]] = []
    try:
        lines: Iterable[str]
        if kind == "bam_header":
            lines = _header_text(file).splitlines()
        else:
            lines = _iter_text(file)
        for line in lines:
            name = None
            if kind == "bam_header":
                if not line.startswith("@SQ"):
                    continue
                for item in line.split("\t")[1:]:
                    if item.startswith("SN:"):
                        name = item[3:]
            else:
                parts = line.split()
                if len(parts) >= 2 and not line.startswith("#"):
                    name = parts[0]
            if not name:
                continue
            if name in seen:
                dups.append({
                    "identity": None,
                    "names": [name, name],
                    "path": path,
                    "kind": kind,
                    "reason": f"duplicate contig {name}",
                })
            seen.add(name)
    except (OSError, ValueError):
        return dups
    return dups


def _collect_resolution(
    resolved: dict[str, Any],
    *,
    source: str,
    alias_rows: list[dict[str, Any]],
    unresolved: list[dict[str, Any]],
    ambiguous: list[dict[str, Any]],
) -> None:
    row = {**resolved, "path": source}
    if resolved["status"] == "resolved":
        if resolved["original_name"] != resolved["canonical_name"] or resolved["how"] != "reference_exact":
            alias_rows.append(row)
        else:
            alias_rows.append(row)
    elif resolved["status"] == "ambiguous":
        ambiguous.append(row)
    else:
        unresolved.append({**row, "critical": True})


def _stream_intervals(
    path: Path,
    *,
    genome: str | None,
    catalog: dict[str, int | None],
    system: str,
    unresolved: list[dict[str, Any]],
    ambiguous: list[dict[str, Any]],
    alias_rows: list[dict[str, Any]],
    collisions: list[dict[str, Any]],
    block_reasons: list[str],
    lines: Iterable[str] | None = None,
) -> tuple[set[str], list[dict[str, Any]], int, int]:
    identities: set[str] = set()
    by_identity: dict[str, str] = {}
    seen_alias: set[tuple[str, str]] = set()
    failures: list[dict[str, Any]] = []
    checked = 0
    passed = 0
    fimo_cols: tuple[int, int, int] | None = None
    header_seen = False
    source = lines if lines is not None else _iter_text(path)
    for line_no, line in enumerate(source, start=1):
        text = line.strip()
        if not text or text.startswith(("#", "track", "browser")):
            continue
        parts = text.split("\t") if "\t" in text else text.split()
        if system == "fimo_1based_inclusive" and not header_seen:
            header_seen = True
            mapped = _fimo_columns(parts)
            if mapped:
                fimo_cols = mapped
                continue
        if system == "fimo_1based_inclusive":
            chrom, start_s, end_s = _fimo_fields(parts, fimo_cols)
        else:
            if len(parts) < 3:
                _fail(failures, block_reasons, path, line_no, parts[0] if parts else "", None, None,
                      "fewer than 3 BED fields")
                checked += 1
                continue
            chrom, start_s, end_s = parts[0], parts[1], parts[2]
        if chrom is None:
            _fail(failures, block_reasons, path, line_no, "", None, None, "chromosome column missing")
            checked += 1
            continue
        try:
            start = int(start_s)
            end = int(end_s)
        except (TypeError, ValueError):
            _fail(failures, block_reasons, path, line_no, chrom, None, None, "start or end is not an integer")
            checked += 1
            continue
        checked += 1
        if system == "bed_half_open":
            if start < 0:
                _fail(failures, block_reasons, path, line_no, chrom, start, end, "start is negative")
                continue
            if end <= start:
                _fail(failures, block_reasons, path, line_no, chrom, start, end, "end is not greater than start")
                continue
        else:
            if start < 1:
                _fail(failures, block_reasons, path, line_no, chrom, start, end, "FIMO start is below 1")
                continue
            if end < start:
                _fail(failures, block_reasons, path, line_no, chrom, start, end, "FIMO end is before start")
                continue
        resolved = resolve_contig(chrom, genome=genome, catalog=catalog)
        if resolved["status"] != "resolved":
            row = {**resolved, "path": str(path), "critical": True}
            if resolved["status"] == "ambiguous":
                ambiguous.append(row)
            else:
                unresolved.append(row)
            _fail(
                failures, block_reasons, path, line_no, chrom, start, end,
                resolved.get("reason") or resolved["status"],
            )
            continue
        identity = str(resolved["identity"])
        previous = by_identity.get(identity)
        if previous and previous != chrom:
            collisions.append({
                "identity": identity,
                "names": [previous, chrom],
                "path": str(path),
                "reason": "normalized names collide in one file",
            })
            block_reasons.append(
                f"{path}: chromosome alias collision {previous} and {chrom} both resolve to {identity}"
            )
        by_identity.setdefault(identity, chrom)
        identities.add(identity)
        alias_key = (chrom, str(resolved.get("canonical_name")))
        if alias_key not in seen_alias:
            seen_alias.add(alias_key)
            alias_rows.append({**resolved, "path": str(path)})
        length = catalog.get(resolved["canonical_name"])
        if length is None and resolved["original_name"] in catalog:
            length = catalog.get(resolved["original_name"])
        if length is not None and end > int(length):
            _fail(
                failures, block_reasons, path, line_no, chrom, start, end,
                f"end exceeds chromosome length {length}",
            )
            continue
        if length is None and catalog:
            _fail(
                failures, block_reasons, path, line_no, chrom, start, end,
                "chromosome length is unknown",
            )
            continue
        passed += 1
    return identities, failures, checked, passed


def _fimo_fields(
    parts: list[str],
    columns: tuple[int, int, int] | None,
) -> tuple[str | None, str | None, str | None]:
    if columns:
        chrom_i, start_i, end_i = columns
        if max(chrom_i, start_i, end_i) >= len(parts):
            return None, None, None
        return parts[chrom_i], parts[start_i], parts[end_i]
    if len(parts) >= 5 and _looks_like_contig(parts[2]) and not _looks_like_contig(parts[0]):
        return parts[2], parts[3], parts[4]
    if len(parts) >= 3 and _looks_like_contig(parts[0]):
        return parts[0], parts[1], parts[2]
    return None, None, None


def _fail(
    failures: list[dict[str, Any]],
    block_reasons: list[str],
    path: Path,
    line_no: int,
    chrom: str,
    start: int | None,
    end: int | None,
    reason: str,
) -> None:
    if len(failures) < _EXAMPLE_CAP:
        failures.append({
            "path": str(path),
            "line": line_no,
            "contig": chrom,
            "start": start,
            "end": end,
            "reason": reason,
        })
        coord = ""
        if start is not None and end is not None:
            coord = f" {start}-{end}"
        block_reasons.append(f"{path}:{line_no} contig {chrom}{coord}: {reason}")


def _infer_assembly(
    length_by_identity: dict[str, list[dict[str, Any]]],
    stated: str | None,
    manifest_assembly: str | None,
) -> tuple[str | None, list[dict[str, Any]]]:
    observed: dict[str, int] = {}
    for identity, rows in length_by_identity.items():
        lengths = {int(row["length"]) for row in rows}
        if len(lengths) != 1:
            continue
        if identity == "mito":
            observed["M"] = next(iter(lengths))
        elif identity.startswith("primary:"):
            observed[identity.split(":", 1)[1]] = next(iter(lengths))
    conflicts: list[dict[str, Any]] = []
    matches = []
    for build, table in _KNOWN_LENGTHS.items():
        compared = {key: observed[key] for key in observed if key in table}
        if not compared:
            continue
        if all(table[key] == length for key, length in compared.items()):
            matches.append(build)
        elif stated == build or manifest_assembly == build:
            for key, length in compared.items():
                if table[key] != length:
                    conflicts.append({
                        "kind": "assembly",
                        "identity": "mito" if key == "M" else f"primary:{key}",
                        "detail": (
                            f"assembly conflict: {build} {key} length is {table[key]}, "
                            f"observed {length}"
                        ),
                        "length": length,
                        "expected": table[key],
                    })
    if stated and manifest_assembly and stated != manifest_assembly:
        conflicts.append({
            "kind": "assembly",
            "detail": f"assembly conflict: genome {stated} does not match manifest {manifest_assembly}",
        })
    if stated and stated not in matches and observed and not conflicts:
        # Stated build has no overlapping known chromosome. Do not invent a conflict
        # from chromosomes this table does not record.
        pass
    if len(matches) == 1 and stated and matches[0] != stated:
        conflicts.append({
            "kind": "assembly",
            "detail": f"assembly conflict: lengths match {matches[0]}, not stated {stated}",
        })
    inferred = matches[0] if len(matches) == 1 else None
    if manifest_assembly and inferred and not stated and manifest_assembly != inferred:
        conflicts.append({
            "kind": "assembly",
            "detail": (
                f"assembly conflict: lengths match {inferred}, "
                f"manifest records {manifest_assembly}"
            ),
        })
    if len(matches) > 1 and stated is None:
        return None, conflicts
    if stated:
        return stated, conflicts
    return inferred, conflicts


def style_alias_issues(
    alignment_names: list[str],
    peak_names: list[str],
    *,
    alignment_lengths: dict[str, int] | None = None,
    genome: str | None = None,
    fasta_names: list[str] | None = None,
) -> list[dict[str, str]]:
    """Replace a prefix-only style error when the names are legal aliases.

    Returns issue dicts for names that do not resolve. An empty list means the
    style difference is a legal alias, or there was nothing to compare.
    """
    issues: list[dict[str, str]] = []
    catalog: dict[str, int | None] = {}
    for name, length in (alignment_lengths or {}).items():
        catalog[name] = length
    for name in alignment_names:
        catalog.setdefault(name, catalog.get(name))
    assembly = canonical_assembly(genome)
    if peak_names and catalog:
        for name in peak_names:
            resolved = resolve_contig(name, genome=assembly, catalog=catalog)
            if resolved["status"] != "resolved":
                issues.append({
                    "severity": "error",
                    "field": "chromosome_compatibility",
                    "message": (
                        f"peak contig {name} is {resolved['status']} against the alignment "
                        f"({resolved.get('reason') or 'no alias'}). "
                        "Explain this mismatch and ask the user."
                    ),
                })
    if fasta_names and catalog:
        for name in fasta_names:
            resolved = resolve_contig(name, genome=assembly, catalog=catalog)
            if resolved["status"] != "resolved":
                issues.append({
                    "severity": "error",
                    "field": "reference",
                    "message": (
                        f"reference contig {name} is {resolved['status']} against the alignment "
                        f"({resolved.get('reason') or 'no alias'}). "
                        "Explain this mismatch and ask the user."
                    ),
                })
    return issues
