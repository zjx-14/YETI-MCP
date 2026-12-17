"""Normalize motif-labeled footprint intervals into one association table.

``footprint_tf_annotations.tsv`` is a different artifact: one collapsed
interval row whose fourth column is a list of TF symbols. This module does
not write that list. It keeps one row per motif on an interval.

Coordinates stay in the BED half-open convention of ``footprints.bed``.
TOBIAS BINDetect writes the same integers in ``TFBS_start`` / ``TFBS_end``.
Nothing here shifts them.

A TF symbol is copied from BINDetect ``name``, or from column 4 when the
caller declares that column to be a TF symbol. The text before ``_MA`` in a
TOBIAS output prefix is not a TF symbol: dimer names lose ``::`` in that
prefix (``RXRA::VDR`` is stored as ``RXRAVDR_MA0074.1``).
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

MOTIF_ID_RE = re.compile(r"(MA\d+\.\d+)$", re.IGNORECASE)
LINK_COLUMNS = (
    "chrom", "start", "end",
    "motif_label", "motif_id", "tf_name", "tf_mapping_status", "cluster",
    "footprint_score", "footprint_score_source",
    "motif_score", "motif_score_source",
    "strand", "strand_source",
    "interval_motif_count", "match_status",
    "caller", "source_bed",
)
MOTIF_COLUMNS = (
    "output_prefix", "tf_name", "motif_id", "cluster",
    "n_tfbs", "n_bound", "mean_footprint_score",
    "bound_column", "mean_score_column", "source",
)

_MOTIF_LABEL_CALLERS = {"tobias", "piq", "centipede", "mscentipede"}
_TF_LABEL_CALLERS = {"bindnase"}
_UNSUPPORTED_CALLERS = {
    "hint", "wellington", "digital", "digital_footprinting", "tracebind",
    "neph", "footprint-tools", "footprint_tools", "hmmratac", "millipede", "flr",
}
_TF_SEP = "，"
SCHEMA_VERSION = 2
ADAPTER_VERSION = 1
_CAPABILITY_FIELDS = (
    "adapter", "association", "tf_tsv", "label", "score_source", "read_strand",
)


def find_bindetect_table(run_dir: Path) -> Path | None:
    for path in (
        run_dir / "overview" / "bindetect_results.txt",
        run_dir / "bindetect_results.txt",
    ):
        if path.is_file():
            return path
    return None


def parse_bindetect_results(path: Path) -> dict:
    """One aggregate row per motif. Bound counts are not footprint-to-TF links."""
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fields = list(reader.fieldnames or [])
        bound_col = next((name for name in fields if name.endswith("_bound")), "")
        score_col = next((name for name in fields if name.endswith("_mean_score")), "")
        if "output_prefix" not in fields or not bound_col:
            return {
                "status": "unsupported",
                "reason": "BINDetect table is missing output_prefix or a *_bound column",
                "motifs": [],
            }
        motifs: list[dict] = []
        for raw in reader:
            prefix = str(raw.get("output_prefix") or "").strip()
            motif_id = str(raw.get("motif_id") or "").strip()
            tf_name = str(raw.get("name") or "").strip()
            if not prefix and not motif_id:
                continue
            try:
                n_bound = int(float(str(raw.get(bound_col) or "").strip()))
            except ValueError:
                continue
            n_tfbs = ""
            if "total_tfbs" in raw and str(raw.get("total_tfbs") or "").strip():
                n_tfbs = str(raw.get("total_tfbs") or "").strip()
            motifs.append({
                "output_prefix": prefix,
                "tf_name": tf_name,
                "motif_id": motif_id,
                "cluster": str(raw.get("cluster") or "").strip(),
                "n_tfbs": n_tfbs,
                "n_bound": n_bound,
                "mean_footprint_score": str(raw.get(score_col) or "").strip() if score_col else "",
                "bound_column": bound_col,
                "mean_score_column": score_col,
                "source": str(path),
            })
    if not motifs:
        return {"status": "empty", "reason": "BINDetect table has no motif rows", "motifs": []}
    return {"status": "ok", "reason": "", "motifs": motifs}


def normalize_links(
    footprint_bed: Path,
    *,
    bindetect: Path | None = None,
    bound_bed: Path | None = None,
    caller: str | None = None,
) -> dict:
    """Build motif-to-interval links from a labeled BED and optional BINDetect files."""
    caller_key = str(caller or "").strip().lower()
    if caller_key in _UNSUPPORTED_CALLERS:
        return _unsupported(
            caller,
            f"{caller} does not write TOBIAS-style motif labels in footprints.bed column 4",
        )
    if not footprint_bed.is_file():
        return _unsupported(caller, f"footprint BED not found: {footprint_bed}")

    motifs = parse_bindetect_results(bindetect) if bindetect and bindetect.is_file() else None
    by_prefix = {}
    if motifs and motifs["status"] == "ok":
        by_prefix = {row["output_prefix"]: row for row in motifs["motifs"] if row["output_prefix"]}
    label_kind = _label_kind(caller_key, by_prefix)
    if label_kind == "unsupported":
        return _unsupported(
            caller,
            "column 4 is not a declared motif label or TF symbol for this caller",
        )

    bound_index = _index_bound_bed(bound_bed) if bound_bed and bound_bed.is_file() else {}
    raw_rows = _read_labeled_bed(footprint_bed)
    if raw_rows is None:
        return _unsupported(caller, "footprints.bed has no motif or TF label column")
    if not raw_rows:
        return {
            "status": "empty",
            "reason": "footprints.bed has no intervals",
            "caller": caller or "",
            "coordinate_convention": "bed_half_open",
            "links": [],
            "motifs": motifs["motifs"] if motifs and motifs["status"] == "ok" else [],
        }
    if label_kind == "motif" and _labels_are_unparsed(raw_rows) and not by_prefix:
        return _unsupported(
            caller,
            "column 4 uses an unrecognized motif-label format; TF names were not split out of it",
        )

    links = [
        _link_row(row, by_prefix, bound_index, label_kind, caller or "", footprint_bed)
        for row in raw_rows
    ]
    counts: dict[tuple[str, int, int], int] = defaultdict(int)
    for link in links:
        counts[(link["chrom"], int(link["start"]), int(link["end"]))] += 1
    for link in links:
        n = counts[(link["chrom"], int(link["start"]), int(link["end"]))]
        link["interval_motif_count"] = n
        if link["match_status"] == "ambiguous_source":
            continue
        if n > 1:
            link["match_status"] = "shared_interval"
        elif link["match_status"] == "unjoined":
            link["match_status"] = "bed_row"
    return {
        "status": "ok",
        "reason": "",
        "caller": caller or "",
        "coordinate_convention": "bed_half_open",
        "links": links,
        "motifs": motifs["motifs"] if motifs and motifs["status"] == "ok" else [],
    }


def project_tf_annotations(links: list[dict]) -> list[dict]:
    """Collapse links to the evaluate table. Motif ids are not written into it.

    Only TF symbols with an explicit mapping are included. Several motifs on
    one interval contribute each distinct symbol once. The footprint score is
    not copied: this table has no score column.
    """
    grouped: dict[tuple[str, int, int], list[str]] = defaultdict(list)
    order: list[tuple[str, int, int]] = []
    for link in links:
        key = (str(link["chrom"]), int(link["start"]), int(link["end"]))
        if key not in grouped:
            order.append(key)
        tf_name = str(link.get("tf_name") or "").strip()
        status = str(link.get("tf_mapping_status") or "")
        if tf_name and status in _RESOLVED_TF and tf_name not in grouped[key]:
            grouped[key].append(tf_name)
    return [
        {
            "chr": key[0],
            "start": key[1],
            "end": key[2],
            "annotated_tfs": _TF_SEP.join(sorted(grouped[key])),
        }
        for key in order
    ]


def write_links(path: Path, links: list[dict]) -> None:
    _write_dicts(path, LINK_COLUMNS, links)


def write_tf_annotations(path: Path, links: list[dict]) -> None:
    rows = project_tf_annotations(links)
    _write_dicts(path, ("chr", "start", "end", "annotated_tfs"), rows)


def _unsupported(caller: str | None, reason: str) -> dict:
    return {
        "status": "unsupported",
        "reason": reason,
        "caller": caller or "",
        "coordinate_convention": "bed_half_open",
        "links": [],
        "motifs": [],
    }


def _label_kind(caller_key: str, by_prefix: dict) -> str:
    if caller_key in _TF_LABEL_CALLERS:
        return "tf"
    if caller_key in _MOTIF_LABEL_CALLERS or by_prefix:
        return "motif"
    if not caller_key:
        return "motif"
    return "unsupported"


def _labels_are_unparsed(rows: list[dict]) -> bool:
    labels = [row["motif_label"] for row in rows if row["motif_label"] not in {"", "."}]
    if not labels:
        return True
    return all(";" in label or label.replace(".", "", 1).isdigit() for label in labels)


def _read_labeled_bed(path: Path) -> list[dict] | None:
    rows: list[dict] = []
    labeled = False
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            raw = line.strip()
            if not raw or raw.startswith(("#", "track", "browser")):
                continue
            parts = raw.split("\t") if "\t" in raw else raw.split()
            if len(parts) < 4:
                return None
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            label = parts[3].strip()
            if label and label != ".":
                labeled = True
            score = parts[4].strip() if len(parts) >= 5 else ""
            rows.append({
                "chrom": parts[0],
                "start": start,
                "end": end,
                "motif_label": label if label != "." else "",
                "footprint_score": score,
            })
    if not labeled:
        return None
    return rows


def _index_bound_bed(path: Path) -> dict[tuple, list[dict]]:
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            raw = line.strip()
            if not raw or raw.startswith(("#", "track", "browser", "TFBS_")):
                continue
            parts = raw.split("\t")
            if len(parts) < 6:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            strand = parts[5].strip()
            if strand not in {"+", "-"}:
                strand = ""
            grouped[(parts[0], start, end, parts[3])].append({
                "motif_score": parts[4].strip(),
                "strand": strand,
            })
    return grouped


def _link_row(row: dict, by_prefix: dict, bound_index: dict, label_kind: str,
              caller: str, source_bed: Path) -> dict:
    label = row["motif_label"]
    meta = by_prefix.get(label, {})
    motif_id = str(meta.get("motif_id") or "")
    if not motif_id:
        match = MOTIF_ID_RE.search(label)
        motif_id = match.group(1) if match else ""
    tf_name = ""
    status = "unresolved"
    if label_kind == "tf" and label:
        tf_name = label
        status = "caller_tf_label"
    elif meta:
        tf_name = str(meta.get("tf_name") or "")
        status = "bindetect_name" if tf_name else "missing"
    elif not label:
        status = "missing"
    hits = bound_index.get((row["chrom"], row["start"], row["end"], label), [])
    motif_score = ""
    motif_score_source = ""
    strand = ""
    strand_source = ""
    match_status = "unjoined"
    if len(hits) == 1:
        motif_score = hits[0]["motif_score"]
        motif_score_source = "bound_bed:TFBS_score"
        strand = hits[0]["strand"]
        strand_source = "bound_bed:TFBS_strand" if strand else ""
        match_status = "unique_interval"
    elif len(hits) > 1:
        match_status = "ambiguous_source"
    return {
        "chrom": row["chrom"],
        "start": row["start"],
        "end": row["end"],
        "motif_label": label,
        "motif_id": motif_id,
        "tf_name": tf_name,
        "tf_mapping_status": status,
        "cluster": str(meta.get("cluster") or ""),
        "footprint_score": row["footprint_score"],
        "footprint_score_source": "footprints.bed:column5" if row["footprint_score"] else "",
        "motif_score": motif_score,
        "motif_score_source": motif_score_source,
        "strand": strand,
        "strand_source": strand_source,
        "interval_motif_count": 1,
        "match_status": match_status,
        "caller": caller,
        "source_bed": str(source_bed),
    }


ANNOTATION_DIR = "annotation"
MANIFEST_NAME = "annotation_manifest.json"
LINKS_NAME = "motif_footprint_links.tsv"
_RESOLVED_TF = {"bindetect_name", "caller_tf_label", "fimo_intersect", "native_import"}
_FIMO_STAGE_CALLERS = {
    "neph", "wellington", "hint", "rgt-hint", "dnase2tf", "footprint-tools", "access-atac",
}


def caller_capabilities() -> dict[str, dict]:
    """Declared annotation capability for each of the 15 footprint callers.

    Adapters read only the fields named here. A BED column is never given a
    meaning because it happens to be non-empty.
    """
    return {row["caller"]: row for row in _CAPABILITIES}


def capability_for(caller: str) -> dict | None:
    key = str(caller or "").strip()
    table = caller_capabilities()
    if key in table:
        return table[key]
    folded = key.casefold()
    for row in _CAPABILITIES:
        names = {row["caller"].casefold(), *(alias.casefold() for alias in row["aliases"])}
        if folded in names:
            return row
    return None


def annotation_workflow(caller: str) -> list[str]:
    """Stages after calling. FIMO callers annotate only once that stage has written."""
    native = {"tobias", "piq", "centipede", "mscentipede", "bindnase"}
    motif = "motif_import" if str(caller or "").strip().casefold() in native else "motif"
    row = capability_for(caller)
    if row and row["association"] == "fimo_stage":
        return [motif, "annotation", "evaluate", "mpbs_peak"]
    return ["annotation", motif, "evaluate", "mpbs_peak"]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capability_token(row: dict) -> str:
    body = {key: row.get(key) for key in _CAPABILITY_FIELDS}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _sources_key(sources: list[dict]) -> tuple:
    rows = []
    for source in sources:
        raw = str(source.get("path") or "")
        path = str(Path(raw).resolve()) if raw else ""
        rows.append((path, str(source.get("sha256") or "")))
    return tuple(sorted(rows))


def _products_intact(run_dir: Path, manifest: dict) -> bool:
    """Each recorded product is valid on its own. A missing hash is not reused."""
    products = manifest.get("products") or {}
    if not isinstance(products, dict):
        return False
    root = Path(run_dir) / ANNOTATION_DIR
    if manifest.get("association") == "written" and "links" not in products:
        return False
    if manifest.get("tf_tsv") == "written" and "tf_tsv" not in products:
        return False
    for key, record in products.items():
        if not isinstance(record, dict) or record.get("status") != "written":
            return False
        path = root / str(record.get("path") or "")
        if not path.is_file() or _sha256(path) != record.get("sha256"):
            return False
        if key == "tf_tsv" and not _tsv_header_ok(path):
            return False
        if key == "links" and not _links_header_ok(path):
            return False
    return True


def annotation_is_complete(run_dir: Path) -> bool:
    """Completion is the manifest status plus intact product hashes."""
    manifest = _read_manifest(run_dir)
    if not manifest or manifest.get("schema_version") != SCHEMA_VERSION:
        return False
    if manifest.get("adapter_version") != ADAPTER_VERSION:
        return False
    if manifest.get("status") not in {"ok", "partial", "not_applicable", "reused"}:
        return False
    if not _products_intact(run_dir, manifest):
        return False
    row = capability_for(str(manifest.get("caller") or ""))
    if row is None:
        return False
    bed = Path(str(manifest.get("footprint_bed") or (Path(run_dir) / "footprints.bed")))
    recorded = _sources_key(list(manifest.get("sources") or []))
    return _sources_key(_discover_sources(Path(run_dir), bed, row)) == recorded


def annotation_job_exit(status: str) -> int:
    """Composite-job gate. The annotation process itself stays exit 0.

    Exit 3 tells job health that annotation failed after the caller stage.
    It is not a caller failure.
    """
    if status in {"ok", "partial", "not_applicable", "reused"}:
        return 0
    return 3


def validate_annotation_product(
    run_dir: Path,
    *,
    caller: str | None,
    product: str = "tf_tsv",
) -> dict:
    """One provenance check for every annotation consumer.

    A missing manifest, a different caller, a changed source, or a hash
    mismatch is a rejection. Callers do not fall back to another file.
    """
    run_dir = Path(run_dir)
    manifest = _read_manifest(run_dir)
    if not manifest:
        return {"ok": False, "reason": "manifest_missing", "path": None, "product": product}
    if manifest.get("schema_version") != SCHEMA_VERSION:
        return {"ok": False, "reason": "schema_version", "path": None, "product": product}
    if manifest.get("adapter_version") != ADAPTER_VERSION:
        return {"ok": False, "reason": "adapter_version", "path": None, "product": product}
    if not caller:
        return {"ok": False, "reason": "caller_unverified", "path": None, "product": product}
    row = capability_for(caller)
    if not row or manifest.get("caller") != row["caller"]:
        return {
            "ok": False, "reason": "caller_mismatch", "path": None, "product": product,
            "manifest_caller": manifest.get("caller"),
        }
    if manifest.get("capability") != _capability_token(row):
        return {"ok": False, "reason": "capability_mismatch", "path": None, "product": product}
    if manifest.get("adapter") != row.get("adapter"):
        return {"ok": False, "reason": "adapter_mismatch", "path": None, "product": product}
    state = str(manifest.get("status") or "")
    if state not in {"ok", "partial", "reused"}:
        return {"ok": False, "reason": f"status:{state or 'missing'}", "path": None, "product": product}
    bed = Path(str(manifest.get("footprint_bed") or (run_dir / "footprints.bed")))
    if _sources_key(_discover_sources(run_dir, bed, row)) != _sources_key(list(manifest.get("sources") or [])):
        return {"ok": False, "reason": "source_fingerprint", "path": None, "product": product}
    record = (manifest.get("products") or {}).get(product)
    if not isinstance(record, dict) or record.get("status") != "written":
        return {"ok": False, "reason": "product_unavailable", "path": None, "product": product}
    path = run_dir / ANNOTATION_DIR / str(record.get("path") or "")
    if not path.is_file():
        return {"ok": False, "reason": "product_missing", "path": None, "product": product}
    if _sha256(path) != record.get("sha256"):
        return {"ok": False, "reason": "product_sha256", "path": None, "product": product}
    if product == "tf_tsv" and not _tsv_header_ok(path):
        return {"ok": False, "reason": "product_schema", "path": None, "product": product}
    if product == "links" and not _links_header_ok(path):
        return {"ok": False, "reason": "product_schema", "path": None, "product": product}
    return {
        "ok": True, "reason": "", "path": str(path), "product": product,
        "status": state, "caller": row["caller"],
    }


def usable_tf_tsv(path: Path | None, caller: str | None) -> Path | None:
    """Canonical product only after the shared check. A loose TSV is kept only when no manifest exists."""
    if path is None or not Path(path).is_file():
        return None
    path = Path(path)
    if path.parent.name == ANNOTATION_DIR:
        return accept_tf_annotation(path, caller)
    if _read_manifest(path.parent):
        return None
    return path


def accept_tf_annotation(path: Path | None, caller: str | None) -> Path | None:
    """Canonical TF TSV accepted by Evaluate, summary, and consensus."""
    if path is None or not Path(path).is_file():
        return None
    path = Path(path)
    if path.parent.name != ANNOTATION_DIR:
        return None
    decision = validate_annotation_product(path.parent.parent, caller=caller, product="tf_tsv")
    confirmed = decision.get("path")
    if not decision.get("ok") or not confirmed or Path(confirmed).resolve() != path.resolve():
        return None
    return path


def confirmed_tf_tsv(run_dir: Path, *, caller: str | None = None) -> Path | None:
    """TF TSV whose manifest hash still matches. A link-table failure does not hide it."""
    decision = validate_annotation_product(run_dir, caller=caller, product="tf_tsv")
    if not decision.get("ok") or not decision.get("path"):
        return None
    return Path(str(decision["path"]))


def produce_annotation(
    run_dir: Path,
    caller: str,
    *,
    footprint_bed: Path | None = None,
    force: bool = False,
) -> dict:
    """Write canonical annotation products beside a finished caller directory.

    Does not rerun the caller. A previous manifest is reused only when the
    schema, adapter, capability token, source SHA256 set, and product hashes
    still match. ``not_applicable`` is recomputed when a new source appears.
    Failures are stored in the manifest and do not modify ``footprints.bed``.
    """
    run_dir = Path(run_dir)
    row = capability_for(caller)
    bed = Path(footprint_bed) if footprint_bed else run_dir / "footprints.bed"
    if row is None:
        return _finish(run_dir, caller, "failed", "unknown caller", [], [], [], bed)
    if not force:
        reused = _reuse_if_valid(run_dir, row["caller"], bed)
        if reused is not None:
            return reused
    try:
        if row["adapter"] == "tobias":
            payload = _adapt_tobias(run_dir, bed, row["caller"])
        elif row["adapter"] == "declared_bed":
            payload = _adapt_declared_bed(run_dir, bed, row)
        elif row["adapter"] == "millipede":
            payload = _adapt_millipede(bed, row["caller"])
        elif row["adapter"] == "chrombpnet":
            payload = _adapt_chrombpnet(run_dir, bed, row["caller"])
        elif row["adapter"] == "scprinter":
            payload = _adapt_scprinter(run_dir, row["caller"])
        elif row["adapter"] == "fimo_stage":
            payload = _adapt_fimo_stage(run_dir, row["caller"])
        else:
            payload = _empty_payload("failed", f"no adapter for {row['caller']}")
    except Exception as exc:
        payload = _empty_payload("failed", f"{type(exc).__name__}: {exc}")
    return _finish(
        run_dir, row["caller"], payload["status"], payload["reason"],
        payload["links"], payload["limitations"], payload["sources"], bed,
        motifs=payload.get("motifs") or [],
    )


_CAPABILITIES: tuple[dict, ...] = (
    {
        "caller": "Neph", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open core from fp2012 columns 2-3",
        "footprint_score": "-FOS; higher is more significant",
        "motif_output": "none on the footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "Wellington", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open Wellington FDR intervals",
        "footprint_score": "Wellington footprint score copied with the FDR BED",
        "motif_output": "none on the footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "HINT", "aliases": ("RGT-HINT",), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open HINT intervals",
        "footprint_score": "HINT score on the selected BED",
        "motif_output": "none on the footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "DNase2TF", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open; column 5 is the absolute score",
        "footprint_score": "absolute footprint score; a raw p-value column is not a motif score",
        "motif_output": "none on the footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "Footprint-tools", "aliases": ("footprint-tools",), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open denovo FDR 0.01 intervals",
        "footprint_score": "detection score from the canonical denovo BED",
        "motif_output": "none on the canonical footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "ACCESS-ATAC", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "BED half-open FDR intervals",
        "footprint_score": "-log10(p)",
        "motif_output": "none on the footprint BED",
        "tf_source": "FIMO motif stage",
        "association": "fimo_stage", "tf_tsv": "fimo_stage", "adapter": "fimo_stage",
    },
    {
        "caller": "ChromBPNet", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "Fi-NeMo hit intervals, BED half-open; marginal footprint BED is a separate track",
        "footprint_score": "Fi-NeMo hit coefficient on motif hits; marginal-track values are not motif scores",
        "motif_output": "hits_unique.tsv motif_name, else the collapsed footprints.bed name",
        "tf_source": "unresolved; a motif name is not a TF symbol",
        "association": "model_hits", "tf_tsv": "unavailable", "adapter": "chrombpnet",
    },
    {
        "caller": "scPrinter", "aliases": (), "family": "motif-agnostic",
        "footprint_coordinates": "thresholded TFBS or PRINT track, BED half-open, merged overlaps",
        "footprint_score": "track value on footprints.bed; Fi-NeMo hit score is a different field",
        "motif_output": "Fi-NeMo hits BED when that step wrote one",
        "tf_source": "unresolved",
        "association": "model_hits", "tf_tsv": "unavailable", "adapter": "scprinter",
    },
    {
        "caller": "CENTIPEDE", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "motif-width BED half-open recovered from the CENTIPEDE window before footprints.bed is written",
        "footprint_score": "posterior probability",
        "motif_output": "column 4 pattern from *_sites.tsv",
        "tf_source": "unresolved unless a later verified map is present",
        "association": "native_motif", "tf_tsv": "unavailable", "adapter": "declared_bed",
        "label": "motif_label", "score_source": "footprints.bed:column5:posterior",
        "read_strand": False,
    },
    {
        "caller": "MILLIPEDE", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "site BED half-open joined to per-TF probabilities",
        "footprint_score": "MILLIPEDE binding probability",
        "motif_output": "column 4 is TF;site-name as written by millipede_join.py",
        "tf_source": "the TF argument stored before the first semicolon",
        "association": "native_tf", "tf_tsv": "native", "adapter": "millipede",
    },
    {
        "caller": "PIQ", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "motif span, 0-based half-open after PIQ's 1-based call conversion",
        "footprint_score": "purity",
        "motif_output": "column 4 motif name taken from the PIQ calls filename",
        "tf_source": "unresolved; the filename is a motif name",
        "association": "native_motif", "tf_tsv": "unavailable", "adapter": "declared_bed",
        "label": "motif_label", "score_source": "footprints.bed:column5:purity",
        "read_strand": False,
    },
    {
        "caller": "FLR", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "motif_start-1 .. motif_end, BED half-open",
        "footprint_score": "log-likelihood ratio (llr)",
        "motif_output": "column 4 motif_id",
        "tf_source": "unresolved",
        "association": "native_motif", "tf_tsv": "unavailable", "adapter": "declared_bed",
        "label": "motif_id", "score_source": "footprints.bed:column5:llr",
        "read_strand": True,
    },
    {
        "caller": "BinDNase", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "BED half-open",
        "footprint_score": "BinDNase score in column 5",
        "motif_output": "column 4 is the declared TF symbol, not a motif id",
        "tf_source": "column 4",
        "association": "native_tf", "tf_tsv": "native", "adapter": "declared_bed",
        "label": "tf_name", "score_source": "footprints.bed:column5:bindnase",
        "read_strand": False,
    },
    {
        "caller": "msCentipede", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "motif start/end from the posterior table, BED half-open",
        "footprint_score": "posterior probability converted from log posterior odds",
        "motif_output": "column 4 motif label from the posterior filename",
        "tf_source": "unresolved",
        "association": "native_motif", "tf_tsv": "unavailable", "adapter": "declared_bed",
        "label": "motif_label", "score_source": "footprints.bed:column5:posterior",
        "read_strand": False,
    },
    {
        "caller": "TOBIAS", "aliases": (), "family": "motif-informed",
        "footprint_coordinates": "BINDetect motif interval, BED half-open; the containing peak is a different interval",
        "footprint_score": "BINDetect condition footprint score",
        "motif_output": "column 4 output prefix plus bindetect_results.txt and bound BEDs",
        "tf_source": "BINDetect name column",
        "association": "native_motif", "tf_tsv": "native", "adapter": "tobias",
    },
)


def _empty_payload(status: str, reason: str) -> dict:
    return {"status": status, "reason": reason, "links": [], "limitations": [], "sources": [], "motifs": []}


def _source_record(path: Path) -> dict:
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _discover_sources(run_dir: Path, bed: Path, row: dict) -> list[dict]:
    """Files the adapter will read. A new or removed file changes this set."""
    adapter = row["adapter"]
    paths: list[Path] = []
    if adapter == "tobias":
        if bed.is_file():
            paths.append(bed)
        found = find_bindetect_table(run_dir)
        if found:
            paths.append(found)
        overview = run_dir / "overview"
        if overview.is_dir():
            bound = [
                path for path in sorted(overview.glob("*_bound.bed"))
                if "unbound" not in path.name
            ]
            if bound:
                paths.append(bound[0])
    elif adapter == "chrombpnet":
        hits = run_dir / "hit_calling" / "hits.allpeaks" / "hits_unique.tsv"
        if hits.is_file():
            paths.append(hits)
        elif bed.is_file():
            paths.append(bed)
    elif adapter == "scprinter":
        step = run_dir / "seq2print" / "step4_8"
        hits = sorted(step.glob("*.finemo_hits.bed")) if step.is_dir() else []
        collapsed = run_dir / "footprints.finemo.bed"
        chosen = hits[0] if hits else (collapsed if collapsed.is_file() else None)
        if chosen:
            paths.append(chosen)
    elif adapter == "fimo_stage":
        found = _find_provenance_tsv(run_dir)
        if found:
            path, summary = found
            paths.extend([path, Path(summary["path"])])
            scored = path.parent / "footprints_scored.bed"
            if scored.is_file():
                paths.append(scored)
    elif bed.is_file():
        paths.append(bed)
    return [_source_record(path) for path in paths]


def _adapt_tobias(run_dir: Path, bed: Path, caller: str) -> dict:
    if not bed.is_file():
        return _empty_payload("failed", f"footprint BED not found: {bed}")
    bindetect = find_bindetect_table(run_dir)
    bound = None
    overview = run_dir / "overview"
    if overview.is_dir():
        candidates = [
            path for path in sorted(overview.glob("*_bound.bed"))
            if "unbound" not in path.name
        ]
        bound = candidates[0] if candidates else None
    result = normalize_links(
        bed, bindetect=bindetect, bound_bed=bound, caller=caller,
    )
    sources = [_source_record(bed)]
    limitations = [
        "TF symbols come from BINDetect name. The output prefix is only the motif label.",
        "Peak coordinates in the bound BED are not footprint coordinates.",
    ]
    if bindetect:
        sources.append(_source_record(bindetect))
    else:
        limitations.append("BINDetect table is absent, so TF symbols stay unresolved.")
    if bound:
        sources.append(_source_record(bound))
    status = "failed" if result["status"] == "unsupported" else result["status"]
    if status == "ok" and any(link["tf_mapping_status"] != "bindetect_name" for link in result["links"]):
        status = "partial"
    if status == "empty":
        status = "partial"
    return {
        "status": status, "reason": result["reason"], "links": result["links"],
        "limitations": limitations, "sources": sources, "motifs": result.get("motifs") or [],
    }


def _adapt_declared_bed(run_dir: Path, bed: Path, row: dict) -> dict:
    del run_dir
    if not bed.is_file():
        return _empty_payload("failed", f"footprint BED not found: {bed}")
    links = _links_from_declared_columns(bed, row)
    if links is None:
        return _empty_payload("not_applicable", "footprints.bed has no rows for the declared label column")
    limitations = [row["tf_source"], row["footprint_score"]]
    status = "partial" if any(link["tf_mapping_status"] not in _RESOLVED_TF for link in links) else "ok"
    if not links:
        status = "partial"
    return {
        "status": status, "reason": "", "links": links, "limitations": limitations,
        "sources": [_source_record(bed)], "motifs": [],
    }


def _links_from_declared_columns(bed: Path, row: dict) -> list[dict] | None:
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    saw_label = False
    with bed.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            raw = line.strip()
            if not raw or raw.startswith(("#", "track", "browser")):
                continue
            parts = raw.split("\t") if "\t" in raw else raw.split()
            if len(parts) < 4:
                return None
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            label = parts[3].strip()
            if not label or label == ".":
                continue
            saw_label = True
            score = parts[4].strip() if len(parts) >= 5 else ""
            strand = ""
            if row.get("read_strand") and len(parts) >= 6 and parts[5] in {"+", "-"}:
                strand = parts[5]
            grouped[(parts[0], start, end, label)].append({"score": score, "strand": strand})
    if not saw_label:
        return None
    links: list[dict] = []
    kind = row["label"]
    for (chrom, start, end, label), hits in grouped.items():
        scores = {hit["score"] for hit in hits}
        strands = {hit["strand"] for hit in hits if hit["strand"]}
        conflict = len(hits) > 1 and (len(scores) > 1 or len(strands) > 1)
        motif_label = label if kind == "motif_label" else ""
        motif_id = ""
        tf_name = ""
        status = "unresolved"
        if kind == "motif_id":
            motif_id = label
            motif_label = label
        elif kind == "tf_name":
            tf_name = label
            status = "caller_tf_label"
        elif kind == "motif_label":
            match = MOTIF_ID_RE.search(label)
            motif_id = match.group(1) if match else ""
        footprint_score = "" if conflict else hits[0]["score"]
        strand = "" if conflict or not strands else next(iter(strands))
        links.append({
            "chrom": chrom, "start": start, "end": end,
            "motif_label": motif_label, "motif_id": motif_id,
            "tf_name": tf_name, "tf_mapping_status": status, "cluster": "",
            "footprint_score": footprint_score,
            "footprint_score_source": "" if conflict or not footprint_score else row["score_source"],
            "motif_score": "", "motif_score_source": "",
            "strand": strand,
            "strand_source": "footprints.bed:column6" if strand else "",
            "interval_motif_count": 1,
            "match_status": "ambiguous_source" if conflict else ("duplicate_identical" if len(hits) > 1 else "bed_row"),
            "caller": row["caller"], "source_bed": str(bed),
        })
    _apply_interval_counts(links)
    return links


def _adapt_millipede(bed: Path, caller: str) -> dict:
    if not bed.is_file():
        return _empty_payload("failed", f"footprint BED not found: {bed}")
    grouped: dict[tuple, list[str]] = defaultdict(list)
    saw = False
    with bed.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            raw = line.strip()
            if not raw or raw.startswith("#"):
                continue
            parts = raw.split("\t")
            if len(parts) < 5 or ";" not in parts[3]:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            saw = True
            tf_name, motif_label = parts[3].split(";", 1)
            score = parts[4].strip()
            strand = parts[5] if len(parts) >= 6 and parts[5] in {"+", "-"} else ""
            grouped[(parts[0], start, end, tf_name, motif_label)].append((score, strand))
    if not saw:
        return _empty_payload("not_applicable", "MILLIPEDE column 4 is not TF;motif")
    links = []
    for key, hits in grouped.items():
        chrom, start, end, tf_name, motif_label = key
        scores = {hit[0] for hit in hits}
        conflict = len(scores) > 1
        motif_id = motif_label if MOTIF_ID_RE.fullmatch(motif_label) else ""
        strand = "" if conflict else hits[0][1]
        links.append({
            "chrom": chrom, "start": start, "end": end,
            "motif_label": motif_label, "motif_id": motif_id,
            "tf_name": tf_name, "tf_mapping_status": "caller_tf_label" if tf_name else "missing",
            "cluster": "",
            "footprint_score": "" if conflict else hits[0][0],
            "footprint_score_source": "" if conflict or not hits[0][0] else "footprints.bed:column5:millipede_probability",
            "motif_score": "", "motif_score_source": "",
            "strand": strand, "strand_source": "footprints.bed:column6" if strand else "",
            "interval_motif_count": 1,
            "match_status": "ambiguous_source" if conflict else "bed_row",
            "caller": caller, "source_bed": str(bed),
        })
    _apply_interval_counts(links)
    return {
        "status": "ok", "reason": "", "links": links,
        "limitations": ["The TF symbol is the token before ';' written by millipede_join.py."],
        "sources": [_source_record(bed)], "motifs": [],
    }


def _adapt_chrombpnet(run_dir: Path, bed: Path, caller: str) -> dict:
    hits = run_dir / "hit_calling" / "hits.allpeaks" / "hits_unique.tsv"
    if hits.is_file():
        links = _links_from_finemo_hits(hits, caller)
        limitations = [
            "Associations come from hits_unique.tsv. footprints.bed keeps one coefficient per locus.",
            "marginal_footprints.bed is the model footprint track and is not a motif table.",
        ]
        return {
            "status": "partial", "reason": "", "links": links, "limitations": limitations,
            "sources": [_source_record(hits)], "motifs": [],
        }
    if bed.is_file():
        declared = dict(caller_capabilities()["ChromBPNet"])
        declared["label"] = "motif_label"
        declared["score_source"] = "footprints.bed:column5:hit_coefficient"
        declared["read_strand"] = True
        links = _links_from_declared_columns(bed, declared)
        if links:
            return {
                "status": "partial", "reason": "", "links": links,
                "limitations": ["hits_unique.tsv is absent, so only the collapsed footprints.bed names are available."],
                "sources": [_source_record(bed)], "motifs": [],
            }
    return _empty_payload("not_applicable", "ChromBPNet motif hits are not in this directory")


def _links_from_finemo_hits(path: Path, caller: str) -> list[dict]:
    grouped: dict[tuple, list[tuple]] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as handle:
        handle.readline()
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 13:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
                coefficient = float(parts[6])
            except ValueError:
                continue
            if coefficient <= 0 or end <= start or not parts[5].strip():
                continue
            strand = parts[12] if parts[12] in {"+", "-"} else ""
            grouped[(parts[0], start, end, parts[5].strip())].append((f"{coefficient:.6g}", strand))
    links = []
    for (chrom, start, end, label), hits in grouped.items():
        conflict = len({hit[0] for hit in hits}) > 1 or len({hit[1] for hit in hits if hit[1]}) > 1
        match = MOTIF_ID_RE.search(label)
        links.append({
            "chrom": chrom, "start": start, "end": end,
            "motif_label": label, "motif_id": match.group(1) if match else "",
            "tf_name": "", "tf_mapping_status": "unresolved", "cluster": "",
            "footprint_score": "" if conflict else hits[0][0],
            "footprint_score_source": "" if conflict else "hits_unique.tsv:hit_coefficient",
            "motif_score": "", "motif_score_source": "",
            "strand": "" if conflict else hits[0][1],
            "strand_source": "" if conflict or not hits[0][1] else "hits_unique.tsv:strand",
            "interval_motif_count": 1,
            "match_status": "ambiguous_source" if conflict else "bed_row",
            "caller": caller, "source_bed": str(path),
        })
    _apply_interval_counts(links)
    return links


def _adapt_scprinter(run_dir: Path, caller: str) -> dict:
    hits = sorted((run_dir / "seq2print" / "step4_8").glob("*.finemo_hits.bed")) if (run_dir / "seq2print" / "step4_8").is_dir() else []
    source = hits[0] if hits else None
    collapsed = run_dir / "footprints.finemo.bed"
    path = source or (collapsed if collapsed.is_file() else None)
    if path is None:
        return _empty_payload(
            "not_applicable",
            "scPrinter footprints.bed is a thresholded track. Fi-NeMo hits are not in this directory.",
        )
    declared = {
        "caller": caller, "label": "motif_label", "read_strand": True,
        "score_source": f"{path.name}:column5:finemo_hit",
    }
    links = _links_from_declared_columns(path, declared) or []
    limitations = ["The PRINT/TFBS track in footprints.bed is not a motif association."]
    if path == collapsed:
        limitations.append("footprints.finemo.bed keeps one hit per locus.")
    return {
        "status": "partial", "reason": "", "links": links, "limitations": limitations,
        "sources": [_source_record(path)], "motifs": [],
    }


def _adapt_fimo_stage(run_dir: Path, caller: str) -> dict:
    found = _find_provenance_tsv(run_dir)
    if found is None:
        return _empty_payload(
            "not_applicable",
            f"{caller} footprints do not carry motif labels. The FIMO motif stage has not written a provenance-checked annotation table.",
        )
    path, summary = found
    links = _links_from_tf_tsv(path, caller, summary["annotation_source"])
    scored = path.parent / "footprints_scored.bed"
    sources = [_source_record(path), _source_record(summary["path"])]
    if scored.is_file():
        _attach_exact_score(links, scored)
        sources.append(_source_record(scored))
    return {
        "status": "ok" if links else "partial", "reason": "", "links": links,
        "limitations": ["Motif accessions are not in the collapsed TF table."],
        "sources": sources, "motifs": [],
    }


def _find_provenance_tsv(run_dir: Path) -> tuple[Path, dict] | None:
    names = [run_dir.name]
    candidates = [
        run_dir / "footprint_tf_annotations.tsv",
        run_dir.parent / f"{run_dir.name}_motif" / "footprint_tf_annotations.tsv",
    ]
    for path in candidates:
        summary_path = path.parent / "motif_summary.json"
        if not path.is_file() or not summary_path.is_file() or not _tsv_header_ok(path):
            continue
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        source = str(summary.get("annotation_source") or "")
        if source not in {"fimo_intersect", "native_import"}:
            continue
        return path, {"path": summary_path, "annotation_source": source, "names": names}
    return None


def _links_from_tf_tsv(path: Path, caller: str, mapping_status: str) -> list[dict]:
    links: list[dict] = []
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        for raw in reader:
            try:
                start, end = int(raw["start"]), int(raw["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if end <= start:
                continue
            symbols = [part for part in str(raw.get("annotated_tfs") or "").split(_TF_SEP) if part]
            if not symbols:
                continue
            for tf_name in symbols:
                links.append({
                    "chrom": raw["chr"], "start": start, "end": end,
                    "motif_label": "", "motif_id": "",
                    "tf_name": tf_name, "tf_mapping_status": mapping_status, "cluster": "",
                    "footprint_score": "", "footprint_score_source": "",
                    "motif_score": "", "motif_score_source": "",
                    "strand": "", "strand_source": "",
                    "interval_motif_count": 1, "match_status": "bed_row",
                    "caller": caller, "source_bed": str(path),
                })
    _apply_interval_counts(links)
    return links


def _attach_exact_score(links: list[dict], scored: Path) -> None:
    scores: dict[tuple, list[str]] = defaultdict(list)
    with scored.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 5 or parts[0].startswith("#"):
                continue
            try:
                key = (parts[0], int(parts[1]), int(parts[2]))
            except ValueError:
                continue
            scores[key].append(parts[4])
    for link in links:
        hits = scores.get((link["chrom"], int(link["start"]), int(link["end"])), [])
        if len(hits) == 1:
            link["footprint_score"] = hits[0]
            link["footprint_score_source"] = "footprints_scored.bed:column5"
        elif len(hits) > 1:
            link["match_status"] = "ambiguous_source"


def _apply_interval_counts(links: list[dict]) -> None:
    counts: dict[tuple, int] = defaultdict(int)
    for link in links:
        counts[(link["chrom"], int(link["start"]), int(link["end"]))] += 1
    for link in links:
        count = counts[(link["chrom"], int(link["start"]), int(link["end"]))]
        link["interval_motif_count"] = count
        if link["match_status"] == "ambiguous_source":
            continue
        if count > 1:
            link["match_status"] = "shared_interval"


def _reuse_if_valid(run_dir: Path, caller: str, bed: Path) -> dict | None:
    manifest = _read_manifest(run_dir)
    row = capability_for(caller)
    if not manifest or row is None or manifest.get("schema_version") != SCHEMA_VERSION:
        return None
    if manifest.get("adapter_version") != ADAPTER_VERSION:
        return None
    if manifest.get("caller") != caller or manifest.get("adapter") != row["adapter"]:
        return None
    if manifest.get("capability") != _capability_token(row):
        return None
    if manifest.get("status") not in {"ok", "partial", "reused", "not_applicable"}:
        return None
    if not _products_intact(run_dir, manifest):
        return None
    root = Path(run_dir) / ANNOTATION_DIR
    if manifest.get("tf_tsv") != "written" and (root / "footprint_tf_annotations.tsv").is_file():
        return None
    if manifest.get("association") != "written" and (root / LINKS_NAME).is_file():
        return None
    if _sources_key(_discover_sources(run_dir, bed, row)) != _sources_key(list(manifest.get("sources") or [])):
        return None
    reused = dict(manifest)
    reused["status"] = "reused"
    reused["reused"] = True
    return reused


def _finish(run_dir, caller, status, reason, links, limitations, sources, bed, motifs=None) -> dict:
    root = Path(run_dir) / ANNOTATION_DIR
    root.mkdir(parents=True, exist_ok=True)
    products: dict[str, dict] = {}
    resolved = [link for link in links if link.get("tf_mapping_status") in _RESOLVED_TF and link.get("tf_name")]
    if links:
        link_path = root / LINKS_NAME
        write_links(link_path, links)
        products["links"] = {
            "path": link_path.name, "sha256": _sha256(link_path),
            "bytes": link_path.stat().st_size, "status": "written",
        }
    if resolved:
        tf_path = root / "footprint_tf_annotations.tsv"
        write_tf_annotations(tf_path, links)
        products["tf_tsv"] = {
            "path": tf_path.name, "sha256": _sha256(tf_path),
            "bytes": tf_path.stat().st_size, "status": "written",
        }
    else:
        stale_tf = root / "footprint_tf_annotations.tsv"
        if stale_tf.is_file():
            stale_tf.unlink()
    if not links:
        stale_links = root / LINKS_NAME
        if stale_links.is_file():
            stale_links.unlink()
    tf_state = "written" if "tf_tsv" in products else (
        "not_applicable" if status == "not_applicable" else "unavailable"
    )
    association = "written" if links else ("not_applicable" if status == "not_applicable" else "unavailable")
    if status == "empty":
        status = "partial"
    row = capability_for(caller) or {}
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "adapter_version": ADAPTER_VERSION,
        "adapter": row.get("adapter"),
        "capability": _capability_token(row) if row else "",
        "caller": caller,
        "status": status,
        "reason": reason,
        "association": association,
        "tf_tsv": tf_state,
        "products": products,
        "sources": sources,
        "limitations": limitations,
        "coordinate_convention": "bed_half_open",
        "footprint_bed": str(bed),
    }
    (root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    manifest["links"] = links
    manifest["motifs"] = motifs or []
    return manifest


def _read_manifest(run_dir: Path) -> dict | None:
    path = Path(run_dir) / ANNOTATION_DIR / MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _links_header_ok(path: Path) -> bool:
    try:
        first = path.open(encoding="utf-8").readline().rstrip("\n")
    except OSError:
        return False
    return first.split("\t") == list(LINK_COLUMNS)


def _tsv_header_ok(path: Path) -> bool:
    try:
        first = path.open(encoding="utf-8").readline().rstrip("\n")
    except OSError:
        return False
    return first.split("\t") == ["chr", "start", "end", "annotated_tfs"]


def _write_dicts(path: Path, columns: tuple[str, ...], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), delimiter="\t",
                                lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
