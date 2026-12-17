"""Find and normalize a GWAS phenotype table from a file or a directory.

A path is read on the machine that will run the job. Local files use this
process. A path that is not on this machine is stat'ed and read through the
execution-host probe in ``phenotype_table``. A directory is not treated as a
table just because it exists, and a file is not treated as a table because of
its name.
"""

from __future__ import annotations

import csv
import io
import re
import shlex
from pathlib import Path
from typing import Any

import yaml

from .phenotype_table import (
    apptainer_path_visible,
    execution_host_head_command,
    load_execution_phenotype_table,
    load_phenotype_table,
    probe_execution_host_file,
    read_execution_host_head,
    resolve_phenotype_request,
)

_SKIP_SUFFIXES = {
    ".bam", ".bai", ".cram", ".crai", ".bw", ".bigwig", ".bedgraph",
    ".png", ".pdf", ".svg", ".sif", ".md5", ".sha256", ".log", ".sh",
    ".py", ".fastq", ".fq", ".fa", ".fasta", ".fai", ".tbi", ".csi",
    ".narrowpeak", ".broadpeak", ".bb", ".hic",
}

_TRAIT_KEYS = ("trait_id", "phenotype_id", "phenotype", "trait")
_NAME_KEYS = ("phenotype_name", "trait_name", "label", "name")
_DESC_KEYS = ("description", "trait_description", "trait_desc")
_N_KEYS = ("gwas_n", "sample_size", "n", "n_samples", "n_complete_samples")
_ANC_KEYS = ("ancestry", "population", "pop")
_GENOME_KEYS = ("genome", "genome_build", "assembly", "build")
_SUM_KEYS = ("sumstats", "sumstats_path", "sumstats_file", "gwas", "gwas_file", "path")
_PIP_KEYS = ("pip_bed", "pip", "pip_path", "susie_pip")
_COLUMN_ROLES = (
    ("snp_col", ("hm_rsid", "rsid", "rs_id", "snp", "variant_id", "markername", "snpid", "id")),
    ("a1_col", ("hm_effect_allele", "effect_allele", "a1", "allele1", "alt", "ea")),
    ("a2_col", ("hm_other_allele", "other_allele", "a2", "allele2", "ref", "nea")),
    ("beta_col", ("hm_beta", "beta", "effect", "log_odds")),
    ("p_col", ("p_value", "pvalue", "pval", "p")),
    ("frq_col", ("hm_effect_allele_frequency", "effect_allele_frequency", "eaf",
                 "alt_freq", "a1_freq", "frq", "maf", "af")),
    ("chr_col", ("hm_chrom", "chromosome", "chrom", "chr")),
    ("pos_col", ("hm_pos", "base_pair_location", "position", "bp", "pos")),
    ("n_col", ("n_complete_samples", "n_samples", "n_total", "neff", "n_eff", "sample_size", "n")),
    ("n_cas_col", ("n_cases", "ncas", "n_case")),
    ("n_con_col", ("n_controls", "ncon", "n_con")),
)
_TABLE_COLUMNS = ("snp_col", "a1_col", "a2_col", "frq_col", "beta_col", "p_col")
_GENERIC_NAME = {
    "sumstats", "gwas", "results", "result", "data", "all", "combined", "subset",
    "ss", "stats", "summary", "statistics", "assoc", "association", "imputed",
    "formatted", "harmonised", "harmonized", "both", "sex", "sexes", "eur",
    "meta", "analysis", "output", "file", "table", "release", "public", "full",
    "raw", "qc", "variant", "variants", "ukb", "ukbb",
}
_GCST = re.compile(r"(?i)(?<![A-Za-z0-9])(GCST\d{3,})(?![A-Za-z0-9])")


class PhenotypeNeedsInput(ValueError):
    """The path was read, but the table cannot be chosen without the user."""

    def __init__(self, message: str, *, questions: list[str],
                 candidates: list[str] | None = None,
                 missing_fields: list[str] | None = None):
        super().__init__(message)
        self.questions = list(questions)
        self.candidates = list(candidates or [])
        self.missing_fields = list(missing_fields or [])


