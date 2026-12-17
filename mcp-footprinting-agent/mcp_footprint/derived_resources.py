"""Local generation of derived indexes.

Downloadable files stay on the existing installer. This module plans and, only
when called directly, builds a BAI or a TBI beside a validated primary file.
Dry-run code must not call ``generate_derived_index``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional


def _admit(kind: str) -> None:
    """Stop before the next index write when this call's identity has drifted."""
    from .runtime_guard import checkpoint_execution
    checkpoint_execution(kind)

_BAM_MAGIC = b"BAM\x01"
_BAI_MAGIC = b"BAI\x01"
_GZIP_MAGIC = b"\x1f\x8b"
VALIDATION_METHOD = "indexed_query"
_CONTAINER_ROOT = "/mnt/work"

GENERATORS: dict[str, dict[str, Any]] = {
    "samtools_index_bai": {
        "tool": "samtools",
        "index_format": "bai",
        "input_roles": frozenset({"bam"}),
        "companion_suffix": ".bai",
    },
    "tabix_bed_tbi": {
        "tool": "tabix",
        "index_format": "tbi",
        "input_roles": frozenset({"fragments"}),
        "companion_suffix": ".tbi",
    },
}


class DerivedError(ValueError):
    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class ToolResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], Optional[str]], ToolResult]


@dataclass(frozen=True)
class IndexExecution:
    """How to reach samtools or tabix. Host remains the default.

    ``image`` is used only when runtime is docker or apptainer. An empty image
    is refused. This object does not pull, build, or modify an image.
    """

    runtime: str = "host"
    image: str = ""
    digest: str = ""


def describe_dataset(dataset: Any) -> dict[str, Any]:
    """Classify manifest rows. Does not download, hash, or generate."""
    files = []
    blocked: list[str] = []
    planned: list[str] = []
    for item in dataset.files:
        row = _describe_file(item)
        files.append(row)
        if row["status"] == "blocked" and item.required:
            blocked.append(item.role)
        elif row["status"] == "planned" and item.required:
            planned.append(item.role)
    return {
        "id": dataset.id,
        "cell_line": dataset.cell_line,
        "assay": dataset.assay,
        "genome": dataset.genome,
        "sample": dataset.sample,
        "files": files,
        "blocked_roles": blocked,
        "planned_roles": planned,
        "ready": False,
        "validated": False,
    }


