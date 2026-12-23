"""One local entry for the chromosome compatibility gate.

Callers that already hold a genome, a BAM, peaks, or a reference path use this
instead of a second alias table. Remote paths that are not on this host are
left unchecked; the report is not a substitute for the execution-host probe.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_MODULE_NAME = "yeti_chromosome_compatibility"


def implementation():
    """Load the single driver implementation and keep its reference cache."""
    loaded = sys.modules.get(_MODULE_NAME)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "chromosome_compatibility.py"
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"chromosome compatibility module is missing: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _existing_file(path: str | None) -> str | None:
    if not path or not str(path).strip():
        return None
    file = Path(str(path).strip())
    if file.is_file():
        return str(file)
    return None


def _existing_fasta(path: str | None) -> str | None:
    found = _existing_file(path)
    if found:
        return found
    if path and Path(str(path) + ".fai").is_file():
        return str(path)
    return None


def _confirmation(value: str | None) -> str:
    if value in {"confirmed", "inferred", "missing"}:
        return value
    return "missing"


def unchecked_report(
    *,
    genome: str | None = None,
    genome_confirmation: str | None = None,
    unread: list[str] | None = None,
    note: str = "Inputs are not readable on this host. This result is not PASS.",
) -> dict[str, Any]:
    """A named input that this host could not read. Never a PASS."""
    stated = implementation().canonical_assembly(genome) if genome else None
    confirmation = _confirmation(genome_confirmation)
    if stated is None:
        confirmation = "missing"
    return {
        "status": "unchecked",
        "execution_gate": "not_verified",
        "genome_assembly": None,
        "stated_genome": stated,
        "genome_confirmation": confirmation,
        "unchecked_inputs": list(unread or []),
        "inputs_checked": [],
        "chromosome_aliases_resolved": [],
        "chromosome_lengths_checked": [],
        "block_reasons": [],
        "warnings": ["chromosome compatibility was not verified on this host; this is not PASS"],
        "note": note,
        "source_provenance": [],
    }


def pending_report(
    *,
    path: str,
    peaks_origin: str = "macs2",
    note: str = "The file is not readable yet. This result is not PASS.",
) -> dict[str, Any]:
    """A caller product that does not exist yet. Checked again once it is readable."""
    return {
        "status": "pending",
        "execution_gate": "not_verified",
        "peaks_origin": peaks_origin,
        "unchecked_inputs": [path],
        "expected_path": path,
        "validator": "chromosome_compatibility.validate_generated_peaks",
        "block_reasons": [],
        "warnings": ["generated file is not readable yet; this is not PASS"],
        "note": note,
        "source_provenance": [],
    }


def check_local_inputs(
    *,
    genome: str | None = None,
    genome_confirmation: str | None = None,
    bam: str | None = None,
    peaks: str | None = None,
    peaks_origin: str = "user",
    fasta: str | None = None,
    fai: str | None = None,
    chrom_sizes: str | None = None,
    fimo: str | None = None,
    footprint_bed: str | None = None,
    fragments: str | None = None,
    bedpe: str | None = None,
    manifest: dict[str, Any] | str | None = None,
    caller: str | None = None,
    caller_profile: dict[str, Any] | None = None,
    requested_chromosomes: list[str] | str | None = None,
    require_reference: bool = True,
) -> dict[str, Any] | None:
    """Validate readable assay files. Named files this host cannot read stay unchecked."""
    named = {
        "bam": bam,
        "peaks": peaks,
        "fimo": fimo,
        "footprints": footprint_bed,
        "fragments": fragments,
        "bedpe": bedpe,
    }
    bam_path = _existing_file(bam)
    peaks_path = _existing_file(peaks)
    fimo_path = _existing_file(fimo)
    footprint_path = _existing_file(footprint_bed)
    fragments_path = _existing_file(fragments)
    bedpe_path = _existing_file(bedpe)
    unread = [role for role, path in named.items() if path and str(path).strip() and not _existing_file(path)]
    ref_named = [
        role for role, path in (("fai", fai), ("fasta", fasta), ("chrom_sizes", chrom_sizes))
        if path and str(path).strip()
    ]
    ref_readable = bool(_existing_file(fai) or _existing_file(chrom_sizes) or (fasta and Path(str(fasta) + ".fai").is_file()))
    if require_reference and not ref_readable:
        require_reference = False
        unread = list(dict.fromkeys([*unread, *(ref_named or ["reference"])]))
    if not any((bam_path, peaks_path, fimo_path, footprint_path, fragments_path, bedpe_path)):
        if not unread:
            return None
        return unchecked_report(
            genome=genome,
            genome_confirmation=genome_confirmation,
            unread=unread,
        )
    beds = []
    if footprint_path:
        beds.append({"path": footprint_path, "role": "footprints", "origin": "result", "system": "bed"})
    if fragments_path:
        beds.append({"path": fragments_path, "role": "fragments", "origin": "user", "system": "bed"})
    if bedpe_path:
        beds.append({"path": bedpe_path, "role": "bedpe", "origin": "user", "system": "bed"})
    module = implementation()
    report = module.validate_inputs(
        genome=genome,
        genome_confirmation=genome_confirmation,
        bam=bam_path,
        beds=beds,
        peaks=peaks_path,
        peaks_origin=peaks_origin,
        fai=_existing_file(fai),
        fasta=_existing_fasta(fasta),
        chrom_sizes=_existing_file(chrom_sizes),
        fimo=fimo_path,
        manifest=manifest,
        caller=caller,
        caller_profile=caller_profile,
        requested_chromosomes=requested_chromosomes,
        require_reference=require_reference,
    )
    if unread and isinstance(report, dict):
        report = dict(report)
        report["unchecked_inputs"] = unread
        if report.get("status") == "PASS":
            report["status"] = "WARNING"
            report["warnings"] = list(report.get("warnings") or []) + [
                "named inputs were not readable on this host: " + ", ".join(unread)
            ]
    return report


def reconcile_reports(
    stored: dict[str, Any] | None,
    fresh: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Keep an earlier PASS, WARNING, or BLOCKED status visible when a recheck cannot read the files."""
    if not isinstance(stored, dict):
        stored = None
    if not isinstance(fresh, dict):
        fresh = None
    if fresh and fresh.get("status") == "BLOCKED":
        out = dict(fresh)
        if stored:
            out["prior_status"] = stored.get("status")
            out["prior_execution_gate"] = stored.get("execution_gate")
            out["prior_genome_confirmation"] = stored.get("genome_confirmation")
        return out
    if stored and stored.get("status") == "BLOCKED":
        out = dict(stored)
        if fresh:
            out["host_recheck_status"] = fresh.get("status")
        return out
    if fresh and fresh.get("status") in {"PASS", "WARNING"}:
        out = dict(fresh)
        if stored and (
            stored.get("status") != fresh.get("status")
            or stored.get("genome_confirmation") != fresh.get("genome_confirmation")
        ):
            out["prior_status"] = stored.get("status")
            out["prior_genome_confirmation"] = stored.get("genome_confirmation")
        return out
    if stored and stored.get("status") in {"PASS", "WARNING", "BLOCKED"}:
        out = dict(stored)
        if fresh and fresh.get("status") in {"unchecked", "pending"}:
            out["host_recheck_status"] = fresh.get("status")
            out["host_recheck_note"] = fresh.get("note")
        return out
    return fresh or stored