def resolve_execution_phenotypes(
    phenotype_table: str | None,
    phenotypes: Any = None,
    *,
    mode: str,
    container_runtime: str,
    binds: list[str] | None,
    executor: Any,
    ssh_host: str,
    container_image: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Conversation names, a standard table, or a directory/metadata file."""
    named = phenotypes not in (None, "", [])
    if named and not phenotype_table:
        return resolve_phenotype_request(None, phenotypes)
    if named and phenotype_table:
        return resolve_phenotype_request(phenotype_table, phenotypes)
    if not phenotype_table:
        return resolve_phenotype_request(None, phenotypes)
    return discover_phenotype_table(
        phenotype_table,
        mode=mode,
        container_runtime=container_runtime,
        binds=binds,
        executor=executor,
        ssh_host=ssh_host,
        container_image=container_image,
    )


def discover_phenotype_table(
    path: str,
    *,
    mode: str,
    container_runtime: str,
    binds: list[str] | None,
    executor: Any,
    ssh_host: str,
    container_image: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(table_path, records)`` for ``path``.

    A file that already loads as a phenotype table is returned as itself.
    A directory, or a metadata file, is normalized to a table beside the
    source when every required field is present. Ambiguous or incomplete
    inputs raise :class:`PhenotypeNeedsInput`.
    """
    source = str(path).strip()
    if not source:
        raise ValueError("phenotype table path is empty")
    mode_name = str(mode or "").strip().lower()
    check = dict(
        mode=mode, container_runtime=container_runtime, binds=binds,
        executor=executor, ssh_host=ssh_host, container_image=container_image,
    )
    if mode_name == "ssh":
        if not str(ssh_host or "").strip():
            raise ValueError(
                "SSH phenotype read has no ssh_host. "
                "Refusing to read the local filesystem."
            )
        return _discover_remote(source, **check)
    if mode_name != "local":
        raise ValueError(f"phenotype table mode must be local or ssh, got {mode!r}.")
    local = Path(source).expanduser()
    if not local.exists():
        raise ValueError(f"phenotype table not found: {local}")
    return _discover_local(local, **check)


def _load_checked(path: str, *, mode: str, container_runtime: str,
                  binds: list[str] | None, executor: Any, ssh_host: str,
                  container_image: str) -> list[dict[str, Any]]:
    return load_execution_phenotype_table(
        path, mode=mode, container_runtime=container_runtime, binds=binds,
        executor=executor, ssh_host=ssh_host, container_image=container_image,
    )


def _discover_local(local: Path, **check: Any) -> tuple[str, list[dict[str, Any]]]:
    if local.is_file():
        text = _read_head(local, limit=500)
        kind = _classify(local.name, text)
        if kind == "standard":
            rows = _load_checked(str(local), **check)
            return str(local.resolve()), rows
        if kind == "sumstats":
            hint = _hint_from_siblings(local.parent, local.name, _scan_local(local.parent))
            row = _row_from_sumstats(str(local.resolve()), local.name, text, hint)
            _require_trait_ids([row], [str(local.resolve())])
            siblings = {item.name for item in local.parent.iterdir() if item.is_file()}
            return _emit_table(
                local.parent, [row], occupied=local.name, taken=siblings, **check)
        if kind == "metadata":
            siblings = {item.name for item in local.parent.iterdir() if item.is_file()}
            rows = _metadata_rows(local.name, text, local.parent, siblings)
            scanned = _scan_local(local.parent)
            _overlay_rows(rows, {item["name"]: item["text"] for item in scanned})
            _reject_unmatched(rows, [item for item in scanned if item["kind"] == "sumstats"])
            return _emit_table(local.parent, rows, occupied=local.name, taken=siblings, **check)
        raise ValueError(f"not a phenotype table: {local}")
    if local.is_dir():
        return _from_directory(local, _scan_local(local), **check)
    raise ValueError(f"phenotype table is not a regular file: {local}")


def _scan_local(directory: Path) -> list[dict[str, Any]]:
    found = []
    for child in sorted(directory.iterdir(), key=lambda item: item.name):
        if not child.is_file() or child.name.startswith("."):
            continue
        if _skipped_name(child.name):
            found.append({"name": child.name, "path": str(child), "kind": "other", "text": ""})
            continue
        text = _read_head(child, limit=500 if child.stat().st_size <= 2_000_000 else 40)
        found.append({
            "name": child.name,
            "path": str(child),
            "kind": _classify(child.name, text),
            "text": text,
        })
    return found


def _read_head(path: Path, *, limit: int) -> str:
    if path.name.lower().endswith((".gz", ".bgz")):
        import gzip
        try:
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
                return "".join(next(handle, "") for _ in range(limit))
        except OSError:
            return ""
    lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for _ in range(limit):
            line = handle.readline()
            if not line:
                break
            lines.append(line)
    return "".join(lines)


def _skipped_name(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(".bed"):
        return True
    if Path(name).suffix.lower() in _SKIP_SUFFIXES:
        return True
    return any(lower.endswith(suffix + ".gz") or lower.endswith(suffix + ".bgz")
               for suffix in _SKIP_SUFFIXES)


def _rows_for_entries(directory: Path, entries: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Choose one existing table, or the rows a new table should contain."""
    standard = [item for item in entries if item["kind"] == "standard"]
    metadata = [item for item in entries if item["kind"] == "metadata"]
    sumstats = [item for item in entries if item["kind"] == "sumstats"]
    if len(standard) == 1:
        return standard[0]["path"], []
    if len(standard) > 1:
        paths = [item["path"] for item in standard]
        raise PhenotypeNeedsInput(
            "more than one phenotype table is in this directory; say which file to use",
            questions=["Which file is the phenotype table?"],
            candidates=paths,
        )
    if len(metadata) > 1:
        paths = [item["path"] for item in metadata]
        raise PhenotypeNeedsInput(
            "more than one phenotype metadata file is in this directory; say which file to use",
            questions=["Which file describes the phenotypes?"],
            candidates=paths,
        )
    if len(metadata) == 1:
        item = metadata[0]
        siblings = {entry["name"] for entry in entries}
        rows = _metadata_rows(item["name"], item["text"], directory, siblings)
        _overlay_rows(rows, {entry["name"]: entry["text"] for entry in sumstats})
        _reject_unmatched(rows, sumstats)
        return "", rows
    if sumstats:
        rows = [_row_from_sumstats(item["path"], item["name"], item["text"]) for item in sumstats]
        _require_trait_ids(rows, [item["path"] for item in sumstats])
        _require_distinct_traits(rows)
        return "", rows
    raise ValueError(f"no phenotype table or phenotype metadata in {directory}")


def _hint_from_siblings(directory: Path, name: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    metadata = [item for item in entries if item["kind"] == "metadata"]
    if len(metadata) != 1:
        return None
    siblings = {item["name"] for item in entries}
    rows = _metadata_rows(metadata[0]["name"], metadata[0]["text"], directory, siblings)
    for row in rows:
        if Path(str(row.get("sumstats") or "")).name == name:
            return row
    return None


def _overlay_rows(rows: list[dict[str, Any]], texts: dict[str, str]) -> None:
    """Fill sample size and column names from a summary-statistics header.

    Metadata wins when it already recorded a value. Ancestry and genome are
    not read out of variant rows.
    """
    for row in rows:
        text = texts.get(Path(str(row.get("sumstats") or "")).name)
        if not text:
            continue
        profile = _sumstats_profile(text)
        if not profile:
            continue
        if row.get("gwas_n") is None and profile.get("gwas_n") is not None:
            row["gwas_n"] = profile["gwas_n"]
        for key in _TABLE_COLUMNS:
            if profile.get(key) and not row.get(key):
                row[key] = profile[key]


def _reject_unmatched(rows: list[dict[str, Any]], sumstats: list[dict[str, Any]]) -> None:
    missing = _missing_required(rows)
    if "trait_id" in missing:
        raise PhenotypeNeedsInput(
            "phenotype metadata is missing required fields: trait_id",
            questions=["Provide trait_id for each phenotype."],
            missing_fields=["trait_id"],
        )
    referenced = {Path(str(row.get("sumstats") or "")).name for row in rows if row.get("sumstats")}
    unmatched = [item["path"] for item in sumstats if item["name"] not in referenced]
    if any(not row.get("sumstats") for row in rows) and sumstats:
        raise PhenotypeNeedsInput(
            "phenotype metadata does not name the summary-statistics files that are present",
            questions=["Which summary-statistics file belongs to each phenotype?"],
            candidates=[item["path"] for item in sumstats],
            missing_fields=["sumstats"],
        )
    if unmatched:
        raise PhenotypeNeedsInput(
            "phenotype metadata does not match every summary-statistics file",
            questions=["Which phenotype id belongs to each unmatched summary-statistics file?"],
            candidates=unmatched,
            missing_fields=["trait_id"],
        )
    if missing:
        raise PhenotypeNeedsInput(
            "phenotype metadata is missing required fields: " + ", ".join(missing),
            questions=[f"Provide {', '.join(missing)} for each phenotype."],
            missing_fields=missing,
        )


def _require_trait_ids(rows: list[dict[str, Any]], paths: list[str]) -> None:
    missing = [path for row, path in zip(rows, paths) if not row.get("trait_id")]
    if not missing:
        return
    raise PhenotypeNeedsInput(
        "GWAS summary statistics have no phenotype id that can be read from metadata or the file name",
        questions=["Which phenotype id and name belong to each summary-statistics file?"],
        candidates=missing,
        missing_fields=["trait_id"],
    )


def _require_distinct_traits(rows: list[dict[str, Any]]) -> None:
    seen: dict[str, str] = {}
    collisions = []
    for row in rows:
        trait = str(row.get("trait_id") or "")
        path = str(row.get("sumstats") or "")
        if trait in seen:
            collisions.extend([seen[trait], path])
        else:
            seen[trait] = path
    if collisions:
        raise PhenotypeNeedsInput(
            "more than one summary-statistics file resolves to the same phenotype",
            questions=["Which file should be used for each phenotype id?"],
            candidates=collisions,
        )


def _row_from_sumstats(path: str, name: str, text: str,
                       hint: dict[str, Any] | None = None) -> dict[str, Any]:
    profile = _sumstats_profile(text) or {}
    source = hint or {}
    trait = str(source.get("trait_id") or "") or _trait_from_filename(name)
    row: dict[str, Any] = {
        "trait_id": trait,
        "sumstats": path,
        "pip_bed": str(source.get("pip_bed") or ""),
        "gwas_n": source.get("gwas_n") if source.get("gwas_n") is not None else profile.get("gwas_n"),
    }
    for key in ("phenotype_name", "description", "ancestry", "genome"):
        if source.get(key):
            row[key] = source[key]
    for key in _TABLE_COLUMNS:
        if profile.get(key):
            row[key] = profile[key]
    return row


def _trait_from_filename(name: str) -> str:
    """A phenotype id that the file name states on its own.

    A GWAS Catalog accession is accepted. Otherwise the stem must keep at
    least one token that is not a file-format or cohort word. ``gwas_results``
    and a chromosome shard are not phenotype ids.
    """
    accession = _GCST.search(name)
    if accession:
        return accession.group(1).upper()
    stem = name
    for suffix in (".gz", ".bgz", ".tsv", ".txt", ".csv", ".sumstats", ".gwas"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
    tokens = [
        token for token in re.split(r"[._-]+", stem)
        if token and token.lower() not in _GENERIC_NAME
        and not re.fullmatch(r"chr\d+", token, flags=re.IGNORECASE)
        and not token.isdigit()
    ]
    if not tokens or len(tokens) > 3:
        return ""
    if not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,40}", token) for token in tokens):
        return ""
    return "_".join(tokens)


def _sumstats_profile(text: str) -> dict[str, Any] | None:
    header, rows = _header_and_rows(text)
    if not header:
        return None
    found = {_norm(column): column for column in header}
    roles: dict[str, str] = {}
    for role, aliases in _COLUMN_ROLES:
        for alias in aliases:
            if alias in found:
                roles[role] = found[alias]
                break
    if "p_col" not in roles:
        return None
    located = "snp_col" in roles or ("chr_col" in roles and "pos_col" in roles)
    described = any(roles.get(key) for key in ("beta_col", "a1_col", "frq_col", "chr_col"))
    if not located or not described:
        return None
    profile = {key: roles[key] for key in _TABLE_COLUMNS if key in roles}
    sample_n = _constant_int(rows, roles.get("n_col", ""))
    if sample_n is None and roles.get("n_cas_col") and roles.get("n_con_col"):
        cases = _constant_int(rows, roles["n_cas_col"])
        controls = _constant_int(rows, roles["n_con_col"])
        if cases is not None and controls is not None:
            sample_n = cases + controls
    if sample_n is not None:
        profile["gwas_n"] = sample_n
    return profile


def _constant_int(rows: list[dict[str, str]], column: str) -> int | None:
    if not column:
        return None
    values: list[int] = []
    for row in rows:
        raw = str(row.get(column) or "").strip()
        if not raw or raw in {".", "NA", "NaN", "na"}:
            continue
        try:
            values.append(int(float(raw)))
        except ValueError:
            return None
    if not values or len(set(values)) != 1:
        return None
    return values[0]


def _from_directory(directory: Path, entries: list[dict[str, Any]], **check: Any) -> tuple[str, list[dict[str, Any]]]:
    chosen, rows = _rows_for_entries(directory, entries)
    if chosen:
        loaded = _load_checked(chosen, **check)
        return str(Path(chosen).resolve()), loaded
    siblings = {entry["name"] for entry in entries}
    return _emit_table(directory, rows, occupied="", taken=siblings, **check)


def _emit_table(directory: Path, rows: list[dict[str, Any]], *, occupied: str,
                taken: set[str] | None = None, **check: Any) -> tuple[str, list[dict[str, Any]]]:
    missing = _missing_required(rows)
    if missing:
        raise PhenotypeNeedsInput(
            "phenotype metadata is missing required fields: " + ", ".join(missing),
            questions=[f"Provide {', '.join(missing)} for each phenotype."],
            missing_fields=missing,
        )
    used = taken or set()
    name = "phenotype_table.tsv"
    if occupied == name or name in used or (directory / name).exists():
        name = "phenotype_table.mcp.tsv"
    dest = directory / name
    dest.write_text(_render_table(rows), encoding="utf-8")
    loaded = _load_checked(str(dest), **check)
    return str(dest.resolve()), loaded


def _missing_required(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["trait_id", "sumstats"]
    missing: list[str] = []
    if any(not row.get("trait_id") for row in rows):
        missing.append("trait_id")
    if any(not row.get("sumstats") and not row.get("pip_bed") for row in rows):
        missing.append("sumstats")
    return missing


def _render_table(rows: list[dict[str, Any]]) -> str:
    columns = ["trait_id", "sumstats", "pip_bed", "gwas_n"]
    optional = ("phenotype_name", "description", "ancestry", "genome",
                "snp_col", "a1_col", "a2_col", "frq_col", "beta_col", "p_col")
    for key in optional:
        if any(row.get(key) not in (None, "") for row in rows):
            columns.append(key)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, delimiter="\t",
                            lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        out = {key: "" if row.get(key) in (None, "") else row.get(key) for key in columns}
        writer.writerow(out)
    return buffer.getvalue()


def _metadata_rows(name: str, text: str, directory: Path,
                   siblings: set[str]) -> list[dict[str, Any]]:
    document = _document_traits(text)
    if document is not None:
        shared, traits = document
        return [_finish_row(item, directory, shared, siblings) for item in traits]
    return [
        _finish_row(item, directory, {}, siblings)
        for item in _delimited_records(name, text)
    ]


def _finish_row(item: dict[str, Any], directory: Path, shared: dict[str, Any],
                siblings: set[str]) -> dict[str, Any]:
    fields = {_norm(str(key)): key for key in item}
    trait = _field(item, fields, _TRAIT_KEYS)
    row: dict[str, Any] = {
        "trait_id": trait,
        "sumstats": _locate(directory, _field(item, fields, _SUM_KEYS), siblings),
        "pip_bed": _locate(directory, _field(item, fields, _PIP_KEYS), siblings),
        "gwas_n": _integer(_field(item, fields, _N_KEYS) or shared.get("gwas_n")),
    }
    for canon, names, shared_key in (
        ("phenotype_name", _NAME_KEYS, "phenotype_name"),
        ("description", _DESC_KEYS, "description"),
        ("ancestry", _ANC_KEYS, "ancestry"),
        ("genome", _GENOME_KEYS, "genome"),
    ):
        value = _field(item, fields, names) or str(shared.get(shared_key) or "")
        if value:
            row[canon] = value
    return row


def _locate(directory: Path, value: str, siblings: set[str]) -> str:
    """Resolve a data path that the metadata file actually names.

    A basename counts only when that file is in the same directory. An absolute
    path is kept as written. A name that is not there stays empty so the caller
    asks instead of inventing a file.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    if candidate.name not in siblings:
        return ""
    return str(directory / candidate.name)


def _integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).strip()))
    except ValueError:
        return None