def bind_generation_plan(
    dataset: Any,
    *,
    address_id: str,
    input_dir: str,
    tools: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """Bind one address's tool paths into a generation plan. Does not run it."""
    root = input_dir.rstrip("/")
    by_role = {item.role: item for item in dataset.files}
    plans = []
    for item in dataset.files:
        if getattr(item, "acquisition", "download") != "generate":
            continue
        spec = GENERATORS[item.generator]
        parent = by_role[item.derived_from]
        tool_name = spec["tool"]
        declared = tools.get(tool_name) or {}
        tool_path = str(declared.get("path") or "")
        in_path = f"{root}/{parent.filename}"
        out_path = f"{root}/{item.filename}"
        expected = parent.filename + spec["companion_suffix"]
        if item.filename != expected:
            plans.append({
                "role": item.role,
                "status": "blocked",
                "address_id": address_id,
                "executed": False,
                "reason": (
                    f"{item.filename} is not the companion name {expected}. "
                    "The index format was not changed."
                ),
            })
            continue
        if not tool_path:
            plans.append({
                "role": item.role,
                "status": "blocked",
                "address_id": address_id,
                "executed": False,
                "reason": (
                    f"Address {address_id} does not declare tool {tool_name}. "
                    "No other address is consulted."
                ),
            })
            continue
        if item.generator == "samtools_index_bai":
            command = [tool_path, "index", "-b", in_path, out_path]
        else:
            command = [tool_path, "-p", "bed", in_path]
        plans.append({
            "role": item.role,
            "status": "planned",
            "acquisition": "generate",
            "address_id": address_id,
            "generator": item.generator,
            "tool": tool_name,
            "index_format": spec["index_format"],
            "input_role": item.derived_from,
            "input_path": in_path,
            "output_path": out_path,
            "command": command,
            "executed": False,
            "validated": False,
        })
    return plans


def generate_derived_index(
    *,
    generator: str,
    input_path: str | Path,
    output_path: str | Path,
    dataset_id: str,
    sample: str,
    genome: str,
    tool_path: str,
    runner: Runner | None = None,
    clock: Callable[[], str] | None = None,
    execution: IndexExecution | None = None,
) -> dict[str, Any]:
    """Create one index or reuse a query-validated index. Never edits the input."""
    spec = GENERATORS.get(generator)
    if spec is None:
        raise DerivedError(f"Unknown generator {generator!r}. CSI is not selected.", field="generator")
    if spec["index_format"] == "csi":
        raise DerivedError("CSI is not a supported index format.", field="index_format")
    source = Path(input_path)
    dest = Path(output_path)
    _reject_symlink(source, "input")
    _reject_symlink(dest, "output")
    _require_suffix(dest, spec["companion_suffix"])
    runtime = _normalize_runtime(execution)
    fragment_region = ""
    if generator == "samtools_index_bai":
        _validate_bam(source)
    else:
        fragment_region = _validate_fragment_table(source)
    before = _sha256(source)
    _admit("index-directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    existing = _reusable(dest, before, spec["index_format"])
    if existing is not None:
        after = _sha256(source)
        if after != before:
            raise DerivedError("Primary resource changed while checking the existing index.", field="input")
        return existing
    run = runner or _default_runner
    version = _tool_version(tool_path, spec["tool"], run, source, runtime)
    staged: Path | None = None
    try:
        if generator == "samtools_index_bai":
            command, validation, staged = _index_bai(source, dest, tool_path, run, runtime)
        else:
            command, validation, staged = _index_tbi(
                source, dest, tool_path, run, runtime, fragment_region,
            )
        if _sha256(source) != before:
            raise DerivedError("Primary resource changed during index generation.", field="input")
        output_sha = _sha256(staged)
        provenance = {
            "dataset_id": dataset_id,
            "sample": sample,
            "resource_type": generator,
            "index_format": spec["index_format"],
            "input_path": str(source),
            "input_sha256": before,
            "command": command,
            "tool_name": spec["tool"],
            "tool_version": version,
            "generated_at": (clock or _utc_now)(),
            "output_path": str(dest),
            "output_sha256": output_sha,
            "validation": "passed",
            "validation_method": VALIDATION_METHOD,
            "validation_results": validation,
            "runtime": runtime.runtime,
            "genome": genome,
            "coordinate_convention": "index only; primary coordinates were not rewritten",
        }
        if runtime.runtime in ("docker", "apptainer"):
            provenance["container_image"] = runtime.image
            if runtime.digest:
                provenance["container_digest"] = runtime.digest
        _admit("index-publish")
        staged.replace(dest)
        staged = None
        _write_json(Path(str(dest) + ".provenance.json"), provenance)
    except Exception:
        if staged is not None and staged.exists():
            staged.unlink()
        raise
    return {
        "status": "generated",
        "reused": False,
        "validated": True,
        "dataset_ready": False,
        "output_path": str(dest),
        "input_sha256": before,
        "output_sha256": output_sha,
        "provenance_path": str(dest) + ".provenance.json",
    }


def inspect_derived_index(
    input_path: str | Path,
    output_path: str | Path,
    *,
    index_format: str,
) -> dict[str, Any]:
    """Read files and provenance. Does not generate, delete, or mark a dataset ready."""
    source = Path(input_path)
    dest = Path(output_path)
    body: dict[str, Any] = {
        "status": "planned",
        "validated": False,
        "dataset_ready": False,
        "input_path": str(source),
        "output_path": str(dest),
    }
    if source.is_symlink() or dest.is_symlink():
        body["status"] = "unsupported"
        body["reason"] = "A symlink is not accepted as the primary or the index."
        return body
    if not source.is_file():
        body["status"] = "missing_input"
        return body
    try:
        current = _sha256(source)
    except OSError as exc:
        body["status"] = "missing_input"
        body["reason"] = str(exc)
        return body
    if _reusable(dest, current, index_format) is not None:
        body["status"] = "validated"
        body["validated"] = True
        return body
    if _work_in_progress(dest):
        body["status"] = "in_progress"
        return body
    provenance = _read_provenance(dest)
    if dest.is_file() or provenance is not None:
        body["status"] = "stale_provenance"
        return body
    return body


def conflicting_existing_paths(paths: dict[str, str]) -> dict[str, str]:
    """Return labels whose existing files are not the same path.

    Absent paths are not candidates. This does not choose a winner.
    """
    found: dict[str, str] = {}
    for label, raw in paths.items():
        if not raw:
            continue
        path = Path(raw)
        if path.is_file() and not path.is_symlink():
            found[label] = str(path.resolve())
    if len(set(found.values())) <= 1:
        return {}
    return found


def _describe_file(item: Any) -> dict[str, Any]:
    acquisition = getattr(item, "acquisition", "download") or "download"
    row = {
        "role": item.role,
        "filename": item.filename,
        "source": item.source,
        "md5": item.md5,
        "sha256": item.sha256,
        "acquisition": acquisition,
        "validated": False,
    }
    if acquisition == "generate":
        spec = GENERATORS.get(item.generator)
        if spec is None:
            row["status"] = "blocked"
            row["reason"] = f"Generator {item.generator!r} is not a known derived-index procedure."
            return row
        row.update({
            "status": "planned",
            "generator": item.generator,
            "derived_from": item.derived_from,
            "index_format": spec["index_format"],
            "tool": spec["tool"],
            "reason": (
                "No download URL is configured. Local generation is planned and "
                "has not been executed or validated."
            ),
        })
        return row
    if item.required and not item.source:
        row["status"] = "blocked"
        row["reason"] = (
            f"No source URL is configured for {item.filename}, and it has no "
            "generation procedure. None was invented."
        )
        return row
    if item.required and not (item.sha256 or item.md5):
        row["status"] = "blocked"
        row["reason"] = f"{item.filename} has a source but no checksum, so it is not treated as verified."
        return row
    row["status"] = "planned"
    row["reason"] = "Source and checksum are declared. Dry-run does not download this file."
    return row


def _reusable(dest: Path, input_sha: str, index_format: str) -> dict[str, Any] | None:
    provenance_path = Path(str(dest) + ".provenance.json")
    if not dest.is_file() or not provenance_path.is_file():
        return None
    try:
        payload = json.loads(provenance_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if payload.get("input_sha256") != input_sha or payload.get("validation") != "passed":
        return None
    if payload.get("validation_method") != VALIDATION_METHOD:
        return None
    if payload.get("index_format") != index_format:
        return None
    if payload.get("output_path") and payload.get("output_path") != str(dest):
        return None
    if index_format == "bai":
        try:
            _validate_bai(dest)
        except DerivedError:
            return None
    elif index_format == "tbi":
        try:
            _validate_tbi(dest)
        except DerivedError:
            return None
    else:
        return None
    output_sha = _sha256(dest)
    if payload.get("output_sha256") != output_sha:
        return None
    return {
        "status": "validated",
        "reused": True,
        "validated": True,
        "dataset_ready": False,
        "output_path": str(dest),
        "input_sha256": input_sha,
        "output_sha256": output_sha,
        "provenance_path": str(provenance_path),
    }


def _index_bai(
    source: Path,
    dest: Path,
    tool_path: str,
    run: Runner,
    runtime: IndexExecution,
) -> tuple[list[str], dict[str, Any], Path]:
    header = _bam_header_text(source)
    intervals = _query_intervals(header)
    work = _make_work(dest)
    staged = dest.with_name(f".{dest.name}.validated")
    try:
        target, mounts = _workspace_target(runtime, source, work)
        index_output = target + ".bai"
        command = _wrap(runtime, tool_path, ["index", "-b", target, index_output], mounts)
        completed = run(command, None)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "samtools index failed"
            raise DerivedError(
                f"samtools index failed with exit {completed.returncode}: {detail}",
                field="samtools",
            )
        produced = work / f"{source.name}.bai"
        if not produced.is_file() or produced.stat().st_size == 0:
            raise DerivedError("samtools index did not write a nonempty BAI.", field="bam_index")
        _validate_bai(produced)
        idx = run(_wrap(runtime, tool_path, ["idxstats", target], mounts), None)
        if idx.returncode != 0 or not (idx.stdout or idx.stderr).strip():
            detail = idx.stderr.strip() or idx.stdout.strip() or "idxstats failed"
            raise DerivedError(
                f"samtools idxstats failed with exit {idx.returncode}: {detail}",
                field="bam_index",
            )
        queries = []
        for interval in intervals:
            counted = run(_wrap(runtime, tool_path, ["view", "-c", target, interval], mounts), None)
            if counted.returncode != 0:
                detail = counted.stderr.strip() or counted.stdout.strip() or "view failed"
                raise DerivedError(
                    f"samtools view failed with exit {counted.returncode}: {detail}",
                    field="bam_index",
                )
            count_text = counted.stdout.strip().splitlines()
            if not count_text or not count_text[0].lstrip("-").isdigit():
                raise DerivedError(
                    f"samtools view -c did not return a count for {interval}.",
                    field="bam_index",
                )
            count = int(count_text[0])
            record = False
            if count > 0:
                viewed = run(_wrap(runtime, tool_path, ["view", target, interval], mounts), None)
                if viewed.returncode != 0 or not viewed.stdout.strip():
                    raise DerivedError(
                        f"Indexed query {interval} did not return a SAM record.",
                        field="bam_index",
                    )
                record = True
            queries.append({"interval": interval, "count": count, "record": record})
        if staged.exists():
            staged.unlink()
        _admit("bai-stage")
        os.replace(produced, staged)
        idx_lines = [line for line in idx.stdout.splitlines() if line.strip()]
        return command, {"idxstats": idx_lines, "queries": queries}, staged
    except Exception:
        if staged.exists():
            staged.unlink()
        raise
    finally:
        _remove_tree(work)


def _index_tbi(
    source: Path,
    dest: Path,
    tool_path: str,
    run: Runner,
    runtime: IndexExecution,
    region: str,
) -> tuple[list[str], dict[str, Any], Path]:
    work = _make_work(dest)
    staged = dest.with_name(f".{dest.name}.validated")
    try:
        target, mounts = _workspace_target(runtime, source, work)
        command = _wrap(runtime, tool_path, ["-p", "bed", target], mounts)
        completed = run(command, None)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "tabix failed"
            raise DerivedError(
                f"tabix failed with exit {completed.returncode}: {detail}",
                field="tabix",
            )
        produced = work / f"{source.name}.tbi"
        if not produced.is_file() or produced.stat().st_size == 0:
            raise DerivedError("tabix did not write a nonempty TBI.", field="tabix")
        _validate_tbi(produced)
        queried = run(_wrap(runtime, tool_path, [target, region], mounts), None)
        if queried.returncode != 0:
            detail = queried.stderr.strip() or queried.stdout.strip() or "tabix query failed"
            raise DerivedError(
                f"tabix query failed with exit {queried.returncode}: {detail}",
                field="tabix",
            )
        if staged.exists():
            staged.unlink()
        _admit("tbi-stage")
        os.replace(produced, staged)
        return command, {
            "queries": [{
                "interval": region,
                "returncode": queried.returncode,
                "nonempty": bool(queried.stdout.strip()),
            }],
        }, staged
    except Exception:
        if staged.exists():
            staged.unlink()
        raise
    finally:
        _remove_tree(work)


def _make_work(dest: Path) -> Path:
    _admit("index-work")
    return Path(tempfile.mkdtemp(prefix=f".{dest.name}.index-work-", dir=dest.parent))


def _workspace_target(runtime: IndexExecution, source: Path, work: Path) -> tuple[str, tuple[tuple[str, str, str], ...]]:
    if runtime.runtime == "host":
        link = work / source.name
        os.symlink(source.resolve(), link)
        return str(link), ()
    target = f"{_CONTAINER_ROOT}/{source.name}"
    return target, (
        (str(work), _CONTAINER_ROOT, "rw"),
        (str(source.resolve()), target, "ro"),
    )


def _wrap(
    runtime: IndexExecution,
    tool_path: str,
    args: list[str],
    mounts: tuple[tuple[str, str, str], ...] = (),
) -> list[str]:
    if runtime.runtime == "host":
        return [tool_path, *args]
    if runtime.runtime == "docker":
        argv = ["docker", "run", "--rm"]
        for host, container, mode in mounts:
            argv.extend(["-v", f"{host}:{container}:{mode}"])
        argv.append(runtime.image)
        argv.extend([tool_path, *args])
        return argv
    if runtime.runtime != "apptainer":
        raise DerivedError(
            f"Unsupported execution runtime {runtime.runtime!r}. "
            "Supported values are host, docker, and apptainer.",
            field="runtime",
        )
    argv = ["apptainer", "exec", "--cleanenv"]
    for host, container, mode in mounts:
        argv.extend(["--bind", f"{host}:{container}:{mode}"])
    argv.append(runtime.image)
    argv.extend([tool_path, *args])
    return argv


def _normalize_runtime(execution: IndexExecution | None) -> IndexExecution:
    runtime = "host" if execution is None else execution.runtime.strip().lower()
    if runtime in ("", "none", "host"):
        return IndexExecution(runtime="host")
    if runtime not in ("docker", "apptainer"):
        raise DerivedError(
            f"Unsupported execution runtime {execution.runtime!r}. "
            "Supported values are host, docker, and apptainer.",
            field="runtime",
        )
    image = "" if execution is None else execution.image.strip()
    if not image:
        raise DerivedError(
            "Container execution requires an already configured image. No image was pulled.",
            field="image",
        )
    digest = "" if execution is None else execution.digest.strip()
    return IndexExecution(runtime=runtime, image=image, digest=digest)


def _require_suffix(path: Path, suffix: str) -> None:
    if path.name.endswith(".csi") or not path.name.endswith(suffix):
        raise DerivedError(
            f"{path.name} is not a {suffix} output. CSI is not selected.",
            field="output",
        )


def _bam_header_text(path: Path) -> str:
    """Read the SAM header from a raw or BGZF BAM.

    A real BAM is BGZF, so the file begins with gzip magic and ``BAM\\x01``
    is the first decompressed bytes. Tests also use an uncompressed BAM.
    """
    handle_cm = gzip.open(path, "rb") if _prefix(path, 2) == _GZIP_MAGIC else path.open("rb")
    with handle_cm as handle:
        magic = handle.read(4)
        if magic != _BAM_MAGIC:
            raise DerivedError(f"{path} is not a BAM file.", field="bam")
        raw = handle.read(4)
        if len(raw) != 4:
            raise DerivedError(f"{path} has a truncated BAM header.", field="bam")
        length = int.from_bytes(raw, "little", signed=True)
        if length < 0 or length > 10_000_000:
            raise DerivedError(f"{path} has an invalid BAM header length.", field="bam")
        text = handle.read(length)
    if len(text) != length:
        raise DerivedError(f"{path} has a truncated BAM header.", field="bam")
    return text.decode("utf-8", errors="replace")


def _header_tag(header: str, record: str, tag: str) -> str | None:
    for line in header.splitlines():
        if not line.startswith(record + "\t") and line != record:
            continue
        for part in line.split("\t")[1:]:
            key, sep, value = part.partition(":")
            if sep and key == tag:
                return value
        return None
    return None


def _query_intervals(header: str) -> list[str]:
    refs: list[tuple[str, int]] = []
    for line in header.splitlines():
        if not line.startswith("@SQ\t"):
            continue
        name = _header_tag(line, "@SQ", "SN")
        raw_length = _header_tag(line, "@SQ", "LN")
        if not name or raw_length is None or not raw_length.isdigit():
            continue
        length = int(raw_length)
        if length >= 2:
            refs.append((name, length))
    chosen: list[str] = []
    for name, length in refs:
        end = min(length, 1000)
        chosen.append(f"{name}:1-{end}")
        if len(chosen) == 2:
            return chosen
    if len(refs) == 1:
        name, length = refs[0]
        if length >= 2:
            mid = max(1, length // 2)
            return [f"{name}:1-{mid}", f"{name}:{mid}-{length}"]
    return chosen


def _work_in_progress(dest: Path) -> bool:
    parent = dest.parent
    if not parent.is_dir():
        return False
    prefix = f".{dest.name}.index-work-"
    staged = parent / f".{dest.name}.validated"
    if staged.exists():
        return True
    return any(path.is_dir() and path.name.startswith(prefix) for path in parent.iterdir())


def _read_provenance(dest: Path) -> dict[str, Any] | None:
    path = Path(str(dest) + ".provenance.json")
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _prefix(path: Path, size: int) -> bytes:
    with path.open("rb") as handle:
        return handle.read(size)


def _validate_bam(path: Path) -> None:
    if not path.is_file():
        raise DerivedError(f"BAM does not exist: {path}", field="bam")
    header = _bam_header_text(path)
    sort_order = _header_tag(header, "@HD", "SO")
    if sort_order is None:
        raise DerivedError(
            "BAM header has no @HD SO declaration. The BAM was not sorted or rewritten.",
            field="bam",
        )
    if sort_order != "coordinate":
        raise DerivedError(
            "BAM is not declared coordinate-sorted (SO:coordinate). "
            "The BAM was not sorted or rewritten.",
            field="bam",
        )
    if len(_query_intervals(header)) < 2:
        raise DerivedError(
            "BAM sequence dictionary cannot supply two indexed queries.",
            field="bam",
        )


def _validate_bai(path: Path) -> None:
    if not path.is_file() or path.stat().st_size < 4 or _prefix(path, 4) != _BAI_MAGIC:
        raise DerivedError(f"{path} is not a BAI file.", field="bam_index")


def _validate_tbi(path: Path) -> None:
    if not path.is_file() or path.stat().st_size < 2 or _prefix(path, 2) != _GZIP_MAGIC:
        raise DerivedError(f"{path} is not a TBI file.", field="fragments_index")


def _validate_fragment_table(path: Path) -> str:
    if not path.is_file():
        raise DerivedError(f"Fragments file does not exist: {path}", field="fragments")
    if _prefix(path, 2) != _GZIP_MAGIC:
        raise DerivedError(f"{path} is not gzip compressed.", field="fragments")
    if not _is_bgzf(path):
        raise DerivedError(
            f"{path} is gzip but not BGZF. The fragments file was not rewritten.",
            field="fragments",
        )
    return _assert_coordinate_sorted(path)


def _is_bgzf(path: Path) -> bool:
    with path.open("rb") as handle:
        header = handle.read(16)
    if len(header) < 16 or header[:3] != b"\x1f\x8b\x08":
        return False
    if not header[3] & 0x04:
        return False
    xlen = int.from_bytes(header[10:12], "little")
    if xlen < 6:
        return False
    with path.open("rb") as handle:
        handle.seek(12)
        extra = handle.read(xlen)
    return len(extra) >= 6 and extra[0:2] == b"BC" and int.from_bytes(extra[2:4], "little") == 2


def _assert_coordinate_sorted(path: Path) -> str:
    seen: set[str] = set()
    current = ""
    last_start = -1
    rows = 0
    region = ""
    with gzip.open(path, "rb") as handle:
        for raw in handle:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) < 3:
                raise DerivedError(
                    "A fragment row has fewer than 3 tab-separated columns. The file was not rewritten.",
                    field="fragments",
                )
            chrom = cols[0]
            try:
                start = int(cols[1])
            except ValueError as exc:
                raise DerivedError(
                    "A fragment start is not an integer. The file was not rewritten.",
                    field="fragments",
                ) from exc
            if not current:
                current = chrom
            elif chrom != current:
                seen.add(current)
                if chrom in seen:
                    raise DerivedError(
                        f"{path} is not coordinate-sorted. It was not sorted or rewritten.",
                        field="fragments",
                    )
                current = chrom
                last_start = -1
            if start < last_start:
                raise DerivedError(
                    f"{path} is not coordinate-sorted. It was not sorted or rewritten.",
                    field="fragments",
                )
            if not region:
                end = int(cols[2]) if cols[2].lstrip("-").isdigit() else start + 1
                if end <= start:
                    end = start + 1
                region = f"{chrom}:{start + 1}-{end}"
            last_start = start
            rows += 1
    if rows == 0:
        raise DerivedError(f"{path} has no fragment rows.", field="fragments")
    return region


def _tool_version(
    tool_path: str,
    tool_name: str,
    run: Runner,
    source: Path,
    runtime: IndexExecution,
) -> str:
    del source
    completed = run(_wrap(runtime, tool_path, ["--version"]), None)
    text = (completed.stdout or completed.stderr).strip().splitlines()
    if completed.returncode != 0 or not text:
        raise DerivedError(
            f"Could not read {tool_name} version from {tool_path}. "
            f"Exit {completed.returncode}.",
            field=tool_name,
        )
    return text[0]


def _default_runner(argv: list[str], cwd: str | None) -> ToolResult:
    _admit("index-command")
    completed = subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=False,
    )
    return ToolResult(completed.returncode, completed.stdout, completed.stderr)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    _admit("index-provenance")
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    partial.replace(path)


def _reject_symlink(path: Path, field: str) -> None:
    if path.is_symlink():
        raise DerivedError(f"Refusing to use a symlink for {field}: {path}", field=field)


def _remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.is_dir():
        return
    for child in list(path.iterdir()):
        _remove_tree(child)
    path.rmdir()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
