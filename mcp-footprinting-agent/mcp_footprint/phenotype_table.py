"""User-supplied phenotype table for LDSC and g-chromVAR.

The table lists phenotypes. It can be a TSV/CSV, or the phenotypes named in
the conversation. Each row may also point at that phenotype's data:
summary statistics, and for g-chromVAR a PIP BED when fine-mapping is already done.
"""

from __future__ import annotations

import base64
import csv
import re
import shlex
from pathlib import Path
from typing import Any, Callable

_NAME_SPLIT = re.compile(r"\s*(?:,|;|\band\b|\bor\b)\s*")

_TRAIT = ("trait_id", "trait", "phenotype")
_SUMSTATS = ("sumstats", "sumstats_path", "path", "gwas")
_N = ("gwas_n", "n", "sample_size", "n_samples")
_PIP = ("pip_bed", "pip")
_COLUMNS = ("snp_col", "a1_col", "a2_col", "frq_col", "beta_col", "p_col")
# Present on a standard table when the user included them. Never required.
_META = {
    "phenotype_name": ("phenotype_name", "trait_name"),
    "description": ("description", "trait_description"),
    "ancestry": ("ancestry", "population"),
    "genome": ("genome", "genome_build", "assembly"),
}


def load_phenotype_table(path: str | Path, *, text: str | None = None) -> list[dict[str, Any]]:
    """Read a TSV/CSV phenotype table. Paths are resolved next to the table.

    ``text`` is the table body when the caller already read it. Without it, the
    file is read from the local filesystem. The server uses
    :func:`load_execution_phenotype_table` so an absolute path that exists only
    on the SSH host is not judged by this machine.
    """
    source = Path(path).expanduser()
    if text is None:
        if not source.is_file():
            raise ValueError(f"phenotype table not found: {source}")
        text = source.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"phenotype table is empty: {source}")
    delimiter = "\t" if "\t" in text.splitlines()[0] else ","
    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError(f"phenotype table has no header: {source}")
    fields = {_norm(name): name for name in reader.fieldnames if name}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line_no, rec in enumerate(reader, start=2):
        trait = _pick(rec, fields, _TRAIT)
        if not trait:
            raise ValueError(f"{source}:{line_no} needs a trait_id column")
        if trait in seen:
            raise ValueError(f"{source}:{line_no} repeats trait_id {trait}")
        seen.add(trait)
        sumstats = _resolve(source, _pick(rec, fields, _SUMSTATS))
        pip = _resolve(source, _pick(rec, fields, _PIP))
        if not sumstats and not pip:
            raise ValueError(
                f"{source}:{line_no} ({trait}) needs sumstats or pip_bed, the phenotype data")
        row: dict[str, Any] = {"trait_id": trait, "sumstats": sumstats, "pip_bed": pip}
        raw_n = _pick(rec, fields, _N)
        if raw_n:
            try:
                row["gwas_n"] = int(float(raw_n))
            except ValueError as exc:
                raise ValueError(f"{source}:{line_no} ({trait}) gwas_n is not an integer") from exc
        else:
            row["gwas_n"] = None
        for key in _COLUMNS:
            value = _pick(rec, fields, (key,))
            if value:
                row[key] = value
        for canon, names in _META.items():
            value = _pick(rec, fields, names)
            if value:
                row[canon] = value
        rows.append(row)
    if not rows:
        raise ValueError(f"phenotype table has no phenotypes: {source}")
    return rows


