"""Rewrite chromosome names onto the selected reference spelling.

The alias decision comes from ``chromosome_compatibility.resolve_contig``.
This module does not invent a second alias table and it does not lift
coordinates. Original inputs are never opened for writing.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import shlex
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

ADAPTER_VERSION = "1"
_KEEP_CLASSES = {"alternate", "unlocalized", "decoy", "assembly_specific", "other"}
_COMMENT_PREFIXES = ("#", "track ", "browser ")

# Field indexes that carry a chromosome name. Everything else is copied.
_CHROM_FIELDS = {
    "bed": (0,),
    "narrowpeak": (0,),
    "bedpe": (0, 3),
    "fragments": (0,),
}


def _engine():
    try:
        from drivers._lib import chromosome_compatibility as engine
        return engine
    except ImportError:
        import importlib.util
        path = Path(__file__).with_name("chromosome_compatibility.py")
        spec = importlib.util.spec_from_file_location("chromosome_compatibility", path)
        if spec is None or spec.loader is None:
            raise
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def file_kind(path: str) -> str | None:
    """Return a supported text kind, or bam/bigwig when the suffix is known."""
    name = Path(path).name.lower()
    if name.endswith(".bam"):
        return "bam"
    if name.endswith(".bw") or name.endswith(".bigwig"):
        return "bigwig"
    if name.endswith(".bedpe") or name.endswith(".bedpe.gz"):
        return "bedpe"
    if "fragments" in name and (name.endswith(".tsv") or name.endswith(".tsv.gz")):
        return "fragments"
    if name.endswith(".narrowpeak") or name.endswith(".narrowpeak.gz"):
        return "narrowpeak"
    if name.endswith(".bed") or name.endswith(".bed.gz"):
        return "bed"
    return None


def _is_gzip(path: str) -> bool:
    return str(path).lower().endswith(".gz")


def _open_text(path: str, mode: str, *, gzip_file: bool | None = None):
    use_gzip = _is_gzip(path) if gzip_file is None else gzip_file
    if use_gzip:
        return gzip.open(path, mode + "t", encoding="utf-8", newline="")
    return open(path, mode, encoding="utf-8", newline="")


def _comment(line: str) -> bool:
    stripped = line.lstrip()
    return (not stripped) or stripped.startswith(_COMMENT_PREFIXES)


def iter_names(lines: Iterable[str], kind: str) -> Iterator[str]:
    fields = _CHROM_FIELDS[kind]
    for line in lines:
        if _comment(line):
            continue
        parts = line.rstrip("\n\r").split("\t")
        for index in fields:
            if index < len(parts) and parts[index]:
                yield parts[index]


def build_mapping(
    names: Iterable[str],
    *,
    genome: str | None,
    catalog: dict[str, int],
) -> dict[str, Any]:
    """Map source spellings onto the reference. Ambiguity and collisions block."""
    engine = _engine()
    collisions = engine.catalog_collisions(catalog)
    if collisions:
        return {
            "status": "BLOCKED",
            "reason": collisions[0]["reason"],
            "mapping": {},
        }
    mapping: dict[str, str] = {}
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        resolved = engine.resolve_contig(name, genome=genome, catalog=catalog)
        if resolved["status"] == "ambiguous":
            return {
                "status": "BLOCKED",
                "reason": f"{name}: {resolved.get('reason') or 'ambiguous alias'}",
                "mapping": {},
            }
        if resolved["status"] != "resolved" or not resolved.get("canonical_name"):
            return {
                "status": "BLOCKED",
                "reason": f"{name}: {resolved.get('reason') or 'unresolved contig'}",
                "mapping": {},
            }
        canonical = str(resolved["canonical_name"])
        klass = str(resolved.get("class") or "")
        if klass in _KEEP_CLASSES:
            if canonical != name:
                return {
                    "status": "BLOCKED",
                    "reason": f"{name}: {klass} contig cannot be renamed",
                    "mapping": {},
                }
            continue
        if canonical != name:
            mapping[name] = canonical
    return {"status": "ok", "reason": "", "mapping": mapping}


def rewrite_line(line: str, kind: str, mapping: dict[str, str]) -> str:
    """Replace chromosome fields only. The rest of the line is unchanged."""
    if _comment(line) or not mapping:
        return line
    ending = ""
    body = line
    if body.endswith("\r\n"):
        ending = "\r\n"
        body = body[:-2]
    elif body.endswith("\n"):
        ending = "\n"
        body = body[:-1]
    elif body.endswith("\r"):
        ending = "\r"
        body = body[:-1]
    parts = body.split("\t")
    width = max(_CHROM_FIELDS[kind])
    if len(parts) <= width:
        raise ValueError(f"interval row has too few fields for {kind}")
    for index in _CHROM_FIELDS[kind]:
        parts[index] = mapping.get(parts[index], parts[index])
    return "\t".join(parts) + ending


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_component(value: str) -> str:
    text = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value.strip())
    return text[:80] or "task"


def _output_path(work_dir: Path, source: str, identity: str) -> Path:
    name = Path(source).name
    if name != Path(name).name or ".." in name:
        raise ValueError(f"unsafe input name: {source}")
    return work_dir / _safe_component(identity) / name


def _cache_matches(record: dict[str, Any], expected: dict[str, Any]) -> bool:
    keys = (
        "task_id", "executor_id", "source_sha256", "reference_identity",
        "caller", "caller_naming", "mapping_sha256", "adapter_version",
        "conversion_tool",
    )
    return all(record.get(key) == expected.get(key) for key in keys)


def _mapping_sha(mapping: dict[str, str]) -> str:
    payload = json.dumps(mapping, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _stat_source(path: str) -> dict[str, Any]:
    st = os.stat(path)
    return {
        "source_path": str(Path(path).resolve()),
        "source_sha256": _sha256(path),
        "source_size": int(st.st_size),
        "source_mtime": int(st.st_mtime_ns),
        "source_mtime_ns": int(st.st_mtime_ns),
    }


def adapt_chromosome_inputs(
    *,
    task_id: str,
    executor_id: str,
    reference_identity: str,
    catalog: dict[str, int],
    genome: str | None,
    inputs: dict[str, str],
    caller: str | None = None,
    caller_naming: str | None = "reference",
    work_dir: str,
    pre_inspection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write task-local copies when names must change. Otherwise keep the source paths.

    ``caller_naming`` ``reference`` targets the selected FASTA index.
    ``keep`` leaves the files untouched. Any other value is not a confirmed
    caller requirement, so the original paths are returned and nothing is written.
    A prior BLOCKED inspection is not rewritten.
    """
    if isinstance(pre_inspection, dict) and pre_inspection.get("status") == "BLOCKED":
        return {
            "status": "BLOCKED",
            "reason": "chromosome compatibility is already BLOCKED",
            "outputs": {},
            "record": None,
        }
    naming = caller_naming or "reference"
    if naming not in {"reference", "keep"}:
        return {
            "status": "unchanged",
            "reason": "caller chromosome naming requirement is not confirmed",
            "outputs": dict(inputs),
            "record": None,
        }
    if naming == "keep":
        return {
            "status": "unchanged",
            "reason": "caller keeps the original chromosome names",
            "outputs": dict(inputs),
            "record": None,
        }
    outputs: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    notes: list[str] = []
    states: list[str] = []
    for label, source in inputs.items():
        if not source:
            continue
        kind = file_kind(source)
        if kind in {"bam", "bigwig"}:
            note = _binary_note(source, kind, genome=genome, catalog=catalog)
            if note["status"] == "BLOCKED":
                return note
            outputs[label] = source
            if note.get("reason"):
                notes.append(note["reason"])
            continue
        if kind is None or not Path(source).is_file():
            outputs[label] = source
            continue
        result = _adapt_one(
            source=source,
            kind=kind,
            genome=genome,
            catalog=catalog,
            task_id=task_id,
            executor_id=executor_id,
            reference_identity=reference_identity,
            caller=caller,
            caller_naming=naming,
            work_dir=work_dir,
            pre_inspection=pre_inspection,
        )
        if result["status"] == "BLOCKED":
            return result
        outputs[label] = result["output_path"]
        states.append(result["status"])
        if result.get("record"):
            records.append(result["record"])
    status = "adapted" if "adapted" in states else ("cached" if "cached" in states else "unchanged")
    return {
        "status": status,
        "reason": notes[0] if notes and status == "unchanged" else (
            "" if records else "chromosome names already match the reference"
        ),
        "outputs": outputs or dict(inputs),
        "records": records,
    }