def _delimited_records(name: str, text: str) -> list[dict[str, Any]]:
    sample = text.splitlines()
    if not sample:
        raise ValueError(f"phenotype metadata is empty: {name}")
    delimiter = "\t" if "\t" in sample[0] else ","
    reader = csv.DictReader(sample, delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError(f"phenotype metadata has no header: {name}")
    return [dict(row) for row in reader if any((value or "").strip() for value in row.values())]


def _document_traits(text: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "{[":
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
    if not isinstance(data, dict):
        return None
    traits = data.get("traits")
    if not isinstance(traits, list) or not traits or not all(isinstance(item, dict) for item in traits):
        return None
    shared: dict[str, Any] = {}
    discovery = data.get("discovery") if isinstance(data.get("discovery"), dict) else {}
    for source in (discovery, data):
        if not shared.get("gwas_n"):
            raw_n = source.get("n") or source.get("gwas_n") or source.get("sample_size")
            if raw_n not in (None, ""):
                shared["gwas_n"] = raw_n
        if not shared.get("ancestry"):
            ancestry = source.get("ancestry") or source.get("population")
            if ancestry:
                shared["ancestry"] = str(ancestry)
        if not shared.get("genome"):
            genome = source.get("genome") or source.get("genome_build")
            if genome:
                shared["genome"] = str(genome)
    return shared, traits


def _classify(name: str, text: str) -> str:
    if name.lower().endswith(_binary_tail()):
        return "other"
    if not text.strip():
        return "other"
    if _document_traits(text) is not None:
        return "metadata"
    header, rows = _header_and_rows(text)
    if not header:
        return "other"
    norms = [_norm(column) for column in header]
    present = set(norms)
    if _sumstats_profile(text) is not None and not _has_any(present, _TRAIT_KEYS):
        return "sumstats"
    try:
        load_phenotype_table(name, text=text)
    except ValueError:
        standard = False
    else:
        standard = True
    if standard:
        return "standard"
    descriptive = _SUM_KEYS + _PIP_KEYS + _NAME_KEYS + _DESC_KEYS + _N_KEYS + _ANC_KEYS + _GENOME_KEYS
    if _has_any(present, _TRAIT_KEYS) and (_has_any(present, descriptive) or rows):
        return "metadata"
    # A phenotype description that never names the phenotype still has to be
    # reported. Summary statistics were already returned above.
    if _has_any(present, descriptive):
        return "metadata"
    return "other"


def _binary_tail() -> tuple[str, ...]:
    return tuple(sorted(_SKIP_SUFFIXES))


def _header_and_rows(text: str) -> tuple[list[str], list[dict[str, str]]]:
    sample = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("##"):
            continue
        if line.startswith("#"):
            rest = line[1:]
            if "\t" not in rest and rest.count(",") < 2 and len(rest.split()) < 4:
                continue
            line = rest
        sample.append(line)
    if not sample:
        return [], []
    first = sample[0]
    if "\t" in first or first.count(",") >= 2:
        delimiter = "\t" if "\t" in first else ","
        reader = csv.DictReader(sample, delimiter=delimiter)
        if not reader.fieldnames:
            return [], []
        return list(reader.fieldnames), [dict(row) for row in reader]
    header = first.split()
    aliases = {alias for _role, names in _COLUMN_ROLES for alias in names}
    recognized = sum(1 for token in header if _norm(token) in aliases)
    if len(header) < 4 or recognized < 2:
        return [], []
    rows = []
    for line in sample[1:]:
        cells = line.split()
        if len(cells) < len(header):
            continue
        rows.append(dict(zip(header, cells)))
    return header, rows


def _has_any(columns: set[str], names: tuple[str, ...]) -> bool:
    return any(_norm(name) in columns for name in names)


def _field(item: dict[str, Any], fields: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        original = fields.get(_norm(name))
        if original and item.get(original) not in (None, ""):
            return str(item[original]).strip()
    return ""


def _norm(name: str) -> str:
    return str(name).strip().lstrip("#").strip().lower().replace(" ", "_").replace("-", "_")


def _discover_remote(path: str, **check: Any) -> tuple[str, list[dict[str, Any]]]:
    from .executor import is_safe_path

    if not is_safe_path(path):
        raise ValueError(f"Unsafe path rejected: {path}")
    executor = check["executor"]
    ssh_host = check["ssh_host"]
    record = probe_execution_host_file(
        path, executor, ssh_host=ssh_host, read_body=False)
    kind = record.get("kind")
    if kind == "file":
        # A stat-only probe has no body. An executor that already returned the
        # table body is a small phenotype table, and that text is reused.
        text = str(record.get("text") or "") or read_execution_host_head(
            path, executor, lines=40)
        label = Path(path).name
        classified = _classify(label, text)
        parent = str(Path(path).parent)
        if classified == "standard":
            rows = _load_checked(path, **check)
            return path, rows
        if classified in {"metadata", "sumstats"}:
            try:
                entries = _remote_directory(parent, executor)
            except ValueError:
                entries = []
            if classified == "metadata" and entries:
                chosen, rows = _rows_for_entries(Path(parent), entries)
                if chosen:
                    return chosen, _load_checked(chosen, **check)
                return _emit_remote(
                    parent, rows, occupied=label,
                    taken={item["name"] for item in entries}, **check)
            if classified == "sumstats":
                hint = _hint_from_siblings(Path(parent), label, entries)
                row = _row_from_sumstats(path, label, text, hint)
                _require_trait_ids([row], [path])
                taken = {item["name"] for item in entries} or {label}
                return _emit_remote(parent, [row], occupied=label, taken=taken, **check)
            siblings: set[str] = set()
            rows = _metadata_rows(label, text, Path(parent), siblings)
            _reject_unmatched(rows, [])
            return _emit_remote(parent, rows, occupied=label, taken={label}, **check)
        raise ValueError(f"not a phenotype table: {path}")
    if kind == "notfile":
        entries = _remote_directory(path, executor)
        return _from_remote_directory(path, entries, **check)
    from .phenotype_table import _raise_for_probe

    _raise_for_probe(path, ssh_host, record)
    raise ValueError(f"could not validate phenotype table on {ssh_host}: {path}")


def _maybe_apptainer_probe(path: str, **check: Any) -> None:
    image = str(check.get("container_image") or "").strip()
    if check["container_runtime"] != "apptainer" or not image:
        return
    from .phenotype_table import apptainer_file_probe

    probe = check["executor"].run(apptainer_file_probe(path, image=image), timeout=60)
    if not probe.ok:
        detail = (probe.stderr or probe.stdout or f"exit {probe.returncode}").strip()
        raise ValueError(f"phenotype table is not visible inside apptainer: {path} ({detail})")


def _remote_directory(path: str, executor: Any) -> list[dict[str, Any]]:
    from .executor import is_safe_path

    quoted = shlex.quote(path)
    command = f"find {quoted} -maxdepth 1 -mindepth 1 -printf '%y|%s|%f\\n'"
    listed = executor.run(command, timeout=60)
    if not listed.ok:
        detail = (listed.stderr or listed.stdout or "find failed").strip()
        raise ValueError(f"could not list phenotype directory {path}: {detail}")
    entries = []
    for line in (listed.stdout or "").splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3 or parts[0] != "f":
            continue
        name = parts[2].strip()
        if not name or name.startswith("."):
            continue
        child = path.rstrip("/") + "/" + name
        if not is_safe_path(child):
            continue
        if _skipped_name(name):
            entries.append({"name": name, "path": child, "kind": "other", "text": ""})
            continue
        head = executor.run(execution_host_head_command(child, lines=40), timeout=30)
        text = head.stdout or ""
        entries.append({"name": name, "path": child, "kind": _classify(name, text), "text": text})
    return entries


def _from_remote_directory(directory: str, entries: list[dict[str, Any]], **check: Any) -> tuple[str, list[dict[str, Any]]]:
    chosen, rows = _rows_for_entries(Path(directory), entries)
    if chosen:
        return chosen, _load_checked(chosen, **check)
    siblings = {entry["name"] for entry in entries}
    return _emit_remote(directory, rows, occupied="", taken=siblings, **check)


def _emit_remote(directory: str, rows: list[dict[str, Any]], *, occupied: str,
                 taken: set[str] | None = None, **check: Any) -> tuple[str, list[dict[str, Any]]]:
    missing = _missing_required(rows)
    if missing:
        raise PhenotypeNeedsInput(
            "phenotype metadata is missing required fields: " + ", ".join(missing),
            questions=[f"Provide {', '.join(missing)} for each phenotype."],
            missing_fields=missing,
        )
    used = taken or set()
    name = "phenotype_table.mcp.tsv" if occupied == "phenotype_table.tsv" or "phenotype_table.tsv" in used else "phenotype_table.tsv"
    dest = directory.rstrip("/") + "/" + name
    check["executor"].write_file(dest, _render_table(rows))
    loaded = _load_checked(dest, **check)
    return dest, loaded