def _text_field(item: dict[str, Any], fields: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        original = fields.get(_norm(name))
        if original and item.get(original) not in (None, ""):
            return str(item[original]).strip()
    return ""


def _norm(name: str) -> str:
    return name.strip().lower().replace(" ", "_")


def _pick(rec: dict[str, str | None], fields: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        original = fields.get(name.lower())
        if original and rec.get(original):
            return str(rec[original]).strip()
    return ""


def phenotypes_from_conversation(spec: Any) -> list[dict[str, Any]]:
    """Phenotypes the user named in the conversation, without a table file.

    ``"ad, bd, sleep"``, ``"ad, bd, and sleep"``, a list of names, or a list of
    dicts (``trait_id`` plus optional ``sumstats``, ``gwas_n``, ``pip_bed``,
    and column names). Naming the phenotypes is the table. Data paths are
    optional until a run needs them.
    """
    if spec is None:
        return []
    items: list[Any]
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            return []
        items = [part for part in _NAME_SPLIT.split(text) if part.strip()]
    elif isinstance(spec, list):
        items = list(spec)
    else:
        raise ValueError("phenotypes must be a name list or a sentence naming the phenotypes")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(items, start=1):
        row = _conversation_row(item, index)
        if row["trait_id"] in seen:
            raise ValueError(f"repeats phenotype {row['trait_id']}")
        seen.add(row["trait_id"])
        rows.append(row)
    if not rows:
        raise ValueError("name at least one phenotype")
    return rows


def resolve_phenotype_request(
    phenotype_table: str | None = None,
    phenotypes: Any = None,
    *,
    loader: Callable[[str], list[dict[str, Any]]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """A table file, or the phenotypes named in the conversation."""
    named = phenotypes not in (None, "", [])
    if named and phenotype_table:
        raise ValueError(
            "pass either a phenotype table file or the phenotypes named in the conversation")
    if named:
        return "conversation", phenotypes_from_conversation(phenotypes)
    if phenotype_table:
        load = loader or load_phenotype_table
        return str(phenotype_table), load(str(phenotype_table))
    raise ValueError("name the phenotypes in the conversation, or pass phenotype_table=")


_FS_BEGIN = "__YETI_FS_BEGIN__"
_FS_END = "__YETI_FS_END__"
_FS_STATUS = "__YETI_FS_STATUS__"


def apptainer_path_visible(path: str, binds: list[str] | None = None) -> bool:
    """True when an Apptainer job can see ``path`` at the same host location.

    Uses the same parent-directory binds as ``container_exec``. A file whose
    parent is the filesystem root is not mounted: a blanket ``/`` bind is rejected.
    """
    from .runs import bind_dirs_for_paths

    text = str(path or "").strip()
    if not text.startswith("/") or "{" in text:
        return False
    mounts = [str(bind).split(":", 1)[0].rstrip("/") or "/" for bind in (binds or [])]
    mounts.extend(
        item.rstrip("/") or "/"
        for item in bind_dirs_for_paths(list(binds or []), [text])
    )
    target = text.rstrip("/") or "/"
    return any(target == root or target.startswith(root + "/") for root in mounts if root != "/")


def apptainer_file_probe(path: str, *, image: str) -> str:
    """Read-only ``test -f`` of ``path`` inside Apptainer, bind-mounting its parent."""
    parent = str(Path(path).parent)
    return (
        "apptainer exec --bind "
        + shlex.quote(f"{parent}:{parent}:ro")
        + " "
        + shlex.quote(image)
        + " test -f "
        + shlex.quote(path)
    )


def _remote_probe_command(path: str, *, read_body: bool = True) -> str:
    """One remote command: stat, readability, then optionally the table body.

    ``stat`` separates a missing path from a permission error. ``test -f`` and
    ``test -r`` separate a directory from an unreadable regular file. The body
    is base64 between markers so a login banner is not parsed as the table.
    ``read_body=False`` stops after the status line so a large summary-statistics
    file is not copied to the client just to inspect its header.
    """
    quoted = shlex.quote(path)
    body = (
        f"printf '%s\\n' {_FS_BEGIN}; base64 {quoted}; printf '%s\\n' {_FS_END}; "
        if read_body else ""
    )
    return (
        f"if stat_out=$(stat -c '%F|%a|%s' -- {quoted} 2>&1); then "
        f"if test -f {quoted} && test -r {quoted}; then "
        f"printf '%s\\n' \"{_FS_STATUS} file|${{stat_out}}\"; "
        f"{body}"
        f"elif test -f {quoted}; then "
        f"printf '%s\\n' \"{_FS_STATUS} permission|${{stat_out}}\"; "
        f"else printf '%s\\n' \"{_FS_STATUS} notfile|${{stat_out}}\"; fi; "
        f"else printf '%s\\n' \"{_FS_STATUS} ${{stat_out}}\"; fi"
    )


def _status_text(stdout: str) -> str:
    for line in stdout.splitlines():
        if _FS_STATUS in line:
            return line.split(_FS_STATUS, 1)[1].strip()
    return ""


def _decode_table_body(stdout: str, *, ssh_host: str) -> str:
    begin = stdout.find(_FS_BEGIN)
    end = stdout.find(_FS_END)
    if begin < 0 or end < begin:
        raise ValueError(f"could not read phenotype table on {ssh_host}")
    payload = stdout[begin + len(_FS_BEGIN):end].strip()
    try:
        return base64.b64decode(payload).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"could not read phenotype table on {ssh_host}: {exc}") from exc


def _metadata_from_status(status: str) -> dict[str, Any]:
    """``file|regular file|644|123`` or a raw ``stat`` error line."""
    kind = "error"
    file_type = ""
    mode = ""
    size: int | None = None
    detail = status
    parts = status.split("|")
    head = parts[0].strip().lower() if parts else ""
    if head in ("file", "permission", "notfile") and len(parts) >= 4:
        kind = {"file": "file", "permission": "permission", "notfile": "notfile"}[head]
        file_type = parts[1].strip()
        mode = parts[2].strip()
        try:
            size = int(parts[3].strip())
        except ValueError:
            size = None
        detail = ""
    else:
        low = status.lower()
        if "permission denied" in low:
            kind = "permission"
        elif "no such file" in low or low == "missing":
            kind = "missing"
    return {
        "kind": kind,
        "file_type": file_type,
        "mode": mode,
        "size": size,
        "detail": detail,
    }


def _raise_for_probe(path: str, ssh_host: str, meta: dict[str, Any]) -> None:
    kind = meta["kind"]
    if kind == "missing":
        raise ValueError(f"phenotype table not found: {path}")
    if kind == "permission":
        raise ValueError(f"phenotype table is not readable: {path}")
    if kind == "notfile":
        raise ValueError(f"phenotype table is not a regular file: {path}")
    if kind == "connection":
        detail = meta.get("detail") or "ssh failed"
        raise ValueError(f"could not validate phenotype table on {ssh_host}: {detail}")
    detail = meta.get("detail") or "unrecognized filesystem status"
    raise ValueError(f"could not validate phenotype table on {ssh_host}: {detail}")


def _file_type_name(mode: int) -> str:
    """Names that match GNU ``stat -c %F`` for the types this probe reports."""
    import stat as statmod

    if statmod.S_ISREG(mode):
        return "regular file"
    if statmod.S_ISDIR(mode):
        return "directory"
    if statmod.S_ISLNK(mode):
        return "symbolic link"
    if statmod.S_ISFIFO(mode):
        return "fifo"
    if statmod.S_ISSOCK(mode):
        return "socket"
    if statmod.S_ISBLK(mode):
        return "block special file"
    if statmod.S_ISCHR(mode):
        return "character special file"
    return "unknown"


def _probe_local_file(path: str, *, ssh_host: str, read_body: bool) -> dict[str, Any]:
    """Inspect a file on this machine without GNU stat."""
    import os
    import stat as statmod

    record: dict[str, Any] = {
        "context": "local",
        "path": path,
        "ssh_host": ssh_host,
        "command": "",
        "kind": "error",
        "file_type": "",
        "mode": "",
        "size": None,
        "text": None,
        "detail": "",
    }
    try:
        info = os.stat(path)
    except FileNotFoundError:
        record["kind"] = "missing"
        record["detail"] = "No such file or directory"
        return record
    except PermissionError as exc:
        record["kind"] = "permission"
        record["detail"] = str(exc)
        return record
    except OSError as exc:
        record["detail"] = str(exc)
        return record
    record["file_type"] = _file_type_name(info.st_mode)
    record["mode"] = format(statmod.S_IMODE(info.st_mode), "o")
    record["size"] = info.st_size
    if not statmod.S_ISREG(info.st_mode):
        record["kind"] = "notfile"
        return record
    if not os.access(path, os.R_OK):
        record["kind"] = "permission"
        return record
    record["kind"] = "file"
    if not read_body:
        return record
    try:
        record["text"] = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        record["kind"] = "error"
        record["detail"] = str(exc)
        record["text"] = None
    return record


def _executor_is_local(executor: Any) -> bool:
    cfg = getattr(executor, "cfg", None)
    return str(getattr(cfg, "mode", "") or "") == "local"


def execution_host_head_command(path: str, *, lines: int = 40) -> str:
    """Bounded remote read of a text header.

    A compressed summary-statistics file is decompressed only until ``head``
    closes the pipe. The command does not copy the rest of the file.
    """
    quoted = shlex.quote(path)
    count = max(1, int(lines))
    if path.lower().endswith((".gz", ".bgz")):
        return f"gzip -dc -- {quoted} 2>/dev/null | head -n {count}"
    return f"head -n {count} -- {quoted}"


def read_execution_host_head(path: str, executor: Any, *, lines: int = 40,
                             timeout: int = 30) -> str:
    """Read the first lines of ``path`` on the execution host."""
    from .executor import is_safe_path

    if not is_safe_path(path):
        raise ValueError(f"Unsafe path rejected: {path}")
    result = executor.run(execution_host_head_command(path, lines=lines), timeout=timeout)
    return result.stdout or ""


def probe_execution_host_file(path: str, executor: Any, *, ssh_host: str,
                              timeout: int = 30, read_body: bool = True) -> dict[str, Any]:
    """Stat and optionally read ``path``. Local mode uses Python; SSH keeps GNU stat."""
    from .executor import is_safe_path

    if not is_safe_path(path):
        raise ValueError(f"Unsafe path rejected: {path}")
    if _executor_is_local(executor):
        return _probe_local_file(path, ssh_host=ssh_host, read_body=read_body)
    command = _remote_probe_command(path, read_body=read_body)
    probe = executor.run(command, timeout=timeout)
    stdout = probe.stdout or ""
    record: dict[str, Any] = {
        "context": "ssh",
        "path": path,
        "ssh_host": ssh_host,
        "command": command,
        "kind": "error",
        "file_type": "",
        "mode": "",
        "size": None,
        "text": None,
        "detail": "",
    }
    if _FS_BEGIN in stdout and _FS_END in stdout:
        status = _status_text(stdout)
        meta = _metadata_from_status(status) if status else {
            "kind": "file", "file_type": "", "mode": "", "size": None, "detail": "",
        }
        record.update(meta)
        record["kind"] = "file"
        record["text"] = _decode_table_body(stdout, ssh_host=ssh_host)
        return record
    status = _status_text(stdout)
    if status:
        record.update(_metadata_from_status(status))
        return record
    detail = (probe.stderr or stdout or f"exit {probe.returncode}").strip()
    record["kind"] = "connection" if not probe.ok else "error"
    record["detail"] = detail
    return record


def read_execution_host_text(path: str, executor: Any, *, ssh_host: str,
                             timeout: int = 30) -> str:
    """Read a phenotype table from the execution host. Does not rewrite the path."""
    record = probe_execution_host_file(
        path, executor, ssh_host=ssh_host, timeout=timeout)
    if record["kind"] != "file" or record["text"] is None:
        _raise_for_probe(path, ssh_host, record)
    return str(record["text"])


def load_execution_phenotype_table(
    path: str | Path,
    *,
    mode: str,
    container_runtime: str,
    binds: list[str] | None,
    executor: Any,
    ssh_host: str,
    container_image: str = "",
) -> list[dict[str, Any]]:
    """Load a phenotype table from the filesystem that will run the job.

    ``mode: local`` reads this machine. ``mode: ssh`` reads ``ssh_host`` and
    does not consult this machine, even when the same path exists locally.
    The remote path is not joined to ``runs_root``. When the runtime is
    Apptainer, the path must be one the container bind can see.
    """
    mode_name = str(mode or "").strip().lower()
    if mode_name == "ssh":
        host = str(ssh_host or "").strip()
        if not host:
            raise ValueError(
                "SSH phenotype read has no ssh_host. "
                "Refusing to read the local filesystem."
            )
        host_path = str(path)
        text = read_execution_host_text(host_path, executor, ssh_host=host)
    elif mode_name == "local":
        source = Path(path).expanduser()
        if not source.exists():
            raise ValueError(f"phenotype table not found: {source}")
        if not source.is_file():
            raise ValueError(f"phenotype table is not a regular file: {source}")
        try:
            text = source.read_text(encoding="utf-8")
        except PermissionError as exc:
            raise ValueError(f"phenotype table is not readable: {source}") from exc
        host_path = str(source.resolve())
    else:
        raise ValueError(f"phenotype table mode must be local or ssh, got {mode!r}.")
    if container_runtime == "apptainer" and not apptainer_path_visible(host_path, binds):
        raise ValueError(f"phenotype table is not visible inside apptainer: {host_path}")
    image = str(container_image or "").strip()
    if container_runtime == "apptainer" and image:
        from .executor import is_safe_path

        if not is_safe_path(image) or not is_safe_path(host_path):
            raise ValueError(f"Unsafe path rejected: {host_path}")
        probe = executor.run(apptainer_file_probe(host_path, image=image), timeout=60)
        if not probe.ok:
            detail = (probe.stderr or probe.stdout or f"exit {probe.returncode}").strip()
            raise ValueError(
                f"phenotype table is not visible inside apptainer: {host_path} ({detail})")
    return load_phenotype_table(host_path, text=text)


def _conversation_row(item: Any, index: int) -> dict[str, Any]:
    if isinstance(item, str):
        trait = item.strip()
        if not trait:
            raise ValueError(f"phenotype {index} is empty")
        return {"trait_id": trait, "sumstats": "", "pip_bed": "", "gwas_n": None}
    if not isinstance(item, dict):
        raise ValueError(f"phenotype {index} must be a name or a record")
    fields = {_norm(str(key)): key for key in item}
    trait = ""
    for name in _TRAIT:
        original = fields.get(name)
        if original and item.get(original):
            trait = str(item[original]).strip()
            break
    if not trait:
        raise ValueError(f"phenotype {index} needs a trait_id")
    row: dict[str, Any] = {
        "trait_id": trait,
        "sumstats": _text_field(item, fields, _SUMSTATS),
        "pip_bed": _text_field(item, fields, _PIP),
        "gwas_n": None,
    }
    raw_n = ""
    for name in _N:
        original = fields.get(name.lower())
        if original and item.get(original) not in (None, ""):
            raw_n = str(item[original]).strip()
            break
    if raw_n:
        try:
            row["gwas_n"] = int(float(raw_n))
        except ValueError as exc:
            raise ValueError(f"{trait} gwas_n is not an integer") from exc
    for key in _COLUMNS:
        original = fields.get(key)
        if original and item.get(original):
            row[key] = str(item[original]).strip()
    for canon, names in _META.items():
        value = _text_field(item, fields, names)
        if value:
            row[canon] = value
    return row


def phenotype_data_records(path: str | Path) -> list[dict[str, Any]]:
    """Rows for Q21 / plan_phenotype_table: trait id and phenotype data paths."""
    return [
        {
            "trait_id": row["trait_id"],
            "sumstats": row["sumstats"],
            "pip_bed": row["pip_bed"],
            "gwas_n": row["gwas_n"],
            **{key: row[key] for key in _META if row.get(key)},
        }
        for row in load_phenotype_table(path)
    ]


def format_phenotype_answer(table: str, data: list[dict[str, Any]]) -> str:
    """One ledger cell: the table path plus each phenotype's data path."""
    bits: list[str] = []
    for row in data:
        loc = str(row.get("sumstats") or row.get("pip_bed") or "")
        trait = row.get("trait_id")
        bits.append(f"{trait}={loc}" if loc else str(trait))
    return f"table={table}; data={', '.join(bits)}"


def _resolve(table: Path, value: str) -> str:
    if not value:
        return ""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = table.parent / path
    return str(path)