def _binary_note(source: str, kind: str, *, genome: str | None, catalog: dict[str, int]) -> dict[str, Any]:
    """BAM is inspected from its header only. A needed rewrite is refused."""
    if kind == "bigwig":
        return {
            "status": "unchanged",
            "reason": "bigwig conversion is unsupported; the original file is kept only when no rename is requested",
        }
    if not Path(source).is_file():
        return {"status": "unchanged", "reason": ""}
    try:
        header = _engine().read_bam_header(source)
    except (OSError, ValueError):
        return {
            "status": "BLOCKED",
            "reason": "BAM header could not be read, so a chromosome rename cannot be verified",
        }
    decided = build_mapping(header, genome=genome, catalog=catalog)
    if decided["status"] == "BLOCKED":
        return {"status": "BLOCKED", "reason": decided["reason"], "outputs": {}, "record": None}
    if decided["mapping"]:
        return {
            "status": "BLOCKED",
            "reason": "BAM rename is unsupported: the header, records, and index would not stay consistent",
            "outputs": {},
            "record": None,
        }
    return {"status": "unchanged", "reason": ""}


def _adapt_one(
    *,
    source: str,
    kind: str,
    genome: str | None,
    catalog: dict[str, int],
    task_id: str,
    executor_id: str,
    reference_identity: str,
    caller: str | None,
    caller_naming: str,
    work_dir: str,
    pre_inspection: dict[str, Any] | None,
) -> dict[str, Any]:
    source_info = _stat_source(source)
    with _open_text(source, "r") as handle:
        decided = build_mapping(iter_names(handle, kind), genome=genome, catalog=catalog)
    if decided["status"] == "BLOCKED":
        return {
            "status": "BLOCKED",
            "reason": decided["reason"],
            "outputs": {},
            "record": None,
        }
    mapping: dict[str, str] = decided["mapping"]
    if not mapping:
        return {"status": "unchanged", "output_path": source, "record": None}
    identity = _mapping_sha(mapping)[:16] + "-" + source_info["source_sha256"][:12]
    root = Path(work_dir)
    if not root.is_absolute():
        raise ValueError("conversion output directory must be absolute")
    destination = _output_path(root / "chromosome_format", source, identity)
    expected = {
        "task_id": task_id,
        "executor_id": executor_id,
        "source_sha256": source_info["source_sha256"],
        "reference_identity": reference_identity,
        "caller": caller,
        "caller_naming": caller_naming,
        "mapping_sha256": _mapping_sha(mapping),
        "adapter_version": ADAPTER_VERSION,
        "conversion_tool": "chromosome_format_adapter",
    }
    sidecar = destination.with_suffix(destination.suffix + ".provenance.json")
    if destination.is_file() and sidecar.is_file():
        try:
            cached = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = None
        if isinstance(cached, dict) and _cache_matches(cached, expected):
            if cached.get("output_sha256") == _sha256(str(destination)):
                return {"status": "cached", "output_path": str(destination), "record": cached}
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".partial")
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    try:
        lock = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return {
            "status": "BLOCKED",
            "reason": f"conversion output is already being written: {destination}",
            "outputs": {},
            "record": None,
        }
    try:
        _rewrite_file(source, partial, kind, mapping, catalog)
        os.replace(partial, destination)
        post = _post_check(
            destination, kind, genome=genome, catalog=catalog, caller=caller,
        )
        if post.get("status") == "BLOCKED":
            destination.unlink(missing_ok=True)
            return {
                "status": "BLOCKED",
                "reason": post.get("block_reasons", ["converted file failed compatibility"])[0],
                "outputs": {},
                "record": None,
            }
        out_stat = destination.stat()
        record = {
            **expected,
            "caller": caller,
            **source_info,
            "output_path": str(destination),
            "output_sha256": _sha256(str(destination)),
            "output_size": int(out_stat.st_size),
            "source_to_target_mapping": mapping,
            "conversion_status": "adapted",
            "pre_conversion_inspection": _brief(pre_inspection),
            "post_conversion_inspection": _brief(post),
            "converted_at": datetime.now(timezone.utc).isoformat(),
        }
        sidecar.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        return {"status": "adapted", "output_path": str(destination), "record": record}
    except ValueError as exc:
        partial.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        return {
            "status": "BLOCKED",
            "reason": str(exc),
            "outputs": {},
            "record": None,
        }
    except Exception:
        partial.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise
    finally:
        os.close(lock)
        lock_path.unlink(missing_ok=True)