def supplement_report(
    stored: dict[str, Any] | None,
    fresh: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Add a later check without replacing an earlier status. A new BLOCKED check still blocks."""
    if not isinstance(fresh, dict):
        blocked = isinstance(stored, dict) and stored.get("status") == "BLOCKED"
        return (stored if isinstance(stored, dict) else None), blocked
    if not isinstance(stored, dict) or stored.get("status") not in {"PASS", "WARNING", "BLOCKED"}:
        return fresh, fresh.get("status") == "BLOCKED"
    blocked = fresh.get("status") == "BLOCKED" or stored.get("status") == "BLOCKED"
    if (
        fresh.get("status") == stored.get("status")
        and fresh.get("execution_gate") == stored.get("execution_gate")
        and fresh.get("genome_confirmation") == stored.get("genome_confirmation")
    ):
        return stored, stored.get("status") == "BLOCKED"
    merged = dict(stored)
    merged["result_check"] = {
        "stage": "result",
        "status": fresh.get("status"),
        "execution_gate": fresh.get("execution_gate"),
        "genome_confirmation": fresh.get("genome_confirmation"),
        "genome_assembly": fresh.get("genome_assembly"),
        "block_reasons": list(fresh.get("block_reasons") or []),
        "warnings": list(fresh.get("warnings") or []),
    }
    inspections = list(merged.get("inspections") or [])
    if not inspections and stored.get("status"):
        inspections.append({
            "stage": "local",
            "status": stored.get("status"),
            "execution_gate": stored.get("execution_gate"),
            "genome_confirmation": stored.get("genome_confirmation"),
            "executor_id": stored.get("executor_id"),
        })
    inspections.append(merged["result_check"])
    merged["inspections"] = inspections
    return merged, blocked


def load_stored_report(run_dir: str | None) -> dict[str, Any] | None:
    """Read the compatibility report written into spec.json. Does not recompute it."""
    if not run_dir:
        return None
    path = Path(str(run_dir)) / "spec.json"
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    report = body.get("chromosome_compatibility") if isinstance(body, dict) else None
    if not isinstance(report, dict):
        return None
    history = body.get("chromosome_inspections")
    if not isinstance(history, list) or not history:
        return report
    merged = dict(report)
    inspections = list(merged.get("inspections") or [])
    seen = {
        (row.get("stage"), row.get("executor_id"), row.get("inspected_at"))
        for row in inspections
        if isinstance(row, dict)
    }
    for row in history:
        if not isinstance(row, dict):
            continue
        key = (row.get("stage"), row.get("executor_id"), row.get("inspected_at"))
        if key in seen:
            continue
        inspections.append(row)
        seen.add(key)
    merged["inspections"] = inspections
    remote_rows = [row for row in inspections if row.get("stage") == "remote_pre_submission"]
    if remote_rows:
        merged["remote_pre_submission"] = remote_rows[-1]
    if any(row.get("status") == "BLOCKED" for row in remote_rows) and merged.get("status") != "BLOCKED":
        merged["status"] = "BLOCKED"
        merged["execution_gate"] = "block"
        reasons = list(merged.get("block_reasons") or [])
        reasons.append("remote pre-submission inspection blocked")
        merged["block_reasons"] = reasons
    return merged


def launch_from_spec(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """Re-apply the same gate to a stored spec. Specs with no chromosome record are left alone."""
    if not isinstance(spec, dict):
        return None
    stored = spec.get("chromosome_compatibility")
    inputs = spec.get("chromosome_inputs")
    stored_report = stored if isinstance(stored, dict) else None
    if not isinstance(inputs, dict) and stored_report is None:
        return None
    fresh = None
    if isinstance(inputs, dict):
        profile = inputs.get("caller_profile")
        fresh = check_local_inputs(
            genome=inputs.get("genome"),
            genome_confirmation=inputs.get("genome_confirmation"),
            bam=inputs.get("bam"),
            peaks=inputs.get("peaks"),
            peaks_origin=str(inputs.get("peaks_origin") or "user"),
            fasta=inputs.get("fasta"),
            fai=inputs.get("fai"),
            chrom_sizes=inputs.get("chrom_sizes"),
            fimo=inputs.get("fimo"),
            footprint_bed=inputs.get("footprint_bed"),
            fragments=inputs.get("fragments"),
            bedpe=inputs.get("bedpe"),
            caller=inputs.get("caller"),
            caller_profile=profile if isinstance(profile, dict) else None,
            requested_chromosomes=inputs.get("requested_chromosomes"),
            require_reference=bool(inputs.get("require_reference", True)),
        )
    return reconcile_reports(stored_report, fresh)


def execution_block(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Ask the user to confirm and correct a chromosome mismatch. Do not run."""
    if not report or report.get("status") != "BLOCKED":
        return None
    reasons = report.get("block_reasons") or ["chromosome compatibility failed"]
    detail = "; ".join(str(item) for item in reasons[:5])
    return {
        "ok": False,
        "needs_confirmation": True,
        "needs_input": ["bam", "peaks", "reference"],
        "execution_ready": False,
        "submitted": False,
        "executed": False,
        "error": "chromosome names or lengths do not match: " + detail,
        "chromosome_compatibility": report,
        "ask": (
            "The chromosome names, reference lengths, or coordinates do not match. "
            "Confirm this report and change the BAM, peaks, or reference so they agree. "
            "The run stays stopped until the inputs are corrected."
        ),
        "next": (
            "Show the chromosome report to the user. Ask them to confirm the mismatch "
            "and change the inputs. Do not modify the files, and do not start the caller "
            "or a Slurm submit until a later check passes."
        ),
    }


_BAM_HEADER_PROGRAM = """
import struct, sys
path = sys.argv[1]
limit = 8000000
with open(path, "rb") as handle:
    magic = handle.read(4)
    if magic == b"BAM\\x01":
        raw = handle.read(4)
        if len(raw) < 4:
            raise SystemExit(2)
        length = struct.unpack("<i", raw)[0]
        if length < 0 or length > limit:
            raise SystemExit(3)
        sys.stdout.write(handle.read(length).decode("utf-8", "replace"))
    else:
        blob = magic
        while True:
            line = handle.readline()
            if not line:
                break
            blob += line
            if len(blob) > limit:
                raise SystemExit(3)
            if not line.startswith(b"@"):
                blob = blob[:-len(line)]
                break
        sys.stdout.write(blob.decode("utf-8", "replace"))
"""

_REFERENCE_ROLES = ("fai", "fasta", "chrom_sizes")
_CHUNK = 4000


def _executor_mode(executor: Any) -> str:
    return str(getattr(getattr(executor, "cfg", None), "mode", "") or "")


def _executor_identity(executor: Any) -> str:
    cfg = getattr(executor, "cfg", None)
    explicit = str(getattr(cfg, "executor_id", "") or "").strip()
    if explicit:
        return explicit
    host = str(getattr(cfg, "ssh_host", "") or "").strip()
    return host or "local"


def _quote_remote(path: str) -> str:
    text = str(path or "")
    if not text.strip() or any(char in text for char in "\n\r\x00"):
        raise ValueError("unsafe remote path")
    return shlex.quote(text)


def _run_read(executor: Any, command: str, input_text: str | None = None) -> Any:
    """Read-only remote command. effect=False keeps it out of the caller launch."""
    run = executor.run
    try:
        if input_text is None:
            return run(command, timeout=60, effect=False)
        return run(command, timeout=60, effect=False, input_text=input_text)
    except TypeError:
        return run(command)


def _probe(executor: Any, path: str) -> tuple[str, str]:
    try:
        quoted = _quote_remote(path)
    except ValueError as exc:
        return "unsafe", str(exc)
    command = (
        f"if [ ! -e {quoted} ]; then echo missing; "
        f"elif [ ! -r {quoted} ]; then echo unreadable; "
        f"else echo readable; fi"
    )
    try:
        result = _run_read(executor, command)
    except OSError as exc:
        return "transport_error", str(exc)
    if not getattr(result, "ok", False):
        return "transport_error", str(getattr(result, "stderr", "") or "remote read failed")
    lines = str(getattr(result, "stdout", "") or "").strip().splitlines()
    state = lines[-1] if lines else "transport_error"
    if state not in {"missing", "unreadable", "readable"}:
        return "transport_error", state
    return state, ""


def _remote_size(executor: Any, path: str) -> int | None:
    try:
        quoted = _quote_remote(path)
    except ValueError:
        return None
    result = _run_read(executor, f"stat -c %s {quoted}")
    if not getattr(result, "ok", False):
        return None
    text = str(getattr(result, "stdout", "") or "").strip()
    return int(text) if text.isdigit() else None


def _remote_text_source(path: str) -> str:
    """Stream path as text. A gzip payload is decompressed; sed never sees the compressed bytes."""
    quoted = _quote_remote(path)
    if str(path).lower().endswith((".gz", ".bgz")):
        return f"gzip -dc -- {quoted} 2>/dev/null"
    return f"cat -- {quoted}"


def _iter_remote_lines(executor: Any, path: str) -> Iterable[str]:
    source = _remote_text_source(path)
    start = 1
    while True:
        end = start + _CHUNK - 1
        result = _run_read(executor, f"{source} | sed -n '{start},{end}p'")
        if not getattr(result, "ok", False):
            detail = str(getattr(result, "stderr", "") or "remote stream failed")
            raise OSError(detail)
        lines = str(getattr(result, "stdout", "") or "").splitlines()
        if not lines:
            break
        for line in lines:
            yield line
        if len(lines) < _CHUNK:
            break
        start += _CHUNK


def _bam_header_text(executor: Any, path: str) -> str:
    quoted = _quote_remote(path)
    result = _run_read(executor, f"python3 - {quoted}", input_text=_BAM_HEADER_PROGRAM)
    if not getattr(result, "ok", False):
        detail = str(getattr(result, "stderr", "") or "BAM header read failed")
        raise OSError(detail)
    return str(getattr(result, "stdout", "") or "")


def _scheduled(inputs: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    raw = inputs.get("scheduled_outputs")
    if not isinstance(raw, list):
        return found
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        producer = str(item.get("producer") or "").strip()
        if path and producer:
            found[path] = producer
    return found


def _current_task_id() -> str | None:
    try:
        from .task_continuation import bound_task_id
    except ImportError:
        return None
    try:
        value = bound_task_id()
    except Exception:
        return None
    text = str(value or "").strip()
    return text or None


def submission_block(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Refuse launch on BLOCKED or on a required check that did not complete."""
    if not report:
        return None
    blocked = execution_block(report)
    if blocked:
        blocked["submitted"] = False
        blocked["executed"] = False
        return blocked
    status = report.get("status")
    if status in {"PASS", "WARNING", "pending"}:
        return None
    return {
        "ok": False,
        "submitted": False,
        "executed": False,
        "execution_ready": False,
        "error": (
            "chromosome compatibility was not verified on the selected executor; "
            "this is not PASS"
        ),
        "chromosome_compatibility": report,
    }


def inspect_remote_inputs(
    executor: Any,
    inputs: dict[str, Any],
    *,
    task_id: str | None = None,
    executor_id: str | None = None,
    stored: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read remote metadata and decide with the existing compatibility engine."""
    module = implementation()
    engine = module
    chosen_id = executor_id or _executor_identity(executor)
    task = task_id if task_id is not None else _current_task_id()
    scheduled = _scheduled(inputs)
    named = {
        "bam": inputs.get("bam"),
        "peaks": inputs.get("peaks"),
        "fimo": inputs.get("fimo"),
        "footprints": inputs.get("footprint_bed"),
        "fragments": inputs.get("fragments"),
        "bedpe": inputs.get("bedpe"),
        "bed": inputs.get("bed"),
        "fai": inputs.get("fai"),
        "fasta": inputs.get("fasta"),
        "chrom_sizes": inputs.get("chrom_sizes"),
    }
    metadata: dict[str, Any] = {}
    pending: list[str] = []
    unchecked: list[str] = []
    failures: list[str] = []
    catalogs: list[tuple[str, str, dict[str, int]]] = []
    intervals: list[dict[str, Any]] = []

    def classify(role: str, path: str) -> str:
        state, detail = _probe(executor, path)
        metadata[path] = {"role": role, "state": state, "bytes": None}
        if state == "readable":
            size = _remote_size(executor, path)
            metadata[path]["bytes"] = size
        elif state == "missing" and path in scheduled:
            pending.append(role)
            metadata[path]["producer"] = scheduled[path]
        elif state == "missing" and role in _REFERENCE_ROLES:
            failures.append(f"missing reference on the selected executor: {path}")
        elif state == "missing":
            unchecked.append(role)
        elif state == "unreadable":
            unchecked.append(role)
            failures.append(f"{role} exists but is not readable: {path}")
        else:
            unchecked.append(role)
            failures.append(detail or f"{role} could not be read on the selected executor: {path}")
        return state

    for role in ("bam", "peaks", "fimo", "footprints", "fragments", "bedpe", "bed", "fai", "chrom_sizes"):
        path = named.get(role)
        if path and str(path).strip():
            classify(role, str(path))
    fasta = str(named.get("fasta") or "").strip()
    fai = str(named.get("fai") or "").strip()
    if fasta and not fai:
        classify("fasta", fasta)
        side = fasta + ".fai"
        if side not in metadata:
            classify("fai", side)

    readable_reference = any(
        metadata.get(path, {}).get("state") == "readable"
        for path in (
            str(named.get("fai") or ""),
            str(named.get("chrom_sizes") or ""),
            (fasta + ".fai") if fasta else "",
        )
        if path
    )
    require_reference = bool(inputs.get("require_reference", True))
    observed = {row.get("state") for row in metadata.values()}
    # A failed read is not a missing file. Only a reference that is absent,
    # or no reference path at all, is reported as missing.
    if (
        require_reference
        and not readable_reference
        and "transport_error" not in observed
        and "unreadable" not in observed
        and not any("missing reference" in item for item in failures)
    ):
        failures.append("missing reference on the selected executor")

    def load_table(kind: str, path: str) -> None:
        if kind == "bam_header":
            catalogs.append((kind, path, engine.parse_sq_header(_bam_header_text(executor, path))))
            return
        catalogs.append((kind, path, engine.parse_name_length_lines(_iter_remote_lines(executor, path))))

    try:
        bam_path = str(named.get("bam") or "")
        if metadata.get(bam_path, {}).get("state") == "readable":
            load_table("bam_header", bam_path)
        for role, kind in (("fai", "fasta_fai"), ("chrom_sizes", "chrom_sizes")):
            path = str(named.get(role) or "")
            if metadata.get(path, {}).get("state") == "readable":
                load_table(kind, path)
        side = fasta + ".fai" if fasta else ""
        if side and metadata.get(side, {}).get("state") == "readable":
            load_table("fasta_fai", side)
        for role, key, system in (
            ("peaks", "peaks", "bed"),
            ("fimo", "fimo", "fimo"),
            ("footprints", "footprints", "bed"),
            ("fragments", "fragments", "bed"),
            ("bedpe", "bedpe", "bed"),
            ("bed", "bed", "bed"),
        ):
            path = str(named.get(key) or "")
            if metadata.get(path, {}).get("state") != "readable":
                continue
            intervals.append({
                "path": path,
                "role": role,
                "origin": inputs.get("peaks_origin") or "user",
                "system": system,
                "lines": _iter_remote_lines(executor, path),
            })
    except OSError as exc:
        unchecked.append("remote")
        failures.append(str(exc) or "remote read failed")

    decision: dict[str, Any] | None = None
    if catalogs or intervals:
        profile = inputs.get("caller_profile")
        decision = engine.validate_inputs(
            genome=inputs.get("genome"),
            genome_confirmation=inputs.get("genome_confirmation"),
            beds=intervals,
            peaks_origin=str(inputs.get("peaks_origin") or "user"),
            caller=inputs.get("caller"),
            caller_profile=profile if isinstance(profile, dict) else None,
            requested_chromosomes=inputs.get("requested_chromosomes"),
            require_reference=require_reference and readable_reference,
            preloaded_catalogs=catalogs,
        )
    if failures:
        status = "BLOCKED" if any("missing reference" in item for item in failures) else "unchecked"
        if decision and decision.get("status") == "BLOCKED":
            status = "BLOCKED"
        block_reasons = list((decision or {}).get("block_reasons") or [])
        block_reasons.extend(item for item in failures if item not in block_reasons)
        decision = {
            "status": status,
            "execution_gate": "block" if status == "BLOCKED" else "not_verified",
            "block_reasons": block_reasons,
            "warnings": list((decision or {}).get("warnings") or []),
            "genome_assembly": (decision or {}).get("genome_assembly") if status == "BLOCKED" else None,
            "genome_confirmation": (decision or {}).get("genome_confirmation") or inputs.get("genome_confirmation") or "missing",
            "reference_identity": (decision or {}).get("reference_identity"),
        }
    elif pending and decision and decision.get("status") in {"PASS", "WARNING"} and not unchecked:
        decision = dict(decision)
        decision["status"] = "pending"
        decision["execution_gate"] = "allow"
        decision["pending_inputs"] = pending
        decision["warnings"] = list(decision.get("warnings") or []) + [
            "scheduled output is not on the executor yet: " + ", ".join(pending)
        ]
    elif unchecked:
        base = dict(decision or {})
        base["status"] = "unchecked"
        base["execution_gate"] = "not_verified"
        base["warnings"] = list(base.get("warnings") or []) + [
            "named inputs were not readable on the selected executor; this is not PASS: "
            + ", ".join(unchecked)
        ]
        decision = base
    elif decision is None:
        decision = {
            "status": "unchecked",
            "execution_gate": "not_verified",
            "block_reasons": failures,
            "warnings": ["chromosome compatibility was not verified on the selected executor; this is not PASS"],
            "genome_confirmation": inputs.get("genome_confirmation") or "missing",
            "genome_assembly": None,
        }

    remote = {
        "stage": "remote_pre_submission",
        "task_id": task,
        "executor_id": chosen_id,
        "inspected_at": datetime.now(timezone.utc).isoformat(),
        "method": "remote_readonly",
        "status": decision.get("status"),
        "execution_gate": decision.get("execution_gate"),
        "genome_assembly": decision.get("genome_assembly"),
        "genome_confirmation": decision.get("genome_confirmation"),
        "reference_identity": decision.get("reference_identity"),
        "block_reasons": list(decision.get("block_reasons") or []),
        "warnings": list(decision.get("warnings") or []),
        "unchecked_inputs": unchecked,
        "pending_inputs": pending,
        "file_metadata": metadata,
        "remote_input_paths": {key: value for key, value in named.items() if value},
        "decision": decision,
    }
    prior = dict(stored) if isinstance(stored, dict) else None
    inspections: list[dict[str, Any]] = []
    if prior:
        inspections.extend(list(prior.get("inspections") or []))
        if not prior.get("inspections"):
            inspections.append({
                "stage": "local",
                "status": prior.get("status"),
                "execution_gate": prior.get("execution_gate"),
                "genome_confirmation": prior.get("genome_confirmation"),
                "executor_id": prior.get("executor_id"),
                "block_reasons": list(prior.get("block_reasons") or []),
            })
    inspections.append({
        "stage": remote["stage"],
        "status": remote["status"],
        "execution_gate": remote["execution_gate"],
        "executor_id": chosen_id,
        "task_id": task,
        "block_reasons": remote["block_reasons"],
        "warnings": remote["warnings"],
    })
    status = remote["status"]
    reasons = list(remote["block_reasons"])
    if _stored_block_still_applies(prior, inputs, chosen_id, metadata):
        status = "BLOCKED"
        reasons = list(prior.get("block_reasons") or []) + [
            item for item in reasons if item not in (prior.get("block_reasons") or [])
        ]
    gate = "block" if status == "BLOCKED" else remote["execution_gate"]
    if status == "unchecked":
        gate = "not_verified"
    return {
        "status": status,
        "execution_gate": gate,
        "block_reasons": reasons,
        "warnings": list(remote["warnings"]),
        "task_id": task,
        "executor_id": chosen_id,
        "genome_assembly": remote.get("genome_assembly"),
        "genome_confirmation": remote.get("genome_confirmation"),
        "reference_identity": remote.get("reference_identity"),
        "unchecked_inputs": unchecked,
        "pending_inputs": pending,
        "local_inspection": prior,
        "remote_inspection": remote,
        "inspections": inspections,
    }


_MALFORMED = object()


def _load_spec(executor: Any, run_dir: str) -> dict[str, Any] | object | None:
    if _executor_mode(executor) != "ssh":
        path = Path(str(run_dir)) / "spec.json"
        if not path.is_file():
            return None
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            return _MALFORMED
        return body if isinstance(body, dict) else _MALFORMED
    reader = getattr(executor, "read_file", None)
    if reader is None:
        return None
    try:
        result = reader(f"{run_dir}/spec.json", max_bytes=None)
    except TypeError:
        result = reader(f"{run_dir}/spec.json")
    if not getattr(result, "ok", False):
        return None
    text = str(getattr(result, "stdout", "") or "")
    if not text.strip():
        return None
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return _MALFORMED
    return body if isinstance(body, dict) else _MALFORMED


_PATH_KEYS = ("bam", "peaks", "fimo", "footprint_bed", "fragments", "bed", "bedpe", "sumstats")
_ASSAY_STAGES = frozenset({
    "caller", "benchmark", "peaks", "pseudocutsite", "deaminase_prep",
    "liftover_fragments", "scatac_pseudobulk", "bedpe_pseudobulk", "downsample",
    "peaks_fimo", "motif", "motif_import", "annotation", "footprint_consensus",
    "unannotated_consensus", "evaluate", "mpbs_peak", "ldsc", "finemapping",
})
_REFERENCE_STAGES = frozenset({
    "peakseq_mapdir", "hint_rgtdata", "fimo_scan", "cell_tf_list",
    "scprinter_cache", "scprinter_offline_bootstrap", "setup", "progress_driver",
    "source_sync", "mcp_transport",
})
_CHROMOSOME_COMMAND_MARKERS = (
    ".bam", ".bed", ".bedpe", ".narrowpeak", "fragments.tsv",
    "--sumstats", "run_finemapping", "caller.sbatch",
)


def _task_stage(spec: dict[str, Any]) -> str:
    return str(spec.get("stage") or spec.get("job_stage") or "").strip()


def _path_map(spec: dict[str, Any], inputs: dict[str, Any] | None) -> dict[str, str]:
    found: dict[str, str] = {}
    for key in _PATH_KEYS:
        raw = None
        if isinstance(inputs, dict) and inputs.get(key):
            raw = inputs.get(key)
        elif spec.get(key):
            raw = spec.get(key)
        text = str(raw or "").strip()
        if text and not text.startswith("{"):
            found[key] = text
    return found


def _identity_paths(record: dict[str, Any] | None) -> set[str]:
    if not isinstance(record, dict):
        return set()
    paths: set[str] = set()
    nested = record.get("remote_input_paths")
    if isinstance(nested, dict):
        paths.update(str(value) for value in nested.values() if value)
    named = record.get("chromosome_inputs")
    if isinstance(named, dict):
        paths.update(_path_map({}, named).values())
    for row in record.get("inputs_checked") or []:
        if isinstance(row, dict) and row.get("path"):
            paths.add(str(row["path"]))
    meta = record.get("file_metadata")
    if isinstance(meta, dict):
        paths.update(str(key) for key in meta if key)
    return {item for item in paths if item}


def _identity_sizes(record: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(record, dict):
        return {}
    meta = record.get("file_metadata")
    if not isinstance(meta, dict):
        remote = record.get("remote_inspection")
        meta = remote.get("file_metadata") if isinstance(remote, dict) else None
    if not isinstance(meta, dict):
        return {}
    sizes: dict[str, int] = {}
    for path, row in meta.items():
        if isinstance(row, dict) and isinstance(row.get("bytes"), int):
            sizes[str(path)] = int(row["bytes"])
    return sizes


def _inputs_changed(
    prior: dict[str, Any],
    inputs: dict[str, Any],
    metadata: dict[str, Any] | None = None,
) -> bool:
    """A changed path set or byte size is a new input, not a reuse of the old decision."""
    old_paths = _identity_paths(prior)
    new_paths = set(_path_map({}, inputs).values())
    if old_paths and new_paths and old_paths != new_paths:
        return True
    old_sizes = _identity_sizes(prior)
    if not old_sizes or not metadata:
        return False
    for path, size in old_sizes.items():
        row = metadata.get(path)
        if isinstance(row, dict) and isinstance(row.get("bytes"), int) and row["bytes"] != size:
            return True
    return False


def _stored_block_still_applies(
    prior: dict[str, Any] | None,
    inputs: dict[str, Any],
    executor_id: str,
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Keep BLOCKED for the same executor and the same files. A different executor is rechecked."""
    if not isinstance(prior, dict) or prior.get("status") != "BLOCKED":
        return False
    if _inputs_changed(prior, inputs, metadata):
        return False
    prior_executor = str(prior.get("executor_id") or "").strip()
    if prior_executor and prior_executor not in {executor_id, "local"}:
        return False
    return True


def _execution_needs_chromosomes(execution: str | None) -> bool:
    text = str(execution or "").lower()
    return any(marker in text for marker in _CHROMOSOME_COMMAND_MARKERS)


def classify_applicability(
    spec: dict[str, Any] | None,
    *,
    execution: str | None = None,
) -> dict[str, Any]:
    """Derive applicability from the task stage, declared paths, and command.

    A caller-supplied applicability label is not read. A launch with no spec
    is not treated as exempt unless its command content shows that it does
    not read chromosome-bearing inputs.
    """
    if not isinstance(spec, dict):
        if execution is None:
            return {
                "state": "missing_declaration",
                "reason": "this launch has no task spec, so chromosome applicability cannot be proven",
                "task_stage": "",
            }
        if _execution_needs_chromosomes(execution):
            return {
                "state": "missing_declaration",
                "reason": "the command reads chromosome-bearing inputs but declares none",
                "task_stage": "",
            }
        return {
            "state": "not_applicable",
            "reason": "the command does not read chromosome-bearing inputs",
            "task_stage": "",
        }
    stage = _task_stage(spec)
    raw_inputs = spec.get("chromosome_inputs")
    if raw_inputs is not None and not isinstance(raw_inputs, dict):
        return {
            "state": "invalid",
            "reason": f"{stage or 'task'} has a malformed chromosome_inputs declaration",
            "task_stage": stage,
        }
    inputs = raw_inputs if isinstance(raw_inputs, dict) else None
    paths = _path_map(spec, inputs)
    scheduled = _scheduled(inputs or {})
    needs = stage in _ASSAY_STAGES or bool(paths) or _execution_needs_chromosomes(execution)
    if stage in _REFERENCE_STAGES and not paths:
        gated_orchestrator = (
            stage == "progress_driver"
            and "harmonize_cli.py" in str(execution or "")
        )
        if _execution_needs_chromosomes(execution) and not gated_orchestrator:
            return {
                "state": "missing_declaration",
                "reason": (
                    f"{stage} was declared, but the command reads chromosome-bearing "
                    "inputs that are not declared"
                ),
                "task_stage": stage,
            }
        return {
            "state": "not_applicable",
            "reason": f"{stage} does not compare assay chromosomes with a reference",
            "task_stage": stage,
        }
    if not needs:
        if stage or execution is not None:
            return {
                "state": "not_applicable",
                "reason": "this task type and command have no chromosome-bearing inputs",
                "task_stage": stage,
            }
        return {
            "state": "missing_declaration",
            "reason": "chromosome applicability cannot be proven from an empty task",
            "task_stage": stage,
        }
    if inputs is None or not paths:
        return {
            "state": "missing_declaration",
            "reason": (
                f"{stage or 'task'} requires chromosome validation but chromosome_inputs "
                "does not declare the assay files"
            ),
            "task_stage": stage,
        }
    if paths and set(paths.values()) <= set(scheduled) and scheduled:
        return {
            "state": "pending",
            "reason": "the declared assay files are scheduled outputs and are not inputs yet",
            "task_stage": stage,
        }
    if scheduled and any(path in scheduled for path in paths.values()):
        return {
            "state": "pending",
            "reason": "a declared producer creates an assay file before it is consumed",
            "task_stage": stage,
        }
    return {
        "state": "required",
        "reason": f"{stage or 'task'} declares chromosome-bearing inputs",
        "task_stage": stage,
    }


def _applicability_block(contract: dict[str, Any]) -> dict[str, Any]:
    report = {
        "status": "invalid",
        "execution_gate": "block",
        "block_reasons": [contract["reason"]],
        "warnings": [],
        "chromosome_applicability": contract,
    }
    return {
        "ok": False,
        "submitted": False,
        "executed": False,
        "execution_ready": False,
        "error": contract["reason"],
        "chromosome_applicability": contract,
        "chromosome_compatibility": report,
    }


def _local_submit_report(spec: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any] | None:
    profile = inputs.get("caller_profile")
    fresh = check_local_inputs(
        genome=inputs.get("genome"),
        genome_confirmation=inputs.get("genome_confirmation"),
        bam=inputs.get("bam"),
        peaks=inputs.get("peaks"),
        peaks_origin=str(inputs.get("peaks_origin") or "user"),
        fasta=inputs.get("fasta"),
        fai=inputs.get("fai"),
        chrom_sizes=inputs.get("chrom_sizes"),
        fimo=inputs.get("fimo"),
        footprint_bed=inputs.get("footprint_bed"),
        caller=inputs.get("caller"),
        caller_profile=profile if isinstance(profile, dict) else None,
        requested_chromosomes=inputs.get("requested_chromosomes"),
        require_reference=bool(inputs.get("require_reference", True)),
    )
    stored = spec.get("chromosome_compatibility")
    report = reconcile_reports(stored if isinstance(stored, dict) else None, fresh)
    if not isinstance(report, dict):
        return fresh
    scheduled = _scheduled(inputs)
    unread = [str(item) for item in (report.get("unchecked_inputs") or [])]
    covered = [role for role in unread if role in scheduled or role == "reference"]
    if scheduled and unread and len(covered) == len(unread) and report.get("status") != "BLOCKED":
        updated = dict(report)
        updated["status"] = "pending"
        updated["execution_gate"] = "allow"
        updated["pending_inputs"] = list(scheduled)
        report = updated
    elif unread and any(role not in scheduled and role != "reference" for role in unread):
        if report.get("status") != "BLOCKED":
            updated = dict(report)
            updated["status"] = "unchecked"
            updated["execution_gate"] = "not_verified"
            updated["warnings"] = list(updated.get("warnings") or []) + [
                "a declared assay file is missing and no producer is scheduled"
            ]
            report = updated
    metadata = {
        path: {"bytes": Path(path).stat().st_size}
        for path in _path_map(spec, inputs).values()
        if Path(path).is_file()
    }
    if _stored_block_still_applies(stored if isinstance(stored, dict) else None, inputs, "local", metadata):
        kept = dict(report)
        kept["status"] = "BLOCKED"
        kept["execution_gate"] = "block"
        kept["block_reasons"] = list((stored or {}).get("block_reasons") or [])
        report = kept
    report = dict(report)
    report["chromosome_applicability"] = classify_applicability(spec)
    return report


def refuse_submit(
    executor: Any,
    run_dir: str,
    execution: str | None = None,
    declared: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Last check before sbatch or a detached launch.

    SSH reads the selected executor. Local mode reads this machine. A task
    that needs chromosomes and does not declare them is not submitted.
    ``declared`` is the spec this caller just wrote. It is not a bypass:
    a stored spec that disagrees with it is invalid, and Executor.submit
    does not accept this argument.
    """
    loaded = _load_spec(executor, run_dir)
    if loaded is _MALFORMED:
        return _applicability_block({
            "state": "invalid",
            "reason": "the task spec on the executor is not a valid chromosome declaration",
            "task_stage": "",
        })
    if isinstance(declared, dict) and isinstance(loaded, dict) and declared != loaded:
        return _applicability_block({
            "state": "invalid",
            "reason": "the task spec on the executor does not match the declaration just written",
            "task_stage": _task_stage(loaded),
        })
    spec = loaded if isinstance(loaded, dict) else declared
    contract = classify_applicability(spec, execution=execution)
    if contract["state"] == "not_applicable":
        return None
    if not isinstance(spec, dict) or contract["state"] in {"invalid", "missing_declaration"}:
        return _applicability_block(contract)
    inputs = spec.get("chromosome_inputs")
    if not isinstance(inputs, dict):
        return _applicability_block(contract)
    paths = _path_map(spec, inputs)
    interval_paths = {key: value for key, value in paths.items() if key != "sumstats"}
    if not interval_paths and paths.get("sumstats"):
        return _sumstats_record_block(spec, paths["sumstats"], executor)
    if _executor_mode(executor) == "ssh":
        stored = spec.get("chromosome_compatibility")
        report = inspect_remote_inputs(
            executor,
            inputs,
            executor_id=_executor_identity(executor),
            stored=stored if isinstance(stored, dict) else None,
        )
        report["chromosome_applicability"] = contract
        executor.chromosome_inspection = report
        _persist_remote_inspection(executor, run_dir, spec, report)
        blocked = submission_block(report)
        if blocked:
            return blocked
        return _unadapted_rename_block(spec, report)
    report = _local_submit_report(spec, inputs)
    if report is not None:
        executor.chromosome_inspection = report
    blocked = submission_block(report)
    if blocked:
        return blocked
    if report is None:
        return None
    return _unadapted_rename_block(spec, report)


def _rename_rows(report: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """Full rename list when the engine recorded one. A capped example list is incomplete."""
    bags: list[dict[str, Any]] = [report]
    remote = report.get("remote_inspection")
    if isinstance(remote, dict):
        bags.append(remote)
        decision = remote.get("decision")
        if isinstance(decision, dict):
            bags.append(decision)
    if any("chromosome_renames" in bag for bag in bags):
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for bag in bags:
            for row in bag.get("chromosome_renames") or []:
                if not isinstance(row, dict):
                    continue
                original = str(row.get("original_name") or "")
                if not original or original == row.get("canonical_name") or original in seen:
                    continue
                seen.add(original)
                rows.append(row)
        return rows, False
    rows = []
    incomplete = False
    for bag in bags:
        shown = bag.get("chromosome_aliases_resolved") or []
        count = bag.get("chromosome_alias_count")
        if isinstance(count, int) and count > len(shown):
            incomplete = True
        for row in shown:
            if isinstance(row, dict) and row.get("original_name") != row.get("canonical_name"):
                rows.append(row)
    return rows, incomplete


def _format_already_applied(spec: dict[str, Any], report: dict[str, Any]) -> bool:
    fmt = spec.get("chromosome_format")
    if not isinstance(fmt, dict) or fmt.get("status") not in {"adapted", "cached"}:
        return False
    records = [row for row in (fmt.get("records") or []) if isinstance(row, dict)]
    executor_id = str(report.get("executor_id") or "")
    if not records or any(str(row.get("executor_id") or "") != executor_id for row in records):
        return False
    outputs = fmt.get("outputs") if isinstance(fmt.get("outputs"), dict) else {}
    inputs = spec.get("chromosome_inputs") if isinstance(spec.get("chromosome_inputs"), dict) else {}
    return bool(outputs) and all(inputs.get(key) == path for key, path in outputs.items())


def _unadapted_rename_block(spec: dict[str, Any], report: dict[str, Any]) -> dict[str, Any] | None:
    """A resolved alias still has to be adapted before a caller reads the file."""
    renames, incomplete = _rename_rows(report)
    if incomplete:
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "execution_ready": False,
            "error": "chromosome rename list was truncated, so the caller was not started",
            "chromosome_compatibility": report,
            "chromosome_format": {"status": "BLOCKED"},
        }
    if not renames or _format_already_applied(spec, report):
        return None
    return {
        "ok": False,
        "submitted": False,
        "executed": False,
        "execution_ready": False,
        "error": (
            "input chromosome names differ from the reference and have not been "
            "adapted on this executor"
        ),
        "chromosome_compatibility": report,
        "chromosome_format": {"status": "BLOCKED", "renames": renames},
    }


def harmonize_execution_inputs(
    executor: Any,
    *,
    work_dir: str,
    genome: str | None,
    inputs: dict[str, str],
    caller: str | None = None,
    task_id: str = "task",
    fasta: str | None = None,
    chrom_sizes: str | None = None,
    pre_inspection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Adapt interval inputs with one mapping, locally or on the selected executor."""
    adapter = _format_adapter()
    engine = implementation()
    catalog, identity = _catalog_for(engine, fasta, chrom_sizes)
    if not catalog and _executor_mode(executor) == "ssh":
        catalog, identity = _remote_catalog(executor, engine, fasta, chrom_sizes)
    outputs: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    notes: list[str] = []
    for label, source in inputs.items():
        if not source:
            continue
        kind = adapter.file_kind(str(source))
        if kind not in {"bed", "narrowpeak", "bedpe", "fragments"} or not catalog:
            outputs[label] = str(source)
            continue
        if Path(str(source)).is_file():
            result = adapter.adapt_chromosome_inputs(
                task_id=task_id,
                executor_id=_executor_identity(executor) or "local",
                reference_identity=identity,
                catalog=catalog,
                genome=genome,
                inputs={label: str(source)},
                caller=caller,
                caller_naming="reference",
                work_dir=str(Path(work_dir).resolve()),
                pre_inspection=pre_inspection,
            )
        elif _executor_mode(executor) == "ssh":
            result = _harmonize_remote_interval(
                executor, adapter, engine,
                source=str(source), label=label, kind=kind,
                catalog=catalog, identity=identity, genome=genome,
                work_dir=work_dir, caller=caller, task_id=task_id,
                pre_inspection=pre_inspection,
            )
        else:
            outputs[label] = str(source)
            continue
        if result.get("status") == "BLOCKED":
            return result
        outputs[label] = str(result.get("outputs", {}).get(label) or source)
        records.extend(result.get("records") or [])
        if result.get("reason"):
            notes.append(str(result["reason"]))
    status = "adapted" if any(row.get("conversion_status") == "adapted" for row in records) else (
        "cached" if records else "unchanged"
    )
    return {
        "status": status,
        "reason": notes[0] if notes else "",
        "outputs": outputs or dict(inputs),
        "records": records,
    }


def _format_adapter():
    loaded = sys.modules.get("yeti_chromosome_format_adapter")
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "chromosome_format_adapter.py"
    spec = importlib.util.spec_from_file_location("yeti_chromosome_format_adapter", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["yeti_chromosome_format_adapter"] = module
    spec.loader.exec_module(module)
    return module


def _catalog_for(engine: Any, fasta: str | None, chrom_sizes: str | None) -> tuple[dict[str, int], str]:
    fasta_text = str(fasta or "")
    sizes_text = str(chrom_sizes or "")
    if fasta_text and Path(fasta_text + ".fai").is_file():
        return engine.read_fasta_fai(fasta_text), fasta_text + ".fai"
    if fasta_text.endswith(".fai") and Path(fasta_text).is_file():
        return engine.read_fasta_fai(fasta_text), fasta_text
    if sizes_text and Path(sizes_text).is_file():
        return engine.read_chrom_sizes(sizes_text), sizes_text
    return {}, ""


def _remote_catalog(executor: Any, engine: Any, fasta: str | None, chrom_sizes: str | None) -> tuple[dict[str, int], str]:
    candidates = []
    if fasta:
        candidates.append((str(fasta) + ".fai") if not str(fasta).endswith(".fai") else str(fasta))
    if chrom_sizes:
        candidates.append(str(chrom_sizes))
    for path in candidates:
        state, _detail = _probe(executor, path)
        if state != "readable":
            continue
        try:
            table = engine.parse_name_length_lines(_iter_remote_lines(executor, path))
        except (OSError, ValueError):
            continue
        if table:
            return table, path
    return {}, ""


def _harmonize_remote_interval(
    executor: Any,
    adapter: Any,
    engine: Any,
    *,
    source: str,
    label: str,
    kind: str,
    catalog: dict[str, int],
    identity: str,
    genome: str | None,
    work_dir: str,
    caller: str | None,
    task_id: str,
    pre_inspection: dict[str, Any] | None,
) -> dict[str, Any]:
    state, detail = _probe(executor, source)
    if state != "readable":
        return {
            "status": "BLOCKED",
            "reason": detail or f"{label} is not readable on the selected executor",
            "outputs": {},
            "records": [],
        }
    decided = adapter.build_mapping(
        adapter.iter_names(_iter_remote_lines(executor, source), kind),
        genome=genome,
        catalog=catalog,
    )
    if decided["status"] == "BLOCKED":
        return {"status": "BLOCKED", "reason": decided["reason"], "outputs": {}, "records": []}
    mapping = decided["mapping"]
    if not mapping:
        return {"status": "unchanged", "outputs": {label: source}, "records": []}
    hashed = executor.run(
        "python3 -c "
        + shlex.quote("import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())")
        + " "
        + shlex.quote(source),
        effect=False,
    )
    source_sha = str(getattr(hashed, "stdout", "") or "").strip()
    if not getattr(hashed, "ok", False) or len(source_sha) != 64:
        return {"status": "BLOCKED", "reason": "source file hash could not be read on the executor", "outputs": {}, "records": []}
    folder = adapter._mapping_sha(mapping)[:16] + "-" + source_sha[:12]
    dest = str(Path(work_dir) / "chromosome_format" / folder / Path(source).name)
    remote = adapter.execute_remote_rewrite(
        executor, source=source, dest=dest, kind=kind, mapping=mapping,
    )
    if remote.get("status") == "BLOCKED":
        return {"status": "BLOCKED", "reason": remote.get("reason"), "outputs": {}, "records": []}
    post = engine.validate_inputs(
        genome=genome,
        genome_confirmation="confirmed" if genome else "missing",
        beds=[{
            "path": dest,
            "role": kind,
            "origin": "adapted",
            "system": "bed",
            "lines": _iter_remote_lines(executor, dest),
        }],
        caller=caller,
        preloaded_catalogs=[("fasta_fai", "reference", catalog)],
        require_reference=True,
    )
    if post.get("status") == "BLOCKED" or post.get("chromosome_renames"):
        executor.run(f"rm -f {shlex.quote(dest)}", effect=True)
        reason = (post.get("block_reasons") or ["converted file failed compatibility"])[0]
        return {"status": "BLOCKED", "reason": reason, "outputs": {}, "records": []}
    record = {
        "task_id": task_id,
        "executor_id": _executor_identity(executor),
        "caller": caller,
        "source_path": source,
        "source_sha256": source_sha,
        "output_path": dest,
        "output_sha256": remote.get("output_sha256"),
        "source_to_target_mapping": mapping,
        "reference_identity": identity,
        "conversion_tool": "chromosome_format_adapter",
        "adapter_version": adapter.ADAPTER_VERSION,
        "conversion_status": "adapted",
        "pre_conversion_inspection": {"status": (pre_inspection or {}).get("status")},
        "post_conversion_inspection": {"status": post.get("status")},
    }
    writer = getattr(executor, "write_file", None)
    if writer is not None:
        writer(dest + ".provenance.json", json.dumps(record, indent=2) + "\n")
    return {"status": "adapted", "outputs": {label: dest}, "records": [record]}


def sumstats_rename_block(
    names: list[str],
    reference_names: list[str],
    *,
    genome: str | None,
    scan_status: str = "complete",
    scan_reason: str = "",
) -> dict[str, Any] | None:
    """Summary statistics are not an interval format. A needed rename stops the caller."""
    if scan_status != "complete":
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "error": scan_reason or "sumstats chromosome scan did not complete",
            "chromosome_format": {"status": "BLOCKED"},
        }
    if not reference_names:
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "error": "reference chromosome names were not available for the sumstats scan",
            "chromosome_format": {"status": "BLOCKED"},
        }
    adapter = _format_adapter()
    catalog = {name: 0 for name in reference_names}
    decided = adapter.build_mapping(names, genome=genome, catalog=catalog)
    if decided["status"] == "BLOCKED" or decided["mapping"]:
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "error": decided.get("reason") or (
                "sumstats chromosome names differ from the reference and this format "
                "is not rewritten by the interval adapter"
            ),
            "chromosome_format": {"status": "BLOCKED", "mapping": decided.get("mapping") or {}},
        }
    return None


def _sumstats_record_block(spec: dict[str, Any], source: str, executor: Any) -> dict[str, Any] | None:
    record = spec.get("chromosome_sumstats")
    if not isinstance(record, dict) or record.get("status") != "complete":
        return _applicability_block({
            "state": "missing_declaration",
            "reason": "sumstats chromosome scan did not complete for the file the caller will read",
            "task_stage": _task_stage(spec),
        })
    if str(record.get("source_path") or "") != source:
        return _applicability_block({
            "state": "invalid",
            "reason": "sumstats scan does not match the declared file",
            "task_stage": _task_stage(spec),
        })
    current = _executor_identity(executor) or "local"
    recorded = str(record.get("executor_id") or "")
    if recorded and recorded not in {current, "local"} and current not in {"", "local"}:
        return _applicability_block({
            "state": "invalid",
            "reason": "sumstats scan was recorded for a different executor",
            "task_stage": _task_stage(spec),
        })
    if record.get("mapping"):
        return _applicability_block({
            "state": "invalid",
            "reason": "sumstats chromosome names differ from the reference and were not rewritten",
            "task_stage": _task_stage(spec),
        })
    return None


def _inspection_record(report: dict[str, Any]) -> dict[str, Any]:
    remote = report.get("remote_inspection") if isinstance(report.get("remote_inspection"), dict) else {}
    return {
        "stage": "remote_pre_submission",
        "task_id": report.get("task_id"),
        "executor_id": report.get("executor_id"),
        "inspected_at": remote.get("inspected_at"),
        "method": remote.get("method"),
        "status": remote.get("status"),
        "compatibility_status": report.get("status"),
        "execution_gate": remote.get("execution_gate"),
        "reference_identity": remote.get("reference_identity"),
        "block_reasons": list(remote.get("block_reasons") or []),
        "warnings": list(remote.get("warnings") or []),
        "unchecked_inputs": list(remote.get("unchecked_inputs") or []),
        "pending_inputs": list(remote.get("pending_inputs") or []),
        "remote_input_paths": dict(remote.get("remote_input_paths") or {}),
        "file_metadata": dict(remote.get("file_metadata") or {}),
    }


def _persist_remote_inspection(
    executor: Any,
    run_dir: str,
    spec: dict[str, Any],
    report: dict[str, Any],
) -> None:
    """Append the remote stage. The stored local report is left as it was."""
    writer = getattr(executor, "write_file", None)
    if writer is None:
        return
    record = _inspection_record(report)
    history = [row for row in (spec.get("chromosome_inspections") or []) if isinstance(row, dict)]
    history.append(record)
    updated = dict(spec)
    updated["chromosome_inspections"] = history
    try:
        writer(f"{run_dir}/spec.json", json.dumps(updated, indent=2) + "\n")
    except (OSError, TypeError):
        return
