"""Default benchmark datasets and user-provided inputs.

Both modes produce a ``PreparedInput``. Preparation parameters are not chosen
here. A missing genome is an error; hg38 is not inferred.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import struct
import subprocess
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

from .mcp_resources import Fetch, InstallResult, ResourceError, default_fetch, install_resource
from .mcp_resources import Resource


class DatasetError(ValueError):
    def __init__(self, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class DatasetFile:
    role: str
    file_type: str
    filename: str
    source: str
    sha256: str
    md5: str
    nbytes: int | None
    required: bool
    acquisition: str = "download"
    derived_from: str = ""
    generator: str = ""
    index_format: str = ""


@dataclass(frozen=True)
class Dataset:
    id: str
    cell_line: str
    assay: str
    genome: str
    sample: str
    files: tuple[DatasetFile, ...]
    coordinate_system: str
    notes: str


@dataclass(frozen=True)
class PreparedInput:
    source: str
    sample: str
    assay: str
    genome: str
    input_kind: str
    files: dict[str, str]


_BAM_MAGIC = b"BAM\x01"
_BAI_MAGIC = b"BAI\x01"
_GZIP_MAGIC = b"\x1f\x8b"


class FileStore(Protocol):
    host: str
    remote: bool

    def require_file(self, path: str, field: str) -> str: ...

    def prefix(self, path: str, n: int) -> bytes: ...

    def text(self, path: str) -> str: ...


class LocalFileStore:
    """Reads the machine running this process. Used for mode=local only."""

    host = "local"
    remote = False

    def require_file(self, path: str, field: str) -> str:
        if not isinstance(path, str) or not path.strip():
            raise DatasetError(f"{field} is required.", field=field)
        target = Path(path)
        if not target.is_file():
            raise DatasetError(f"{field} does not exist or is not a file: {target}", field=field)
        if target.stat().st_size == 0:
            raise DatasetError(f"{field} is empty: {target}", field=field)
        try:
            with target.open("rb"):
                pass
        except OSError as exc:
            raise DatasetError(f"{field} is not readable: {target}", field=field) from exc
        return str(target)

    def prefix(self, path: str, n: int) -> bytes:
        return Path(path).read_bytes()[:n]

    def text(self, path: str) -> str:
        return Path(path).read_text(encoding="utf-8", errors="replace")


class ExecutorFileStore:
    """Reads files through the execution-host executor. Never stats the client disk."""

    remote = True

    def __init__(self, executor: Any, host: str) -> None:
        self.executor = executor
        self.host = host

    def require_file(self, path: str, field: str) -> str:
        if not isinstance(path, str) or not path.strip():
            raise DatasetError(f"{field} is required.", field=field)
        status = self.executor.probe_paths([path]).get(path)
        state = getattr(status, "state", "transport_error")
        detail = getattr(status, "detail", "")
        kind = getattr(status, "kind", "")
        if state == "transport_error":
            raise DatasetError(
                f"Could not check {field} on execution host {self.host}: {path}. "
                f"{detail} The local filesystem was not consulted.",
                field=field,
            )
        if state == "missing":
            raise DatasetError(
                f"{field} does not exist on execution host {self.host}: {path}",
                field=field,
            )
        if state == "inaccessible":
            raise DatasetError(
                f"{field} is not readable on execution host {self.host}: {path}. {detail}",
                field=field,
            )
        if kind == "directory":
            raise DatasetError(
                f"{field} is a directory on execution host {self.host}: {path}",
                field=field,
            )
        return path

    def prefix(self, path: str, n: int) -> bytes:
        result = self.executor.read_prefix(path, n)
        if not result.ok or not str(result.stdout or "").strip():
            raise DatasetError(
                f"Could not read {path} on execution host {self.host}. "
                f"{result.stderr} The local filesystem was not consulted.",
                field=path,
            )
        try:
            return base64.b64decode(str(result.stdout).strip(), validate=False)
        except ValueError as exc:
            raise DatasetError(
                f"Could not read {path} on execution host {self.host}: {exc}",
                field=path,
            ) from exc

    def text(self, path: str) -> str:
        return self.prefix(path, 65536).decode("utf-8", errors="replace")


def execution_file_store(mode: str, ssh_host: str) -> FileStore:
    """Local mode reads this machine. SSH reads only the configured host."""
    if mode != "ssh":
        return LocalFileStore()
    host = str(ssh_host or "").strip()
    if not host:
        raise DatasetError(
            "SSH execution has no ssh_host. Refusing to look for inputs on the local filesystem.",
            field="ssh_host",
        )
    from .config import ExecutionConfig
    from .executor import Executor

    return ExecutorFileStore(
        Executor(ExecutionConfig(mode="ssh", ssh_host=host, scheduler="none")),
        host,
    )
# pseudo-cutsite is the deaminase adaptation token (synthetic cut-site BAM),
# accepted here so an already-adapted BAM can be prepared. It is not a fifth assay.
_SUPPORTED_ASSAYS = frozenset({"ATAC-seq", "DNase-seq", "scATAC", "deaminase", "pseudo-cutsite"})


def load_dataset_manifest(path: str | Path) -> tuple[Dataset, ...]:
    source = Path(path)
    if not source.is_file():
        raise DatasetError(f"Dataset manifest does not exist: {source}", field="manifest")
    loaded = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("datasets"), list):
        raise DatasetError("Dataset manifest must contain a datasets list.", field="datasets")
    items = tuple(_parse_dataset(raw, index) for index, raw in enumerate(loaded["datasets"]))
    ids = [item.id for item in items]
    if len(ids) != len(set(ids)):
        raise DatasetError("Dataset ids must be unique.", field="datasets")
    return items


def require_dataset(manifest: tuple[Dataset, ...], dataset_id: str) -> Dataset:
    for item in manifest:
        if item.id == dataset_id:
            if not item.genome:
                raise DatasetError(
                    f"Dataset {dataset_id} has no genome. Specify the assembly before use.",
                    field="genome",
                )
            return item
    raise DatasetError(
        f"Dataset {dataset_id!r} is not in the manifest. No other dataset will be substituted.",
        field="dataset",
    )


def install_dataset_file(
    dataset: Dataset,
    file: DatasetFile,
    install_root: str | Path,
    *,
    fetch: Fetch | None = None,
) -> InstallResult:
    if file.acquisition == "generate":
        raise DatasetError(
            f"{dataset.id} {file.role} has no source URL. "
            "It is a derived index and is not downloaded by install_dataset_file.",
            field=file.role,
        )
    if not file.source:
        raise DatasetError(
            f"{dataset.id} {file.role} has no source. Configure a URL or supply the file. "
            "An incomplete dataset will not be used.",
            field=file.role,
        )
    if not file.sha256 and not file.md5:
        raise DatasetError(
            f"{dataset.id} {file.role} has no checksum.",
            field=file.role,
        )
    resource = Resource(
        name=f"{dataset.id}.{file.role}",
        type="dataset",
        version=dataset.genome,
        source=file.source,
        filename=file.filename,
        destination=f"datasets/{dataset.id}/{file.filename}",
        sha256=file.sha256,
        md5=file.md5,
        nbytes=file.nbytes,
        genomes=(dataset.genome,),
        dependencies=(),
        mandatory=file.required,
        validation="sha256" if file.sha256 else "md5",
    )
    try:
        return install_resource(resource, install_root, fetch=fetch or default_fetch)
    except ResourceError as exc:
        raise DatasetError(str(exc), field=file.role) from exc


def dataset_input(dataset: Dataset, installed: dict[str, str]) -> PreparedInput:
    missing = [item.role for item in dataset.files if item.required and item.role not in installed]
    if missing:
        raise DatasetError(
            f"{dataset.id} is missing required files: {', '.join(missing)}.",
            field="files",
        )
    kind = _kind_for_roles(set(installed))
    return PreparedInput(
        source=f"dataset:{dataset.id}",
        sample=dataset.sample,
        assay=dataset.assay,
        genome=dataset.genome,
        input_kind=kind,
        files=dict(installed),
    )


def validate_user_input(
    *,
    sample: str,
    assay: str,
    genome: str | None,
    bam: str | None = None,
    bam_index: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    fragments_index: str | None = None,
    barcodes: str | None = None,
    fastq_r1: str | None = None,
    fastq_r2: str | None = None,
    bedpe: str | None = None,
    store: FileStore | None = None,
) -> PreparedInput:
    if not isinstance(sample, str) or not sample.strip():
        raise DatasetError("sample is required.", field="sample")
    from .registry import normalize_assay

    canon_assay = normalize_assay(assay) if isinstance(assay, str) else ""
    if canon_assay not in _SUPPORTED_ASSAYS:
        detail = (
            "assay is required. ATAC-seq was not assumed."
            if not canon_assay
            else (
                f"Assay {assay!r} is not supported by this preparation path. "
                f"Supported assays: {', '.join(sorted(_SUPPORTED_ASSAYS))}. "
                "ATAC-seq was not assumed."
            )
        )
        raise DatasetError(detail, field="assay")
    if not isinstance(genome, str) or not genome.strip():
        raise DatasetError(
            "Genome assembly is not specified. Provide genome, for example hg38 or hg19, "
            "before preparation.",
            field="genome",
        )
    files: dict[str, str] = {}
    reader = store or LocalFileStore()
    if bam:
        files["bam"] = _validate_bam(bam, bam_index, reader, genome=genome.strip())
        if bam_index:
            files["bam_index"] = str(bam_index)
        else:
            files["bam_index"] = bam + ".bai"
    if peaks:
        files["peaks"] = _validate_peaks(peaks, reader)
    if fragments:
        files["fragments"] = _validate_gzip(fragments, "fragments", suffixes=(".tsv.gz", ".bed.gz"), store=reader)
        index = fragments_index or (fragments + ".tbi")
        files["fragments_index"] = _validate_gzip(index, "fragments_index", suffixes=(".tbi",), store=reader)
    if barcodes:
        files["barcodes"] = _validate_table(barcodes, "barcodes", reader)
    if fastq_r1 or fastq_r2:
        if not fastq_r1 or not fastq_r2:
            raise DatasetError(
                "Paired FASTQ preparation needs both fastq_r1 and fastq_r2.",
                field="fastq_r2",
            )
        files["fastq_r1"] = _validate_gzip(fastq_r1, "fastq_r1", suffixes=(".fq.gz", ".fastq.gz"), store=reader)
        files["fastq_r2"] = _validate_gzip(fastq_r2, "fastq_r2", suffixes=(".fq.gz", ".fastq.gz"), store=reader)
    if bedpe:
        files["bedpe"] = _validate_bedpe(bedpe, reader)
    if not files:
        raise DatasetError("No input files were provided.", field="files")
    return PreparedInput(
        source="user",
        sample=sample.strip(),
        assay=canon_assay,
        genome=genome.strip(),
        input_kind=_kind_for_roles(set(files)),
        files=files,
    )


def _kind_for_roles(roles: set[str]) -> str:
    if "fragments" in roles:
        return "fragments"
    if "bedpe" in roles:
        return "bedpe"
    if "fastq_r1" in roles:
        return "fastq_pair"
    if "bam" in roles:
        return "aligned_bam"
    raise DatasetError("The supplied files do not form a supported input.", field="files")


def _bgzf_block_size(extra: bytes) -> int | None:
    """Return the BGZF BSIZE value from a gzip extra field, if the BC subfield is present."""
    offset = 0
    while offset + 4 <= len(extra):
        sub_id = extra[offset:offset + 2]
        length = struct.unpack_from("<H", extra, offset + 2)[0]
        start = offset + 4
        if start + length > len(extra):
            return None
        if sub_id == b"BC" and length == 2:
            return struct.unpack_from("<H", extra, start)[0]
        offset = start + length
    return None


def _alignment_payload(data: bytes) -> tuple[str, bytes]:
    """Classify raw BAM/BAI bytes or the first BGZF block.

    Returns ``(kind, payload)``. ``kind`` is ``plain``, ``bgzf``, ``truncated``,
    ``gzip``, or ``not_alignment``. Arbitrary gzip is ``gzip`` and is not accepted.
    """
    if len(data) >= 4 and data[:4] in (_BAM_MAGIC, _BAI_MAGIC):
        return "plain", data[:4]
    if len(data) < 2 or data[:2] != _GZIP_MAGIC:
        return "not_alignment", b""
    if len(data) < 12 or data[2] != 8 or not (data[3] & 0x04):
        return "gzip" if len(data) >= 4 else "truncated", b""
    extra_len = struct.unpack_from("<H", data, 10)[0]
    header_end = 12 + extra_len
    if len(data) < header_end:
        return "truncated", b""
    block_size = _bgzf_block_size(data[12:header_end])
    if block_size is None:
        return "gzip", b""
    block_len = block_size + 1
    if block_len < header_end + 8 or len(data) < block_len:
        return "truncated", b""
    try:
        payload = zlib.decompress(data[header_end:block_len - 8], wbits=-15)
    except zlib.error:
        return "truncated", b""
    return "bgzf", payload


def _require_alignment(store: FileStore, path: str, field: str, magic: bytes, label: str) -> None:
    kind, payload = _alignment_payload(store.prefix(path, 65536))
    if kind in {"plain", "bgzf"} and payload[:4] == magic:
        return
    if kind == "truncated":
        raise DatasetError(
            f"{path} is a truncated BGZF stream, not a readable {label}.",
            field=field,
        )
    if kind == "gzip":
        raise DatasetError(
            f"{path} is gzip compressed but is not a BGZF {label}.",
            field=field,
        )
    if kind == "bgzf":
        raise DatasetError(
            f"{path} is BGZF but does not start with a {label} header.",
            field=field,
        )
    raise DatasetError(f"{path} is not a {label} file (missing {label} magic).", field=field)


# Primary contig lengths. A BAM is checked against the declared genome only.
# A matching length from another assembly is reported and is not substituted.
_PRIMARY_CONTIG_LENGTHS: dict[str, dict[str, int]] = {
    "hg38": {"chr1": 248956422, "chr2": 242193529, "chrX": 156040895, "chrM": 16569},
    "hg19": {"chr1": 249250621, "chr2": 243199373, "chrX": 155270560, "chrM": 16571},
    "mm10": {"chr1": 195471971, "chr2": 182113224, "chrX": 171031299, "chrM": 16299},
    "mm39": {"chr1": 195154279, "chr2": 181755017, "chrX": 169476592, "chrM": 16299},
}


def _validate_bam(path: str, index: str | None, store: FileStore, *, genome: str) -> str:
    bam = store.require_file(path, "bam")
    if bam.lower().endswith(".cram"):
        raise DatasetError("CRAM is not supported by this preparation path.", field="bam")
    if not bam.lower().endswith((".bam", ".bam.gz")):
        kind, payload = _alignment_payload(store.prefix(bam, 65536))
        if kind in {"plain", "bgzf"} and payload[:4] == _BAM_MAGIC:
            raise DatasetError(
                f"{bam} contains BAM data, but its name is not .bam. "
                "Rename the file. Assay was not inferred from the contents.",
                field="bam",
            )
        raise DatasetError(
            f"Unsupported BAM filename: {Path(bam).name}. Expected a .bam file.",
            field="bam",
        )
    _require_alignment(store, bam, "bam", _BAM_MAGIC, "BAM")
    bai = index if index else bam + ".bai"
    store.require_file(bai, "bam_index")
    _require_alignment(store, bai, "bam_index", _BAI_MAGIC, "BAI")
    kind, _payload = _alignment_payload(store.prefix(bam, 65536))
    if kind == "bgzf" and Path(bam).is_file():
        _inspect_coordinate_bam(bam, bai, genome)
    return bam


def _inspect_coordinate_bam(bam: str, index: str, genome: str) -> None:
    """Read a real BAM header, records, and index. Magic bytes are not enough.

    pysam runs in the host-bio interpreter. This process keeps the contig
    checks and does not put that environment on ``sys.path``.
    """
    facts = _host_bio_bam_facts(bam, index)
    order = str(facts.get("sort_order") or "")
    if order != "coordinate":
        raise DatasetError(
            f"{bam} sort order is {order or 'missing'}. Coordinate-sorted alignments are required.",
            field="bam",
        )
    sequences = list(facts.get("sequences") or [])
    if not sequences:
        raise DatasetError(f"{bam} has no contig in its header.", field="bam")
    n_records = int(facts.get("n_records") or 0)
    indexed = int(facts.get("indexed") or 0)
    if n_records == 0:
        raise DatasetError(f"{bam} contains no alignment records.", field="bam")
    if indexed != n_records:
        raise DatasetError(
            f"Index {index} does not match {bam}: the index counts {indexed} records "
            f"and the BAM contains {n_records}.",
            field="bam_index",
        )
    _require_declared_contigs(bam, sequences, genome)


def _host_bio_python() -> str:
    from .runtime_resolver import resolve_runtime

    try:
        info = resolve_runtime("host-bio", create=False)
    except Exception as exc:
        raise DatasetError(
            "The host-bio runtime for local BAM checks is unavailable "
            f"({exc}). Create it with scripts/setup_mcp_venv.sh --host-bio. "
            "MCP startup does not use this environment.",
            field="bam",
        ) from exc
    return info["interpreter"]


def _host_bio_bam_facts(bam: str, index: str) -> dict[str, Any]:
    python = _host_bio_python()
    agent = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["PYTHONPATH"] = str(agent)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    timeout = _host_bio_timeout()
    try:
        result = subprocess.run(
            [python, "-m", "mcp_footprint.host_bio_bam"],
            input=json.dumps({"bam": bam, "index": index}),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(agent.parent),
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DatasetError(
            f"{bam} was not accepted: the host-bio BAM probe exceeded {timeout} seconds.",
            field="bam",
        ) from exc
    except OSError as exc:
        raise DatasetError(
            f"{bam} was not accepted: the host-bio interpreter could not be started ({exc}).",
            field="bam",
        ) from exc
    payload = _host_bio_payload(result.stdout)
    if payload is None:
        detail = (result.stderr or result.stdout or "").strip()
        raise DatasetError(
            f"{bam} was not accepted: the host-bio probe exited {result.returncode} "
            f"without a result{': ' + detail if detail else ''}.",
            field="bam",
        )
    if payload.get("ok") is True and result.returncode == 0:
        return payload
    kind = str(payload.get("kind") or "")
    message = str(payload.get("message") or "host-bio probe failed")
    if kind == "read":
        raise DatasetError(f"{bam} could not be read as a BAM: {message}", field="bam")
    if kind == "import":
        raise DatasetError(
            f"{bam} is BGZF, but the host-bio interpreter cannot import pysam ({message}). "
            "Install it with scripts/setup_mcp_venv.sh --host-bio.",
            field="bam",
        )
    raise DatasetError(
        f"{bam} was not accepted by the host-bio probe ({kind or 'error'}: {message}).",
        field="bam",
    )


def _host_bio_timeout() -> float | None:
    raw = os.environ.get("YETI_HOST_BIO_BAM_TIMEOUT", "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return seconds


def _host_bio_payload(stdout: str) -> dict[str, Any] | None:
    line = ""
    for candidate in reversed(stdout.splitlines()):
        if candidate.strip():
            line = candidate.strip()
            break
    if not line:
        return None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _require_declared_contigs(bam: str, sequences: list[dict[str, Any]], genome: str) -> None:
    catalog = _PRIMARY_CONTIG_LENGTHS.get(genome)
    if catalog is None:
        raise DatasetError(
            f"Genome {genome!r} is not hg38, hg19, mm39, or mm10. "
            "No assembly was selected in its place.",
            field="genome",
        )
    matched = False
    for item in sequences:
        name = str(item.get("SN") or "")
        try:
            length = int(item.get("LN") or 0)
        except (TypeError, ValueError):
            length = 0
        if name in catalog:
            expected = catalog[name]
            if length != expected:
                others = [
                    other for other, table in _PRIMARY_CONTIG_LENGTHS.items()
                    if table.get(name) == length
                ]
                matched_other = f" The length matches {others[0]}." if others else ""
                raise DatasetError(
                    f"{bam} contig {name} has length {length}, which does not match "
                    f"{genome} ({expected}).{matched_other} The declared genome was not changed.",
                    field="bam",
                )
            matched = True
            continue
        for other, table in _PRIMARY_CONTIG_LENGTHS.items():
            if table.get(name) == length:
                raise DatasetError(
                    f"{bam} contig {name} length {length} matches {other}, "
                    f"not the declared genome {genome}.",
                    field="bam",
                )
    if not matched:
        names = ", ".join(str(item.get("SN") or "") for item in sequences) or "(none)"
        raise DatasetError(
            f"{bam} has no {genome} primary contig ({names}). No other genome was assumed.",
            field="bam",
        )


def _validate_peaks(path: str, store: FileStore) -> str:
    peak = store.require_file(path, "peaks")
    name = Path(peak).name.lower()
    if name.endswith(".bed.gz") or name.endswith(".narrowpeak.gz"):
        _validate_gzip(peak, "peaks", suffixes=(".bed.gz", ".narrowpeak.gz"), store=store)
        return peak
    if not (name.endswith(".bed") or name.endswith(".narrowpeak")):
        raise DatasetError(
            f"Unsupported peak format: {Path(peak).name}. Expected BED or narrowPeak.",
            field="peaks",
        )
    line = ""
    for raw in store.text(peak).splitlines():
        if raw.strip() and not raw.startswith(("track", "browser", "#")):
            line = raw
            break
    cols = line.split("\t") if line else []
    if len(cols) < 3 or " " in cols[0]:
        raise DatasetError(
            f"{peak} does not look like a BED interval (expected at least 3 tab-separated columns).",
            field="peaks",
        )
    return peak


def _validate_bedpe(path: str, store: FileStore) -> str:
    bedpe = store.require_file(path, "bedpe")
    name = Path(bedpe).name.lower()
    if name.endswith(".gz"):
        return _validate_gzip(bedpe, "bedpe", suffixes=(".bedpe.gz",), store=store)
    if not name.endswith(".bedpe"):
        raise DatasetError(f"Unsupported BEDPE format: {Path(bedpe).name}.", field="bedpe")
    return bedpe


def _validate_gzip(path: str, field: str, *, suffixes: tuple[str, ...], store: FileStore) -> str:
    target = store.require_file(path, field)
    if not Path(target).name.lower().endswith(suffixes):
        raise DatasetError(
            f"Unsupported {field} format: {Path(target).name}. Expected one of {', '.join(suffixes)}.",
            field=field,
        )
    raw = store.prefix(target, 65536)
    if not raw:
        raise DatasetError(f"{target} is empty.", field=field)
    if raw[:2] != _GZIP_MAGIC:
        raise DatasetError(f"{target} is not gzip compressed.", field=field)
    if not store.remote and Path(target).is_file():
        try:
            with gzip.open(target, "rb") as handle:
                chunk = handle.read(1)
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
            raise DatasetError(f"{target} is not a readable gzip file.", field=field) from exc
        if not chunk:
            raise DatasetError(f"{target} is gzip compressed but contains no records.", field=field)
        return target
    try:
        payload = gzip.decompress(raw)
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return target
    if not payload.strip():
        raise DatasetError(f"{target} is gzip compressed but contains no records.", field=field)
    return target


def _validate_table(path: str, field: str, store: FileStore) -> str:
    target = store.require_file(path, field)
    name = Path(target).name.lower()
    if name.endswith(".gz"):
        return _validate_gzip(target, field, suffixes=(".txt.gz", ".tsv.gz"), store=store)
    if not name.endswith((".txt", ".tsv")):
        raise DatasetError(f"Unsupported {field} format: {Path(target).name}.", field=field)
    if not any(line.strip() for line in store.text(target).splitlines()):
        raise DatasetError(f"{target} has no {field} rows.", field=field)
    return target


def _readable(path: str, field: str) -> Path:
    if not isinstance(path, str) or not path.strip():
        raise DatasetError(f"{field} is required.", field=field)
    target = Path(path)
    if not target.is_file():
        raise DatasetError(f"{field} does not exist or is not a file: {target}", field=field)
    try:
        with target.open("rb"):
            pass
    except OSError as exc:
        raise DatasetError(f"{field} is not readable: {target}", field=field) from exc
    return target


def _parse_dataset(raw: Any, index: int) -> Dataset:
    field = f"datasets[{index}]"
    if not isinstance(raw, dict):
        raise DatasetError(f"{field} must be a mapping.", field=field)
    genome = str(raw.get("genome") or "").strip()
    if not genome:
        raise DatasetError(
            f"{field}.genome is required. The loader does not infer hg38.",
            field=f"{field}.genome",
        )
    files_raw = raw.get("files")
    if not isinstance(files_raw, list) or not files_raw:
        raise DatasetError(f"{field}.files is required.", field=field)
    files = tuple(_parse_file(item, f"{field}.files[{i}]") for i, item in enumerate(files_raw))
    _validate_acquisition(files, field)
    prep = raw.get("preprocessing") or {}
    if not isinstance(prep, dict):
        raise DatasetError(f"{field}.preprocessing must be a mapping.", field=field)
    coordinate_system = str(prep.get("coordinate_system") or genome)
    if coordinate_system != genome:
        raise DatasetError(
            f"{field} genome {genome!r} does not match coordinate_system {coordinate_system!r}. "
            "No other assembly will be substituted.",
            field=f"{field}.genome",
        )
    return Dataset(
        id=str(raw.get("id") or "").strip() or (_raise(field)),
        cell_line=str(raw.get("cell_line") or "").strip(),
        assay=str(raw.get("assay") or "").strip(),
        genome=genome,
        sample=str(raw.get("sample") or "").strip(),
        files=files,
        coordinate_system=coordinate_system,
        notes=str(prep.get("notes") or ""),
    )


def _parse_file(raw: Any, field: str) -> DatasetFile:
    if not isinstance(raw, dict):
        raise DatasetError(f"{field} must be a mapping.", field=field)
    nbytes = raw.get("bytes")
    if nbytes is not None and (isinstance(nbytes, bool) or not isinstance(nbytes, int)):
        raise DatasetError(f"{field}.bytes must be an integer or empty.", field=field)
    acquisition = str(raw.get("acquisition") or "").strip()
    generator = str(raw.get("generator") or "").strip()
    if not acquisition:
        acquisition = "generate" if generator else "download"
    if acquisition not in ("download", "generate"):
        raise DatasetError(f"{field}.acquisition must be download or generate.", field=field)
    return DatasetFile(
        role=str(raw.get("role") or "").strip(),
        file_type=str(raw.get("file_type") or "").strip(),
        filename=str(raw.get("filename") or "").strip(),
        source=str(raw.get("source") or "").strip(),
        sha256=str(raw.get("sha256") or "").strip().lower(),
        md5=str(raw.get("md5") or "").strip().lower(),
        nbytes=nbytes if isinstance(nbytes, int) else None,
        required=bool(raw.get("required", True)),
        acquisition=acquisition,
        derived_from=str(raw.get("derived_from") or "").strip(),
        generator=generator,
        index_format=str(raw.get("index_format") or "").strip(),
    )


def _validate_acquisition(files: tuple[DatasetFile, ...], field: str) -> None:
    from .derived_resources import GENERATORS

    by_role = {item.role: item for item in files}
    for item in files:
        if item.acquisition != "generate":
            if item.generator or item.derived_from:
                raise DatasetError(
                    f"{field} {item.role} declares generation fields but acquisition is download.",
                    field=item.role,
                )
            continue
        spec = GENERATORS.get(item.generator)
        if spec is None:
            raise DatasetError(
                f"{field} {item.role} generator {item.generator!r} is unknown. "
                "CSI is not selected in its place.",
                field=item.role,
            )
        if item.source:
            raise DatasetError(
                f"{field} {item.role} has a source URL and a generator. "
                "A derived index is not given an invented download.",
                field=item.role,
            )
        if item.index_format and item.index_format != spec["index_format"]:
            raise DatasetError(
                f"{field} {item.role} index_format {item.index_format!r} does not match "
                f"{spec['index_format']}. The format was not switched.",
                field=item.role,
            )
        parent = by_role.get(item.derived_from)
        if parent is None or parent.acquisition != "download":
            raise DatasetError(
                f"{field} {item.role} must derive from a downloadable file.",
                field=item.role,
            )
        if parent.role not in spec["input_roles"]:
            raise DatasetError(
                f"{field} {item.role} cannot be generated from role {parent.role}.",
                field=item.role,
            )


def _raise(field: str) -> str:
    raise DatasetError(f"{field}.id is required.", field=field)