def _rewrite_file(
    source: str,
    partial: Path,
    kind: str,
    mapping: dict[str, str],
    catalog: dict[str, int],
) -> None:
    rows = 0
    gzip_file = _is_gzip(source)
    with _open_text(source, "r") as incoming, _open_text(str(partial), "w", gzip_file=gzip_file) as outgoing:
        for line in incoming:
            rewritten = rewrite_line(line, kind, mapping)
            if not _comment(line):
                _check_bounds(rewritten, kind, catalog)
                rows += 1
            outgoing.write(rewritten)
    if gzip_file:
        with gzip.open(partial, "rb") as handle:
            while handle.read(1024 * 1024):
                pass
    if rows == 0 and Path(source).stat().st_size:
        raise ValueError("conversion produced no interval rows")


def _check_bounds(line: str, kind: str, catalog: dict[str, int]) -> None:
    parts = line.rstrip("\n\r").split("\t")
    pairs = ((0, 1, 2),) if kind != "bedpe" else ((0, 1, 2), (3, 4, 5))
    for chrom_i, start_i, end_i in pairs:
        if end_i >= len(parts):
            raise ValueError("interval row is missing coordinates")
        chrom = parts[chrom_i]
        try:
            start = int(parts[start_i])
            end = int(parts[end_i])
        except ValueError as exc:
            raise ValueError("interval coordinates are not integers") from exc
        if start < 0 or end <= start:
            raise ValueError(f"{chrom}: invalid interval {start}-{end}")
        length = catalog.get(chrom)
        if length is not None and end > int(length):
            raise ValueError(f"{chrom}: coordinate {end} is past reference length {length}")


