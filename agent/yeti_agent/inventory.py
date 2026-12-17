"""Classify configured references and benchmark datasets without downloading."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

CONFIG = (
    Path(__file__).resolve().parents[2]
    / "mcp-footprinting-agent"
    / "config"
    / "config.yaml"
)

# bam/peaks stay in the returned ``files`` map. The other labels only affect
# ``linked_by`` so a FASTQ or fragment library is not described from empty slots.
_LINK_LABELS = (
    "bam",
    "bam_r2",
    "peaks",
    "fragments",
    "barcodes",
    "fastq_r1",
    "fastq_r2",
)


def _classify_reference(
    key: str,
    value: Any,
    local_refs: list[dict[str, Any]],
    needs_source: list[dict[str, Any]],
) -> None:
    """Record one reference, including a single nested asset map such as chip_bed."""
    if isinstance(value, dict) and value.get("path"):
        local_refs.append({"key": key, "path": value["path"]})
        return
    if isinstance(value, str) and value.startswith("/"):
        local_refs.append({"key": key, "path": value})
        return
    if isinstance(value, dict) and "filename" in value and not value.get("url"):
        needs_source.append({"key": key, "filename": value.get("filename")})
        return
    if isinstance(value, dict) and not any(name in value for name in ("path", "filename", "url")):
        for child, child_value in value.items():
            if isinstance(child_value, dict):
                _classify_reference(f"{key}.{child}", child_value, local_refs, needs_source)


def _file_view(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "accession": item.get("accession"),
        "local": item.get("local") or None,
        "url": item.get("url") or None,
    }


def _linked_by(slots: dict[str, dict[str, Any]]) -> str:
    """Prefer a prepared local path over a download URL.

    Datasets with neither are unlinked. They are not reported as URL-backed.
    """
    if any(item.get("local") for item in slots.values()):
        return "local path"
    if any(item.get("url") for item in slots.values()):
        return "url"
    return "unlinked"


def classify_config(path: str | Path | None = None) -> dict[str, Any]:
    """Split reference/dataset entries into local paths vs missing links.

    `local:` / `path:` means a prepared file path, not an ENCODE or HTTPS fetch.
    A dataset that sets `local:` stays linked by that path when a url is also present.
    `{filename, url: ""}` is needs_source: required by some tools, no download URL.
    Nested asset maps such as `chip_bed.<cell>` use the same rule.
    `dataset_count` is every entry under `benchmark_datasets`.
    """
    cfg = yaml.safe_load(Path(path or CONFIG).read_text(encoding="utf-8"))
    local_refs: list[dict[str, Any]] = []
    needs_source: list[dict[str, Any]] = []
    for key, value in (cfg.get("references") or {}).items():
        _classify_reference(str(key), value, local_refs, needs_source)

    datasets = []
    for name, spec in (cfg.get("benchmark_datasets") or {}).items():
        files: dict[str, dict[str, Any]] = {}
        slots: dict[str, dict[str, Any]] = {}
        for label in _LINK_LABELS:
            item = spec.get(label)
            if item is None and label in ("bam", "peaks"):
                item = {}
            view = _file_view(item)
            if view is None:
                continue
            if label in ("bam", "peaks"):
                files[label] = view
            if view.get("local") or view.get("url") or label in ("bam", "peaks"):
                slots[label] = view
        datasets.append(
            {
                "dataset": name,
                "assay": spec.get("assay"),
                "files": files,
                "linked_by": _linked_by(slots),
            }
        )

    gt = cfg.get("benchmark_ground_truth") or {}
    return {
        "local_references": local_refs,
        "needs_source": needs_source,
        "datasets": datasets,
        "dataset_count": len(datasets),
        "benchmark_data_dir": cfg.get("benchmark_data_dir") or None,
        "reference_bundle_url": (cfg.get("reference_bundle") or {}).get("url") or None,
        "chip_bed_configured": bool((cfg.get("references") or {}).get("chip_bed")),
        "ground_truth_local": {
            "fimo_root_dir": gt.get("fimo_root_dir") or None,
            "tf_list_file": gt.get("tf_list_file") or None,
            "chip_bed_dir": gt.get("chip_bed_dir") or None,
            "url": gt.get("url") or None,
        },
    }