def _post_check(
    path: str,
    kind: str,
    *,
    genome: str | None,
    catalog: dict[str, int],
    caller: str | None,
) -> dict[str, Any]:
    engine = _engine()
    system = "bed"
    report = engine.validate_inputs(
        genome=genome,
        genome_confirmation="confirmed" if genome else "missing",
        beds=[{
            "path": path,
            "role": kind,
            "origin": "adapted",
            "system": system,
            "lines": _text_lines(path),
        }],
        caller=caller,
        preloaded_catalogs=[("fasta_fai", "reference", catalog)],
        require_reference=True,
    )
    return report


def _text_lines(path: str) -> Iterator[str]:
    with _open_text(path, "r") as handle:
        for line in handle:
            yield line.rstrip("\n\r")


def _brief(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(report, dict):
        return None
    return {
        "status": report.get("status"),
        "execution_gate": report.get("execution_gate"),
        "block_reasons": list(report.get("block_reasons") or [])[:8],
        "reference_identity": report.get("reference_identity"),
    }


def apply_mapping_script() -> str:
    """Remote program. It applies a supplied map and does not resolve aliases."""
    return r"""
import base64, gzip, hashlib, json, os, sys
raw = sys.stdin.read()
# A JSON object string is not safe as MCP stdin: the tool schema turns it into a dict.
req = json.loads(raw if raw.lstrip().startswith("{") else base64.b64decode(raw))
mapping = req["mapping"]
kind = req["kind"]
fields = {"bed": (0,), "narrowpeak": (0,), "bedpe": (0, 3), "fragments": (0,)}[kind]
source, dest = req["source"], req["dest"]
partial = dest + ".partial"
lock_path = dest + ".lock"

def opener(path, mode, gzip_file=None):
    use_gzip = path.endswith(".gz") if gzip_file is None else gzip_file
    if use_gzip:
        return gzip.open(path, mode + "t", encoding="utf-8", newline="")
    return open(path, mode, encoding="utf-8", newline="")

os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
try:
    lock = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
except FileExistsError:
    raise SystemExit("conversion output is already being written")
rows = 0
try:
    with opener(source, "r") as incoming, opener(partial, "w", dest.endswith(".gz")) as outgoing:
        for line in incoming:
            body = line
            ending = ""
            if body.endswith("\r\n"):
                ending, body = "\r\n", body[:-2]
            elif body.endswith("\n"):
                ending, body = "\n", body[:-1]
            stripped = body.lstrip()
            if stripped and not stripped.startswith(("#", "track ", "browser ")):
                parts = body.split("\t")
                for index in fields:
                    if index < len(parts):
                        parts[index] = mapping.get(parts[index], parts[index])
                body = "\t".join(parts)
                rows += 1
            outgoing.write(body + ending)
    os.replace(partial, dest)
    digest = hashlib.sha256(open(dest, "rb").read()).hexdigest()
    sys.stdout.write(json.dumps({"ok": True, "output_sha256": digest, "rows": rows}) + "\n")
except Exception:
    if os.path.exists(partial):
        os.remove(partial)
    if os.path.exists(dest):
        os.remove(dest)
    raise
finally:
    os.close(lock)
    if os.path.exists(lock_path):
        os.remove(lock_path)
"""


def execute_remote_rewrite(executor: Any, *, source: str, dest: str, kind: str, mapping: dict[str, str]) -> dict[str, Any]:
    """Run the mapping script on an executor. The executor applies the map; it does not resolve aliases."""
    script_path = str(Path(dest).parent / "apply_mapping.py")
    writer = getattr(executor, "write_file", None)
    if writer is None:
        return {"status": "BLOCKED", "reason": "the executor cannot receive the conversion program"}
    parent = getattr(executor, "mkdirs", None)
    if parent is not None:
        made = parent(str(Path(dest).parent))
        if not getattr(made, "ok", True):
            detail = getattr(made, "stderr", "") or getattr(made, "stdout", "")
            return {
                "status": "BLOCKED",
                "reason": "could not create the conversion directory on the executor"
                + (f": {detail}" if detail else ""),
            }
    written = writer(script_path, apply_mapping_script())
    if not getattr(written, "ok", True):
        detail = getattr(written, "stderr", "") or getattr(written, "stdout", "")
        return {
            "status": "BLOCKED",
            "reason": "could not stage the conversion program on the executor"
            + (f": {detail}" if detail else ""),
        }
    payload = base64.b64encode(json.dumps({
        "mapping": mapping, "kind": kind, "source": source, "dest": dest,
    }).encode("utf-8")).decode("ascii")
    result = executor.run(
        f"python3 {shlex.quote(script_path)}",
        input_text=payload,
        effect=True,
    )
    if not getattr(result, "ok", False):
        detail = getattr(result, "stderr", "") or getattr(result, "stdout", "")
        return {
            "status": "BLOCKED",
            "reason": (detail or "remote chromosome conversion failed"),
        }
    lines = [line for line in str(getattr(result, "stdout", "") or "").splitlines() if line.strip()]
    try:
        body = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        body = {}
    if not body.get("ok") or not body.get("output_sha256"):
        return {"status": "BLOCKED", "reason": "remote conversion did not leave a verified file"}
    return {
        "status": "adapted",
        "output_path": dest,
        "output_sha256": str(body["output_sha256"]),
        "rows": body.get("rows"),
    }
