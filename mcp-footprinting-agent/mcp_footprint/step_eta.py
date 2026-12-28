"""Per-step wall-time estimates from previous benchmark runs.

The resource table records caller wall and, for motif-split methods, the
parallel motif wait. Reevaluate means supply evaluate. LDSC and g-chromVAR
share one reference total. mpbs_peak and finemapping scale from
data/runtime_reference.json (assay, group count, group size, cores), not from
one saved example.
Setup uses a short-task prior. Downloads use recorded sizes and a short
cluster probe (bytes per second), falling back to 5 MB/s when no probe is stored.

Library size uses the same depth curve as ``estimate_runtime``. CPU-sensitive
methods scale from the historical 4-core hygon wall to the requested core
count. A chromosome subset scales caller, motif, and evaluate. TF count scales
motif and a motif-informed caller. Calling for a motif-agnostic method does
not change with TF count. Its later Motif annotation does: when that caller
has no motif wall, the estimate uses the per-TF rate of recorded separate
motif jobs for the same assay. Slurm versus a direct run, and Apptainer
versus Docker, change the note: the table has no separate queue time and no
Docker timings.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlparse
from pathlib import Path
from typing import Any

from .job_resources import _points, _scale_hours, estimate_runtime, format_duration
from .registry import normalize_assay

_DATA = Path(__file__).resolve().parents[1] / "data"
_TABLE_PATH = _DATA / "step_runtime.json"
_REFERENCE_PATH = _DATA / "runtime_reference.json"
_ALIAS = {"scPrinter-PRINT": "scPrinter"}
_DEPTH_FRACTION = {
    "5pct": 0.05,
    "10pct": 0.10,
    "25pct": 0.25,
    "50pct": 0.50,
    "100pct": 1.00,
}
# Stages whose time is not inside the caller wall.
_DOWNSTREAM = {"motif", "evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping"}
# Upstream of the caller. These keep their own estimate and never take a slice of caller wall time.
_PREP_IDS = frozenset({
    "peaks",
    "peaks_optional",
    "pseudocutsite",
    "deaminase_prep",
    "liftover_fragments",
    "scatac_pseudobulk",
    "bedpe_pseudobulk",
    "downsample",
    "peaks_fimo",
})
_GWAS = ("ldsc", "gchromvar")
_ELAPSED = re.compile(r"elapsed_s=(\d+(?:\.\d+)?)")
# Planning rate for archives whose size is known and whose wall time was not logged.
_TRANSFER_MB_PER_S = 5.0
_FINEMAP_HOURS = 1.12
_MPBS_SOURCE_NOTE = {
    "pipeline": "elapsed_sec from the K562_DNase 100% mpbs metrics.json. Median phase_steps across 56 units of the same method is 1.30 h",
    "per_tf": "sum of per-TF tf_elapsed_sec from the K562_DNase literature batch",
    "slurm": "wall clock of the K562_DNase peak MPBS Slurm job (4 cores)",
}
# Recorded archive sizes (bytes). FOODIE mates are the config expected_bytes sums.
_FOODIE_BYTES = int(round((64_969_763_955 + 74_162_827_589) / 2))
_DOWNLOAD_BYTES = {
    "stage_benchmark_fimo_cache": int(7.5 * 1024**3),
    "ensure_references": 1 * 1024**3,
    "ensure_hint_rgtdata": 2 * 1024**3,
    "stage_benchmark_reference_set": 10 * 1024**3,
    "stage_benchmark_chip_unions": 2 * 1024**3,
    "pull_container_images": 4 * 1024**3,
    "fetch_benchmark_data": 8 * 1024**3,
    "search_then_download": 8 * 1024**3,
    "bootstrap_scprinter_offline_cache": 20 * 1024**3,
}
_SETUP_HOURS = {
    # Legacy internal step ids keep the same prior for old estimate fixtures.
    "plan_docker_environment": 0.05,
    "plan_apptainer_environment": 0.05,
    "install_remote_apptainer": 0.5,
    "plan_workdir": 0.05,
    "plan_setup_environment": 0.05,
    "run_setup_environment": 0.05,
    "check_run_readiness": 0.1,
    "ensure_fimo": 0.25,
    "ensure_cell_tf_list": 0.1,
    "plan_fimo_cache_staging": 0.05,
    "plan_evaluate_ground_truth": 0.05,
    "import_evaluate_reference_set_cache": 0.15,
    "plan_chip_union_staging": 0.05,
    "import_chip_union_beds": 0.15,
    "ensure_scprinter_cache": 0.5,
    "build_peakseq_mapdir": 1.0,
    "sync_drivers": 0.1,
    "prepare_run": 0.1,
    "submit_job": 0.05,
    "run_downstream": 0.05,
}
# These steps do work that tracks the chromosome range. Archive downloads do not.
_GENOME_SCALED_SETUP = frozenset({"build_peakseq_mapdir", "ensure_hint_rgtdata"})

_SETUP_NOTES = {
    "install_remote_apptainer": "install Apptainer into the user directory; plan half an hour",
    "ensure_fimo": "check an existing FIMO; a whole-genome rescan is much longer than this check",
    "build_peakseq_mapdir": "build the PeakSeq reference; plan 1 hour",
}
_PROBE_BYTES = 4 * 1024 * 1024
_PROBE_TTL_S = 30 * 60
_PROBE_MIN_BYTES = 1_000_000
# Image pulls can sit on a slow registry handshake before the first log line.
# Eight seconds marked a later-successful pull as "did not start".
_IMAGE_PROBE_START_WAIT_S = 30
_IMAGE_PROBE_SAMPLE_S = 15
_IMAGE_PROBE_TIMEOUT_S = 50
_ENCODE_BAM = "https://www.encodeproject.org/files/ENCFF257HEE/@@download/ENCFF257HEE.bam"
_PUBLIC_ZENODO = (
    "https://zenodo.org/records/6383269/files/BM_CD34_Rep1_atac_fragments.tsv.gz?download=1"
)
# One representative URL per download step. Restricted Zenodo records are still
# probed; a login page is rejected and replaced by the public file on that host.
_DOWNLOAD_URLS = {
    "stage_benchmark_fimo_cache": (
        "https://zenodo.org/records/23171620/files/"
        "hg38_JASPAR2026_FIMO_1e-4_sorted_bed6_cache.tar.gz?download=1"
    ),
    "stage_benchmark_chip_unions": (
        "https://zenodo.org/records/23060054/files/K562_ENCODE_TF_ChIP_peaks.tar.gz?download=1"
    ),
    "stage_benchmark_reference_set": (
        "https://zenodo.org/records/23171650/files/reference_set_global_merged.tar.gz?download=1"
    ),
    "ensure_references": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.fa.gz",
    "fetch_benchmark_data": _ENCODE_BAM,
    "search_then_download": _ENCODE_BAM,
    "bootstrap_scprinter_offline_cache": _PUBLIC_ZENODO,
}
_HOST_FALLBACK = {"zenodo.org": _PUBLIC_ZENODO}
_CURL_STAT = re.compile(
    r"bytes=(\d+(?:\.\d+)?)\s+time=(\d+(?:\.\d+)?)\s+speed=(\d+(?:\.\d+)?)"
)
_DOWNLOAD_NOTES = {
    "bootstrap_scprinter_offline_cache": "cold-start cache about 20 GiB",
    "stage_benchmark_fimo_cache": "configured FIMO cache about 7.5 GiB",
    "stage_benchmark_reference_set": "Reference Set size is not in the config; plan 10 GiB",
    "stage_benchmark_chip_unions": "ChIP unions for two cell lines, plan 2 GiB",
    "ensure_references": "hg38 fasta.gz about 1 GiB",
    "ensure_hint_rgtdata": "RGT-HINT rgtdata, plan 2 GiB",
    "pull_container_images": "images on this path, plan 4 GiB",
    "fetch_benchmark_data": "example BAM, plan 8 GiB",
    "search_then_download": "one dataset after search, plan 8 GiB",
}

# GRCh38 chromosome lengths, used only to scale a requested subset.
_HG38 = {
    "chr1": 248956422, "chr2": 242193529, "chr3": 198295559, "chr4": 190214555,
    "chr5": 181538259, "chr6": 170805979, "chr7": 159345973, "chr8": 145138636,
    "chr9": 138394717, "chr10": 133797422, "chr11": 135086622, "chr12": 133275309,
    "chr13": 114364328, "chr14": 107043718, "chr15": 101991189, "chr16": 90338345,
    "chr17": 83257441, "chr18": 80373285, "chr19": 58617616, "chr20": 64444167,
    "chr21": 46709983, "chr22": 50818468, "chrX": 156040895, "chrY": 57227415,
}
_HG38_TOTAL = sum(_HG38.values())


def _canon(caller: str | None) -> str:
    from .method_identity import canonical_method_id

    name = str(caller or "").strip()
    return canonical_method_id(name) or _ALIAS.get(name, name)


@lru_cache(maxsize=1)
def _motif_informed_names() -> frozenset[str]:
    """Callers whose own wall depends on how many motifs they scan."""
    from .motif_strategy import strategy_bucket
    from .registry import load_registry

    path = Path(__file__).resolve().parents[1] / "registry" / "tools.yaml"
    if not path.is_file():
        return frozenset()
    registry = load_registry(path)
    return frozenset(
        name for name, info in registry.items()
        if strategy_bucket(info if isinstance(info, dict) else {}) == "motif-informed"
    )


def reference_motif_count(cell_line: str | None) -> int | None:
    """Motifs in the benchmark panel for this cell line.

    The fitted and published caller walls were measured on that panel.
    A smaller run scales from this count.
    """
    key = str(cell_line or "").strip().lower().replace("_", "")
    filename = {
        "gm12878": "motif_accessions.chip_gm12878.txt",
        "k562": "motif_accessions.chip_k562.txt",
    }.get(key)
    if not filename:
        return None
    path = _DATA / "motif_lists" / filename
    if not path.is_file():
        return None
    count = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#"))
    return count or None


def motif_wall_factor(caller: str | None, n_tfs: float | None, cell_line: str | None) -> tuple[float, str]:
    """Scale a motif-informed caller wall from the benchmark panel to this run."""
    asked = _positive(n_tfs)
    if not asked or not _binds_motifs(caller):
        return 1.0, ""
    panel = reference_motif_count(cell_line)
    if not panel:
        return 1.0, (
            f"this run has {int(asked)} motifs; "
            "the benchmark panel size for this cell line is unknown, so the wall was not scaled"
        )
    if abs(float(asked) - float(panel)) < 0.5:
        return 1.0, f"this run has {int(asked)} motifs, the same size as the benchmark panel"
    factor = float(asked) / float(panel)
    return factor, f"{int(asked)} motifs / {panel} in the benchmark panel"


def _binds_motifs(caller: str | None) -> bool:
    name = _canon(caller)
    if not name:
        return False
    names = _motif_informed_names()
    if name in names:
        return True
    folded = name.lower()
    return any(item.lower() == folded for item in names)


@lru_cache(maxsize=1)
def load_step_table() -> dict[str, Any]:
    if not _TABLE_PATH.is_file():
        return {}
    data = json.loads(_TABLE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    if _REFERENCE_PATH.is_file():
        extra = json.loads(_REFERENCE_PATH.read_text(encoding="utf-8"))
        if isinstance(extra, dict):
            for key in (
                "mpbs_runs", "finemapping_runs", "caller_runs",
                "evaluate_runs", "ldsc_runs", "gchromvar_runs",
            ):
                rows = extra.get(key)
                if key not in data and isinstance(rows, list):
                    data[key] = rows
    return data


def _median(vals: list[float]) -> float:
    ordered = sorted(vals)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _assay_token(assay: str | None) -> str:
    folded = normalize_assay(assay or "").lower().replace("-", "").replace("_", "")
    if "deaminase" in folded or folded.startswith("access"):
        return "deaminase"
    if "scatac" in folded:
        return "scATAC"
    if "atac" in folded:
        return "ATAC"
    if "dnase" in folded:
        return "DNase"
    return ""


def _count_label(value: float, noun: str) -> str:
    number = float(value)
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f} million {noun}"
    if number >= 1000:
        return f"{number / 1000:.1f} thousand {noun}"
    return f"{int(round(number))} {noun}"


def _positive(value: Any) -> float | None:
    if isinstance(value, (int, float)) and float(value) > 0:
        return float(value)
    return None


_MPBS_SOURCE = {
    "per_tf": "sum of per-TF times",
    "pipeline": "pipeline wall clock",
    "slurm": "Slurm job wall clock",
}


def _match_cell(rows: list[dict[str, Any]], est: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    blob = " ".join(str(est.get(key) or "") for key in ("cell_line", "sample")).lower()
    if not blob.strip():
        return rows, ""
    cells = sorted(
        {str(row.get("sample") or "").split("_", 1)[0] for row in rows if row.get("sample")},
        key=len,
        reverse=True,
    )
    for cell in cells:
        if cell and cell.lower() in blob:
            narrowed = [
                row for row in rows
                if str(row.get("sample") or "").lower().startswith(cell.lower() + "_")
                or str(row.get("sample") or "").lower() == cell.lower()
            ]
            if narrowed:
                return narrowed, cell
    return rows, ""


def _match_depth(rows: list[dict[str, Any]], est: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    frac = _depth_fraction(est)
    if frac is None:
        return rows, ""
    target = int(round(frac * 100))
    near = [
        row for row in rows
        if abs(int(row.get("depth_pct") or 100) - target) <= 15
    ]
    if near:
        return near, f"depth about {target}%"
    return rows, "no record near this library depth; use every depth and do not scale by library fraction"


def _scale_mpbs(
    rows: list[dict[str, Any]],
    caller: str | None,
    assay: str | None,
    est: dict[str, Any],
) -> dict[str, Any] | None:
    """Scale mpbs wall from rows that match this method and the user's data."""
    method = _canon(caller)
    same = [
        row for row in rows
        if row.get("method") == method
        and row.get("status") == "ok"
        and _positive(row.get("wall_sec"))
    ]
    if not same:
        return None
    token = _assay_token(assay)
    assay_note = token or "assay not split"
    if token:
        matched = [row for row in same if _assay_token(str(row.get("assay") or "")) == token]
        if matched:
            same = matched
        else:
            return None
    same, cell = _match_cell(same, est)
    same, depth_note = _match_depth(same, est)
    sources = "、".join(
        _MPBS_SOURCE.get(name, name)
        for name in dict.fromkeys(str(row.get("source") or "") for row in same)
        if name
    )
    n_groups = _positive(est.get("n_groups"))
    group_size = _positive(est.get("group_size"))
    groups = [_positive(row.get("n_groups")) for row in same]
    groups = [value for value in groups if value]
    sites = [_positive(row.get("n_sites")) for row in same]
    sites = [value for value in sites if value]
    sizes = [_positive(row.get("mean_group_size")) for row in same]
    sizes = [value for value in sizes if value]
    med_wall = _median([float(row["wall_sec"]) for row in same])
    size_scaled = False
    if n_groups and group_size and sites:
        rate = _median([float(row["wall_sec"]) / float(row["n_sites"]) for row in same if _positive(row.get("n_sites"))])
        hours = rate * n_groups * group_size / 3600.0
        size_scaled = True
        how = (
            f"per-site time; this run has {int(n_groups)} groups, {_count_label(group_size, 'sites')} each"
        )
    elif n_groups and groups:
        rate = _median([
            float(row["wall_sec"]) / float(row["n_groups"])
            for row in same if _positive(row.get("n_groups"))
        ])
        hours = rate * n_groups / 3600.0
        how = f"this run has {int(n_groups)} groups"
        if sizes:
            how += f"; group size uses the historical median {_count_label(_median(sizes), 'sites')}"
    else:
        hours = med_wall / 3600.0
        bits = [f"median wall clock of {len(same)} records"]
        if n_groups and not groups:
            bits.append(f"{int(n_groups)} groups were given, but these records have no per-group count")
        elif not n_groups:
            bits.append("group count was not given")
        if groups:
            bits.append(f"median {_count_label(_median(groups), 'groups')}")
        if sizes:
            bits.append(f"about {_count_label(_median(sizes), 'sites')} per group")
        elif sites:
            lo, hi = min(sites), max(sites)
            if lo == hi:
                bits.append(f"total sites {_count_label(lo, 'sites')}")
            else:
                bits.append(f"total sites {_count_label(lo, 'sites')}–{_count_label(hi, 'sites')}")
        how = "，".join(bits)
    where = assay_note if not cell else f"{assay_note}、{cell}"
    if not cell and len({str(row.get("sample") or "").split("_", 1)[0] for row in same}) > 1:
        where += "; cell line not specified"
    basis = f"{method} {where}：{sources}。{how}"
    if depth_note:
        basis += f"。{depth_note}"
    return {"hours": hours, "basis": basis, "size_scaled": size_scaled}


def _scale_finemap(
    rows: list[dict[str, Any]],
    est: dict[str, Any],
    caller: str | None = None,
) -> dict[str, Any] | None:
    """Scale finemapping from completed jobs: loci, SNPs per locus, and cores."""
    method = _canon(caller) if caller else ""
    tagged = [
        row for row in rows
        if str(row.get("method") or row.get("caller") or "").strip()
    ]
    if method and tagged:
        rows = [
            row for row in tagged
            if _canon(str(row.get("method") or row.get("caller"))) == method
        ]
        if not rows:
            return None
    done = [
        row for row in rows
        if row.get("status") == "completed"
        and _positive(row.get("n_loci"))
        and _positive(row.get("wall_sec"))
        and _positive(row.get("cpus"))
    ]
    if not done:
        return None
    rates = [float(row["wall_sec"]) / float(row["n_loci"]) for row in done]
    midpoint = _median(rates)
    pool = [row for row, rate in zip(done, rates) if rate >= midpoint / 4]
    if not pool:
        pool = done
    dropped = len(done) - len(pool)
    ref = int(round(_median([float(row["cpus"]) for row in pool])))
    pool = [row for row in pool if int(row["cpus"]) == ref] or pool
    sec = _median([float(row["wall_sec"]) / float(row["n_loci"]) for row in pool])
    snps = [_positive(row.get("mean_snps")) for row in pool]
    snps = [value for value in snps if value]
    med_snps = _median(snps) if snps else None
    med_loci = _median([float(row["n_loci"]) for row in pool])
    n_loci = _positive(est.get("n_loci")) or med_loci
    assumed = _positive(est.get("n_loci")) is None
    scale = 1.0
    if med_snps and _positive(est.get("locus_snps")):
        scale = max(0.25, min(4.0, float(est["locus_snps"]) / med_snps))
        snp_note = (
            f"SNPs per locus scaled from the historical {_count_label(med_snps, 'SNPs')} "
            f"to {_count_label(float(est['locus_snps']), 'SNPs')} this time"
        )
    elif med_snps:
        snp_note = f"about {_count_label(med_snps, 'SNPs')} per locus (no separate size given)"
    else:
        snp_note = "no SNP count per locus"
    traits = int(_positive(est.get("n_traits")) or 1)
    hours = sec * scale * n_loci * traits / 3600.0
    cancelled = sum(
        1 for row in rows
        if row.get("status") == "cancelled" and _positive(row.get("wall_sec"))
    )
    locus_note = f"{int(round(n_loci))} loci"
    if assumed:
        locus_note += " (locus count not given; using the median of these records)"
    basis = (
        f"{len(pool)} finished finemapping runs, median {sec:.1f} s per locus ({ref} cores). "
        f"This run uses {locus_note}; {snp_note}"
    )
    if traits > 1:
        basis += f"; {traits} traits computed separately and summed"
    if dropped:
        basis += f". {dropped} finished records had locus counts that did not match the wall clock and were not used for the rate"
    if cancelled:
        basis += f". {cancelled} cancelled attempts are in the table and were not added"
    return {"hours": hours, "basis": basis, "ref_cpus": ref}


def _narrow_runs(
    rows: list[dict[str, Any]],
    caller: str | None,
    assay: str | None,
    est: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    """Keep rows for this method, assay, cell, and library depth."""
    method = _canon(caller)
    same = [
        row for row in rows
        if row.get("method") == method and row.get("status", "ok") == "ok" and _positive(row.get("wall_sec"))
    ]
    if not same:
        return [], ""
    token = _assay_token(assay)
    note = token or "assay not split"
    if token:
        matched = [row for row in same if _assay_token(str(row.get("assay") or "")) == token]
        if matched:
            same = matched
        else:
            return [], f"no {token} records for this method"
    same, cell = _match_cell(same, est)
    if not cell:
        blob = " ".join(str(est.get(key) or "") for key in ("cell_line", "sample")).lower()
        labels = sorted(
            {str(row.get("cell_line") or "") for row in same if row.get("cell_line")},
            key=len, reverse=True,
        )
        for label in labels:
            if label.lower() in blob:
                narrowed = [row for row in same if str(row.get("cell_line") or "").lower() == label.lower()]
                if narrowed:
                    same, cell = narrowed, label
                    break
    if cell:
        note = f"{note}、{cell}"
    elif len({str(row.get("sample") or "").split("_", 1)[0] for row in same if row.get("sample")}) > 1:
        note += "; cell line not specified"
    if _depth_fraction(est) is None:
        full = [row for row in same if int(row.get("depth_pct") or 100) >= 90]
        if full and len(full) < len(same):
            same = full
            note += ". library depth was not given; use the full-depth records"
    else:
        same, depth_note = _match_depth(same, est)
        if depth_note:
            note += f"。{depth_note}"
    return same, note


def _scale_by_groups(
    pool: list[dict[str, Any]],
    est: dict[str, Any],
    *,
    noun: str,
    use_groups: bool,
) -> tuple[float, str]:
    walls = [float(row["wall_sec"]) for row in pool]
    groups = [value for value in (_positive(row.get("n_groups")) for row in pool) if value]
    asked = _positive(est.get("n_groups")) if use_groups else None
    if asked and groups:
        rate = _median([
            float(row["wall_sec"]) / float(row["n_groups"])
            for row in pool if _positive(row.get("n_groups"))
        ])
        hours = rate * asked / 3600.0
        how = f"this run has {int(asked)} {noun}, using the historical time per group"
    else:
        annotations = _positive(est.get("n_annotations"))
        if annotations and groups and _median(groups) <= 1.5:
            hours = _median(walls) / 3600.0 * annotations
            how = f"one record is one {noun}; this run has {int(annotations)}"
        else:
            hours = _median(walls) / 3600.0
            how = f"median wall clock of {len(pool)} records"
            if groups:
                how += f"; median {_count_label(_median(groups), noun)}"
            if use_groups and not asked:
                how += "; group count was not given"
            elif use_groups and asked and not groups:
                how += f". {int(asked)} {noun} were given, but these records have no group count"
    return hours, how


def _scale_caller(rows: list[dict[str, Any]], caller: str | None, assay: str | None,
                  est: dict[str, Any]) -> dict[str, Any] | None:
    pool, where = _narrow_runs(rows, caller, assay, est)
    if not pool:
        return None
    motif_rows = [row for row in pool if _positive(row.get("motif_sec"))]
    informed = _binds_motifs(caller)
    motif_hours = None
    motif_basis = ""
    motif_in_caller = False
    if motif_rows:
        motif_as_wall = [{**row, "wall_sec": row["motif_sec"]} for row in motif_rows]
        motif_hours, motif_how = _scale_by_groups(motif_as_wall, est, noun="TF", use_groups=True)
        motif_basis = f"{_canon(caller)} {where}：motif {motif_how}"
        caller_hours = _median([float(row["wall_sec"]) for row in pool]) / 3600.0
        caller_how = f"calling uses the median wall clock of {len(pool)} records; TF count scales only the separate motif step"
    elif informed:
        caller_hours, caller_how = _scale_by_groups(pool, est, noun="TF", use_groups=True)
        motif_in_caller = True
    else:
        caller_hours = _median([float(row["wall_sec"]) for row in pool]) / 3600.0
        caller_how = f"median wall clock of {len(pool)} records. Motif-agnostic calling does not change with TF count"
        asked = _positive(est.get("n_groups"))
        if asked:
            caller_how += f". The {int(asked)} TFs this time enter motif only"
    return {
        "caller_hours": caller_hours,
        "motif_hours": motif_hours,
        "motif_in_caller": motif_in_caller,
        "basis": f"{_canon(caller)} {where}：{caller_how}",
        "motif_basis": motif_basis,
    }


def _annotation_from_recorded_motif_jobs(
    rows: list[dict[str, Any]],
    assay: str | None,
    est: dict[str, Any],
) -> dict[str, Any] | None:
    """Estimate Motif annotation when this caller has no motif wall of its own.

    The rate is the median seconds per TF from separate motif jobs recorded
    for the same assay. This run's TF count scales that rate. A chromosome
    subset is applied later with the other motif hours.
    """
    token = _assay_token(assay)
    pool = [
        row for row in rows
        if row.get("status", "ok") == "ok"
        and _positive(row.get("motif_sec"))
        and _positive(row.get("n_groups"))
        and (not token or _assay_token(str(row.get("assay") or "")) == token)
    ]
    if not pool:
        return None
    pool, depth_note = _match_depth(pool, est)
    pool, cell = _match_cell(pool, est)
    if not pool:
        return None
    rate = _median([
        float(row["motif_sec"]) / float(row["n_groups"])
        for row in pool
    ])
    asked = _positive(est.get("n_groups"))
    if asked:
        hours = rate * asked / 3600.0
        scope = f"this run annotates {int(asked)} TFs"
    else:
        hours = _median([float(row["motif_sec"]) for row in pool]) / 3600.0
        scope = "TF count was not given, so this uses the median recorded motif job"
    methods = sorted({str(row.get("method") or "") for row in pool if row.get("method")})
    where = token or "assay not split"
    if cell:
        where = f"{where}, {cell}"
    basis = (
        f"Motif annotation. This caller has no motif wall. "
        f"{len(pool)} separate motif jobs from {len(methods)} methods ({where}), "
        f"median {rate:.1f} s per TF. {scope}"
    )
    if depth_note:
        basis = f"{basis}. {depth_note}"
    return {"motif_hours": round(hours, 4), "motif_basis": basis}


def _scale_named(
    rows: list[dict[str, Any]],
    caller: str | None,
    assay: str | None,
    est: dict[str, Any],
    *,
    noun: str,
    use_groups: bool,
) -> dict[str, Any] | None:
    if not rows:
        return None
    pool, where = _narrow_runs(rows, caller, assay, est)
    if not pool:
        return None
    hours, how = _scale_by_groups(pool, est, noun=noun, use_groups=use_groups)
    return {"hours": hours, "basis": f"{where}：{how}"}


def _curves(caller: str, assay: str | None, table: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    table = load_step_table() if table is None else table
    want = _canon(caller)
    canon_assay = normalize_assay(assay) if assay else ""
    found: dict[str, dict[str, Any]] = {}
    fallback: dict[str, dict[str, Any]] = {}
    for row in table.get("rows") or []:
        if _canon(str(row.get("caller") or "")) != want:
            continue
        depth = str(row.get("depth") or "")
        if not depth:
            continue
        slot = fallback if not canon_assay or normalize_assay(str(row.get("assay") or "")) != canon_assay else found
        slot.setdefault(depth, {"caller": [], "motif": []})
        if isinstance(row.get("caller_hours"), (int, float)):
            slot[depth]["caller"].append(float(row["caller_hours"]))
        if isinstance(row.get("motif_hours"), (int, float)):
            slot[depth]["motif"].append(float(row["motif_hours"]))
    use = found if canon_assay else {}
    out: dict[str, dict[str, Any]] = {}
    for depth, bucket in use.items():
        callers = bucket["caller"]
        motifs = bucket["motif"]
        if not callers:
            continue
        out[depth] = {
            "caller_hours": _median(callers),
            "motif_hours": None if not motifs else _median(motifs),
        }
    return out


def _curve_hours(by_depth: dict[str, float], est: dict[str, Any]) -> float | None:
    points = _points(by_depth)
    if not points:
        return None
    if est.get("mode") == "library" and est.get("library_fraction"):
        return _scale_hours(points, float(est["library_fraction"]))
    depth = str(est.get("depth") or "")
    if depth and depth in by_depth:
        return float(by_depth[depth])
    if "100pct" in by_depth:
        return float(by_depth["100pct"])
    return float(points[-1][1])


def _depth_fraction(est: dict[str, Any]) -> float | None:
    if est.get("mode") == "library" and est.get("library_fraction"):
        return float(est["library_fraction"])
    if est.get("mode") == "depth":
        return _DEPTH_FRACTION.get(str(est.get("depth") or ""))
    return None


def _cpu_sensitive(caller: str | None, table: dict[str, Any]) -> bool:
    names = {str(item) for item in table.get("cpu_sensitive") or []}
    return _canon(caller) in names


def chrom_fraction(chroms: str | None, genome: str | None = None) -> tuple[float | None, str]:
    """Fraction of hg38 covered by ``chroms``. Other genomes are not scaled."""
    text = str(chroms or "").strip()
    if not text:
        return None, ""
    folded = text.lower()
    if folded in {"all", "genome", "whole"}:
        return None, ""
    build = str(genome or "").lower()
    if not build:
        return None, "genome is not confirmed, so the chromosome range was not scaled"
    if build not in {"hg38", "grch38"} and not build.startswith("hg"):
        return None, "this genome has no chromosome length table, so the range was not scaled"
    chosen: list[str] = []
    unknown: list[str] = []
    for part in re.split(r"[\s,;]+", text):
        token = part.strip()
        if not token:
            continue
        if token.isdigit():
            token = "chr" + token
        if not token.lower().startswith("chr"):
            token = "chr" + token
        suffix = token[3:]
        key = "chr" + suffix.upper() if suffix.upper() in {"X", "Y"} else "chr" + suffix
        if key not in _HG38:
            # chrM is absent from the length table used here.
            unknown.append(token)
            continue
        if key not in chosen:
            chosen.append(key)
    if unknown or not chosen:
        return None, "chromosome names do not match hg38, so the range was not scaled"
    frac = sum(_HG38[name] for name in chosen) / _HG38_TOTAL
    if frac >= 0.98:
        return None, ""
    return frac, f"chromosome range is about {frac * 100:.0f}% of the genome"


def launch_context(
    *,
    scheduler: str | None = None,
    container_runtime: str | None = None,
    cpus: int | None = None,
    partition: str | None = None,
    chroms: str | None = None,
    genome: str | None = None,
) -> dict[str, Any]:
    """Fill submission context. Slurm defaults apply only when the scheduler is Slurm."""
    from .config import DEFAULT_SLURM_CPUS

    slurm_cpus = DEFAULT_SLURM_CPUS
    slurm_partition = ""
    if scheduler is None or container_runtime is None or partition is None:
        try:
            from .config import load_config

            cfg = load_config().execution
            scheduler = scheduler if scheduler is not None else cfg.scheduler
            container_runtime = container_runtime if container_runtime is not None else cfg.container_runtime
            slurm_cpus = int(cfg.slurm.cpus or DEFAULT_SLURM_CPUS)
            slurm_partition = str(cfg.slurm.partition or "")
        except Exception:
            if scheduler is None:
                scheduler = "none"
            if container_runtime is None:
                container_runtime = ""
    sched = str(scheduler or "none").strip().lower()
    if sched in {"local_debug", "local", "mcp", "direct"}:
        sched = "none"
    if sched == "slurm":
        if cpus is None:
            cpus = slurm_cpus
        if partition is None:
            partition = slurm_partition
    elif partition is None:
        partition = ""
    return {
        "scheduler": sched,
        "container_runtime": str(container_runtime or "").strip().lower(),
        "cpus": None if cpus is None else int(cpus),
        "partition": str(partition or "").strip(),
        "chroms": chroms,
        "genome": genome,
    }


def _enrich(est: dict[str, Any], caller: str | None, assay: str | None,
            table: dict[str, Any] | None = None) -> dict[str, Any]:
    table = load_step_table() if table is None else table
    out = dict(est)
    curves = _curves(caller or "", assay, table) if caller else {}
    caller_by = {depth: float(row["caller_hours"]) for depth, row in curves.items()}
    motif_by = {
        depth: float(row["motif_hours"])
        for depth, row in curves.items()
        if row.get("motif_hours") is not None
    }
    curve_est = out if out.get("available") else {**out, "mode": "depth", "depth": "100pct"}
    if caller_by:
        out["caller_hours"] = _curve_hours(caller_by, curve_est)
        out["motif_hours"] = _curve_hours(motif_by, curve_est) if motif_by else None
        out["split"] = "history"
        if not out.get("available") and isinstance(out.get("caller_hours"), (int, float)):
            motif_part = float(out["motif_hours"] or 0.0)
            out["available"] = True
            out["hours"] = round(float(out["caller_hours"]) + motif_part, 4)
            out["basis"] = " · ".join(bit for bit in ("calling and motif", caller, assay or "", "100pct records") if bit)
            out["mode"] = "default"
            out["depth"] = "100pct"
    elif out.get("available"):
        out["caller_hours"] = float(out["hours"])
        out["motif_hours"] = None
        out["split"] = "equal"
    else:
        out["caller_hours"] = None
        out["motif_hours"] = None
        out["split"] = "none"
    caller_runs = table.get("caller_runs")
    caller_scaled = (
        _scale_caller(caller_runs, caller, assay, out)
        if isinstance(caller_runs, list) and caller_runs else None
    )
    if caller_scaled:
        out["caller_hours"] = float(caller_scaled["caller_hours"])
        out["motif_hours"] = caller_scaled["motif_hours"]
        out["split"] = "history"
        out["caller_basis"] = caller_scaled["basis"]
        out["motif_basis"] = caller_scaled["motif_basis"]
        out["motif_in_caller"] = bool(caller_scaled.get("motif_in_caller"))
        if isinstance(out.get("caller_hours"), (int, float)):
            motif_part = float(out["motif_hours"] or 0.0)
            out["available"] = True
            out["hours"] = round(float(out["caller_hours"]) + motif_part, 4)
        if (
            out.get("motif_hours") is None
            and not out.get("motif_in_caller")
            and isinstance(caller_runs, list)
        ):
            borrowed = _annotation_from_recorded_motif_jobs(caller_runs, assay, out)
            if borrowed:
                out["motif_hours"] = borrowed["motif_hours"]
                out["motif_basis"] = borrowed["motif_basis"]
                out["motif_time_source"] = "recorded_separate_motif_jobs"
                if isinstance(out.get("caller_hours"), (int, float)):
                    out["hours"] = round(
                        float(out["caller_hours"]) + float(out["motif_hours"]), 4,
                    )
    else:
        out.pop("caller_basis", None)
        out.pop("motif_basis", None)
        out.pop("motif_in_caller", None)
    priors = table.get("evaluate_hours") or {}
    raw_eval = priors.get(_canon(caller)) if caller else None
    frac = _depth_fraction(out)
    if isinstance(raw_eval, (int, float)) and raw_eval > 0:
        scaled = float(raw_eval) * frac if frac is not None else float(raw_eval)
        out["evaluate_hours"] = scaled
        out["evaluate_basis"] = "mean of historical reevaluate" + (
            ", scaled by the library fraction of a full sample" if frac is not None else ", not scaled by library"
        )
    else:
        out["evaluate_hours"] = None
        out["evaluate_basis"] = "no reevaluate records for this method"
    eval_runs = table.get("evaluate_runs")
    eval_scaled = (
        _scale_named(eval_runs, caller, assay, out, noun="TF", use_groups=True)
        if isinstance(eval_runs, list) and eval_runs else None
    )
    if eval_scaled:
        out["evaluate_hours"] = float(eval_scaled["hours"])
        out["evaluate_basis"] = "evaluate " + str(eval_scaled["basis"])
        out["evaluate_time_source"] = (
            "workload_model" if "per group" in str(eval_scaled["basis"]) else "historical_observation"
        )
    elif isinstance(out.get("evaluate_hours"), (int, float)):
        out["evaluate_time_source"] = "workload_model" if frac is not None else "historical_observation"
    else:
        out["evaluate_time_source"] = "unavailable"
    gwas = table.get("gwas_hours")
    out["gwas_hours"] = float(gwas) if isinstance(gwas, (int, float)) and gwas > 0 else None
    for key, noun, use_groups in (
        ("ldsc_runs", "cell types", False),
        ("gchromvar_runs", "replicates", False),
    ):
        stage_runs = table.get(key)
        stage = key.replace("_runs", "")
        scaled = (
            _scale_named(stage_runs, caller, assay, out, noun=noun, use_groups=use_groups)
            if isinstance(stage_runs, list) and stage_runs else None
        )
        if scaled:
            out[f"{stage}_hours"] = float(scaled["hours"])
            out[f"{stage}_basis"] = f"{stage} " + str(scaled["basis"])
        else:
            out.pop(f"{stage}_hours", None)
            out.pop(f"{stage}_basis", None)
    fine_runs = table.get("finemapping_runs")
    fine_scaled = _scale_finemap(fine_runs, out, caller) if isinstance(fine_runs, list) and fine_runs else None
    if fine_scaled:
        out["finemapping_hours"] = float(fine_scaled["hours"])
        out["finemapping_ref_cpus"] = int(fine_scaled["ref_cpus"])
        out["finemapping_basis"] = str(fine_scaled["basis"])
        out["finemapping_time_source"] = "workload_model"
    else:
        fine = table.get("finemapping_hours")
        if isinstance(fine, (int, float)) and fine > 0:
            out["finemapping_hours"] = float(fine)
            out["finemapping_time_source"] = "historical_observation"
        else:
            out["finemapping_hours"] = None
            out["finemapping_time_source"] = "unavailable"
        fine_cpus = table.get("finemapping_ref_cpus")
        out["finemapping_ref_cpus"] = int(fine_cpus) if isinstance(fine_cpus, int) and fine_cpus > 0 else None
        out["finemapping_basis"] = str(
            table.get("finemapping_basis")
            or "no matching finemapping history for this caller"
        )
    mpbs_runs = table.get("mpbs_runs")
    mpbs_scaled = (
        _scale_mpbs(mpbs_runs, caller, assay, out)
        if isinstance(mpbs_runs, list) and mpbs_runs else None
    )
    if mpbs_scaled:
        out["mpbs_hours"] = float(mpbs_scaled["hours"])
        out["mpbs_basis"] = str(mpbs_scaled["basis"])
        out["mpbs_size_scaled"] = bool(mpbs_scaled["size_scaled"])
        out["mpbs_time_source"] = "workload_model" if mpbs_scaled["size_scaled"] else "historical_observation"
    else:
        out["mpbs_size_scaled"] = False
        recorded_mpbs = (table.get("mpbs_hours") or {}).get(_canon(caller)) if caller else None
        if isinstance(recorded_mpbs, (int, float)) and float(recorded_mpbs) > 0:
            out["mpbs_hours"] = float(recorded_mpbs)
            source = str((table.get("mpbs_source") or {}).get(_canon(caller)) or "")
            out["mpbs_basis"] = _MPBS_SOURCE_NOTE.get(source, "recorded mpbs wall for this method")
            out["mpbs_time_source"] = "historical_observation"
        else:
            out["mpbs_hours"] = None
            out["mpbs_time_source"] = "unavailable"
            out["mpbs_basis"] = "no mpbs records for this method and assay"
    n_lib = _positive(out.get("n_libraries"))
    if n_lib and n_lib != 1:
        extra = f"this run has {int(n_lib)} cell-type libraries; each is one historical whole-sample library, summed"
        for key in ("caller_hours", "motif_hours", "evaluate_hours", "mpbs_hours"):
            if isinstance(out.get(key), (int, float)):
                out[key] = float(out[key]) * n_lib
        if isinstance(out.get("caller_hours"), (int, float)):
            out["hours"] = round(float(out["caller_hours"]) + float(out.get("motif_hours") or 0.0), 4)
        for key in ("caller_basis", "motif_basis", "evaluate_basis", "mpbs_basis"):
            if out.get(key):
                out[key] = str(out[key]) + "。" + extra
    out["cpu_sensitive"] = _cpu_sensitive(caller, table)
    out["ref_cpus"] = int(table.get("ref_cpus") or 4)
    out["non_hygon_factor"] = float(table.get("non_hygon_factor") or 1.49)
    out["reference_partition"] = str(table.get("reference_partition") or "").strip()
    skip = table.get("partition_correction_skip") or []
    out["partition_correction_skip"] = (
        [str(item).strip() for item in skip if str(item).strip()]
        if isinstance(skip, list) else []
    )
    return out


def attach_history(
    est: dict[str, Any],
    caller: str | None,
    assay: str | None = None,
    table: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add per-stage hours from previous runs. Leaves ``hours`` unchanged."""
    if est.get("split"):
        return est
    out = _enrich(est, caller, assay, table)
    published_caller = out.get("caller_hours")
    out["published_reference_hours"] = (
        float(published_caller) if isinstance(published_caller, (int, float)) else None
    )
    eng = est.get("resource_engine_caller_hours")
    from .resource_engine.predict import engine_mode

    if isinstance(eng, (int, float)) and engine_mode() in {"on", "fitted"}:
        meta = est.get("resource_engine_meta") if isinstance(est.get("resource_engine_meta"), dict) else {}
        out["caller_hours"] = float(eng)
        motif_part = float(out.get("motif_hours") or 0.0)
        out["hours"] = round(float(eng) + motif_part, 4)
        out["caller_basis"] = "fitted caller wall"
        out["engine_wall"] = True
        out["caller_time_source"] = "fitted_curve"
        out["caller_model_id"] = meta.get("model_id")
        out["caller_input_scale"] = meta.get("input_scale") or est.get("input_scale")
        out["caller_input_unit"] = meta.get("input_unit")
        out["caller_fit_status"] = meta.get("prediction_status")
        local = meta.get("local_calibration") if isinstance(meta.get("local_calibration"), dict) else {}
        out["local_calibration_status"] = local.get("status")
        out["benchmark_model_prediction"] = meta.get("benchmark_model_prediction")
    else:
        motif_part = out.get("motif_hours")
        out["caller_hours"] = None
        out["engine_wall"] = False
        out["caller_time_source"] = "unavailable"
        out["caller_basis"] = "no fitted caller model; published reference is not the prediction"
        out["hours"] = round(float(motif_part), 4) if isinstance(motif_part, (int, float)) else None
        if out["hours"] is None:
            out["available"] = False
    _apply_motif_panel(out, caller)
    return out


def _apply_motif_panel(out: dict[str, Any], caller: str | None) -> None:
    """Scale a whole-panel wall down to the motifs this run actually scans."""
    basis = f"{out.get('caller_basis') or ''} {out.get('motif_basis') or ''}"
    if "per group" in basis or "per TF" in basis:
        return
    factor, note = motif_wall_factor(caller, out.get("n_groups"), out.get("cell_line"))
    if note:
        out["motif_scale_note"] = note
    if abs(factor - 1.0) < 1e-9:
        return
    separate = out.get("motif_hours") is not None and not out.get("motif_in_caller")
    if out.get("engine_wall") or not separate:
        if isinstance(out.get("caller_hours"), (int, float)):
            out["caller_hours"] = float(out["caller_hours"]) * factor
        if out.get("engine_wall") and isinstance(out.get("motif_hours"), (int, float)):
            out["motif_hours"] = float(out["motif_hours"]) * factor
    else:
        out["motif_hours"] = float(out["motif_hours"]) * factor
    if isinstance(out.get("caller_hours"), (int, float)):
        out["hours"] = round(float(out["caller_hours"]) + float(out.get("motif_hours") or 0.0), 4)
    if out.get("caller_basis"):
        out["caller_basis"] = f"{out['caller_basis']}. {note}"
    out["motif_scale"] = factor


def apply_launch(est: dict[str, Any], launch: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    out = dict(est)
    notes: list[str] = []
    ref = int(out.get("ref_cpus") or 4)
    cpus = int(launch.get("cpus") or ref)
    if out.get("cpu_sensitive") and cpus > 0 and cpus != ref:
        factor = ref / cpus
        changed = False
        for key in ("caller_hours", "motif_hours"):
            # A fitted caller wall already prices this library. Do not rescale it
            # with the historical core-count coefficient.
            if key == "caller_hours" and out.get("engine_wall"):
                continue
            if isinstance(out.get(key), (int, float)):
                out[key] = float(out[key]) * factor
                changed = True
        if (
            isinstance(out.get("hours"), (int, float))
            and out.get("split") == "equal"
            and not out.get("engine_wall")
        ):
            out["hours"] = float(out["hours"]) * factor
            changed = True
        if changed:
            notes.append(f"scaled from the historical {ref} cores to {cpus} cores")
    fine_ref = out.get("finemapping_ref_cpus")
    if (
        isinstance(fine_ref, int)
        and fine_ref > 0
        and cpus > 0
        and cpus != fine_ref
        and isinstance(out.get("finemapping_hours"), (int, float))
    ):
        out["finemapping_hours"] = float(out["finemapping_hours"]) * (fine_ref / cpus)
        notes.append(f"finemapping records used {fine_ref} cores; scaled to {cpus} cores")
    partition = str(launch.get("partition") or "").strip()
    factor_nh = float(out.get("non_hygon_factor") or 1.49)
    reference = str(out.get("reference_partition") or "").strip().lower()
    skip_tokens = [reference] if reference else []
    skip_tokens.extend(
        str(item).strip().lower()
        for item in (out.get("partition_correction_skip") or [])
        if str(item).strip()
    )
    sched_now = str(launch.get("scheduler") or "none").strip().lower()
    if sched_now in {"none", "local_debug", "local", "mcp", "direct"}:
        sched_now = "none"
    folded = partition.lower()
    # Measured hours stay as recorded unless a reference partition is configured
    # and this Slurm partition is outside that reference and the skip list.
    if (
        sched_now == "slurm"
        and reference
        and partition
        and factor_nh > 0
        and not any(token and token in folded for token in skip_tokens)
    ):
        changed = False
        for key in ("caller_hours", "motif_hours"):
            if key == "caller_hours" and out.get("engine_wall"):
                continue
            if isinstance(out.get(key), (int, float)):
                out[key] = float(out[key]) / factor_nh
                changed = True
        if isinstance(out.get("hours"), (int, float)) and out.get("split") == "equal" and not out.get("engine_wall"):
            out["hours"] = float(out["hours"]) / factor_nh
            changed = True
        if changed:
            notes.append(f"partition {partition} converted from the historical reference partition {reference}")
    frac, chrom_note = chrom_fraction(launch.get("chroms"), launch.get("genome"))
    if chrom_note and frac is None:
        notes.append(chrom_note)
    if frac is not None:
        chrom_keys = ["caller_hours", "motif_hours", "evaluate_hours"]
        if not out.get("mpbs_size_scaled"):
            chrom_keys.append("mpbs_hours")
        # A fitted wall prices the counted library on the published curve.
        # A named chromosome subset still multiplies that wall. Motif count
        # is applied earlier by ``_apply_motif_panel``.
        for key in chrom_keys:
            if isinstance(out.get(key), (int, float)):
                out[key] = float(out[key]) * frac
        if (
            isinstance(out.get("hours"), (int, float))
            and out.get("split") == "equal"
            and not out.get("engine_wall")
        ):
            out["hours"] = float(out["hours"]) * frac
        notes.append(f"chromosome range is about {frac * 100:.0f}% of the genome")
    sched = str(launch.get("scheduler") or "none").strip().lower()
    if sched in {"none", "local_debug", "local", "mcp", "direct"}:
        sched = "none"
    if sched == "none":
        notes.append("runs directly, no queue; the time still comes from cluster history")
    else:
        notes.append("submitted through Slurm; queue time excluded")
    runtime = str(launch.get("container_runtime") or "")
    if runtime == "docker":
        notes.append("history is Apptainer jobs; Docker has no separate timing")
    elif runtime == "apptainer":
        notes.append("runtime is Apptainer, matching the history")
    else:
        notes.append("no container runtime selected")
    if out.get("engine_wall") and isinstance(out.get("caller_hours"), (int, float)):
        motif = out.get("motif_hours")
        motif_hours = float(motif) if isinstance(motif, (int, float)) else 0.0
        out["hours"] = round(float(out["caller_hours"]) + motif_hours, 4)
    return out, notes


def _hours_label(hours: float | None) -> str:
    if hours is None:
        return "no recorded time"
    if hours == 0:
        return "not added"
    return f"about {format_duration(hours)}"


def _lookup_observed(observed: dict[str, float] | None, sid: str, name: str) -> float | None:
    if not observed:
        return None
    for key in (sid, name, sid.lower(), name.lower()):
        value = observed.get(key)
        if isinstance(value, (int, float)) and float(value) > 0:
            return float(value)
    return None


def _pace_from_done(
    rows: list[dict[str, Any]],
    *,
    fill: float | None,
    elapsed_hours: float | None,
) -> tuple[float, str]:
    """Scale later steps by the ratio of time already spent to the historical prior.

    The ratio is pulled toward 1 by how much of the historical total those
    finished parts cover, so one short early step cannot wipe out the rest.
    """
    observed = 0.0
    covered = 0.0
    total_prior = 0.0
    pct = 0.0 if fill is None else max(0.0, min(100.0, float(fill)))
    for row in rows:
        hours = row.get("hours")
        if isinstance(hours, (int, float)) and float(hours) > 0:
            total_prior += float(hours)
        if row.get("state") == "done":
            seen = row.get("observed_hours")
            if (
                isinstance(hours, (int, float)) and float(hours) > 0
                and isinstance(seen, (int, float)) and float(seen) > 0
            ):
                observed += float(seen)
                covered += float(hours)
        elif (
            row.get("state") == "running"
            and isinstance(hours, (int, float)) and float(hours) > 0
            and elapsed_hours is not None and elapsed_hours > 0
            and pct >= 5
        ):
            observed += float(elapsed_hours)
            covered += float(hours) * pct / 100.0
    if covered <= 0 or total_prior <= 0 or observed <= 0:
        return 1.0, ""
    raw = observed / covered
    weight = min(1.0, covered / total_prior)
    pace = 1.0 + (raw - 1.0) * weight
    if abs(pace - 1.0) < 0.02:
        return 1.0, ""
    note = (
        f"finished work took {raw:.2f}x the historical time, "
        f"covering about {weight * 100:.0f}% of the historical total; later steps use {pace:.2f}x"
    )
    return pace, note


def _step_provenance(sid: str, est: dict[str, Any]) -> dict[str, Any]:
    """Separate time and memory labels for one planned step."""
    if sid == "motif" and est.get("motif_work") == "motif_import":
        return {
            "time_estimation_source": "planning_prior",
            "memory_estimation_source": "unavailable",
            "time_estimation_method": "motif_import",
            "memory_estimation_method": "",
            "estimation_model_id": None,
            "estimation_input_scale": est.get("n_groups"),
            "estimation_input_unit": "groups",
            "estimation_confidence": "prior",
            "estimation_fallback_reason": None,
            "published_reference_hours": 0.0,
            "estimated_memory_gb": None,
        }
    if sid not in _DOWNSTREAM:
        source = str(est.get("caller_time_source") or "unavailable")
        meta = est.get("resource_engine_meta") if isinstance(est.get("resource_engine_meta"), dict) else {}
        memory_source = "fitted_curve" if isinstance(est.get("resource_engine_peak_mem_gb"), (int, float)) else "unavailable"
        status = str(est.get("caller_fit_status") or meta.get("prediction_status") or "")
        return {
            "time_estimation_source": source,
            "memory_estimation_source": memory_source,
            "time_estimation_method": "caller_curve" if source == "fitted_curve" else "",
            "memory_estimation_method": "caller_curve" if memory_source == "fitted_curve" else "",
            "estimation_model_id": est.get("caller_model_id") or meta.get("model_id"),
            "estimation_input_scale": est.get("caller_input_scale") if est.get("caller_input_scale") is not None else meta.get("input_scale"),
            "estimation_input_unit": est.get("caller_input_unit") or meta.get("input_unit"),
            "estimation_confidence": "extrapolated" if status == "extrapolated" else ("in_range" if source == "fitted_curve" else "unavailable"),
            "estimation_fallback_reason": None if source == "fitted_curve" else "no_fitted_caller_model",
            "published_reference_hours": est.get("published_reference_hours"),
            "estimated_memory_gb": est.get("resource_engine_peak_mem_gb"),
            "local_calibration_status": est.get("local_calibration_status"),
            "memory_local_calibration_status": est.get("memory_local_calibration_status"),
            "benchmark_model_prediction": est.get("benchmark_model_prediction"),
            "benchmark_memory_prediction": est.get("benchmark_memory_prediction"),
        }
    if sid in _GWAS and not isinstance(est.get(f"{sid}_hours"), (int, float)) and isinstance(est.get("gwas_hours"), (int, float)):
        return {
            "time_estimation_source": "historical_observation",
            "memory_estimation_source": "unavailable",
            "time_estimation_method": "joint_gwas_reference",
            "memory_estimation_method": "",
            "estimation_model_id": None,
            "estimation_input_scale": None,
            "estimation_input_unit": "",
            "estimation_confidence": "joint",
            "estimation_fallback_reason": "combined_reference_not_split",
            "published_reference_hours": None,
            "estimated_memory_gb": None,
            "joint_hours": float(est["gwas_hours"]),
        }
    key = {
        "mpbs_peak": "mpbs",
    }.get(sid, sid)
    source = str(est.get(f"{key}_time_source") or "")
    if source not in {"historical_observation", "workload_model", "planning_prior", "unavailable"}:
        if isinstance(est.get(f"{key}_hours"), (int, float)) or (
            sid in _GWAS and isinstance(est.get("gwas_hours"), (int, float))
        ):
            source = "historical_observation"
        else:
            source = "unavailable"
    scale = est.get("n_groups") if sid in {"motif", "evaluate", "mpbs_peak"} else est.get("n_loci")
    return {
        "time_estimation_source": source,
        "memory_estimation_source": "unavailable",
        "time_estimation_method": source,
        "memory_estimation_method": "",
        "estimation_model_id": None,
        "estimation_input_scale": scale,
        "estimation_input_unit": "groups" if sid in {"motif", "evaluate", "mpbs_peak"} else "loci",
        "estimation_confidence": source,
        "estimation_fallback_reason": None if source != "unavailable" else f"no_matching_{key}_history",
        "published_reference_hours": None,
        "estimated_memory_gb": None,
    }


def allocate_steps(
    plan: list[tuple[str, str]],
    est: dict[str, Any],
    *,
    index: int | None = None,
    fill: float | None = None,
    elapsed_hours: float | None = None,
    observed_hours: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Give each plan step a prior and a remaining time at the current position.

    Historical hours are the baseline. Time already spent in this run — finished
    steps, and the finished fraction of the live step — corrects what is left.
    """
    caller_steps = [
        (i, sid, name) for i, (sid, name) in enumerate(plan)
        if sid not in _DOWNSTREAM and sid not in _PREP_IDS
    ]
    motif_separate = est.get("split") == "history" and est.get("motif_hours") is not None
    caller_hours = est.get("caller_hours")
    each = None
    if est.get("split") != "history" and isinstance(est.get("hours"), (int, float)):
        # One caller record splits across the caller steps only. Motif is not a fifth slice.
        core_n = len(caller_steps)
        each = float(est["hours"]) / core_n if core_n else None
    elif isinstance(caller_hours, (int, float)) and caller_steps:
        each = float(caller_hours) / len(caller_steps)

    rows: list[dict[str, Any]] = []
    for i, (sid, name) in enumerate(plan):
        hours: float | None
        note = ""
        if sid in _PREP_IDS:
            from .request_plan import preparation_step_hours

            scale = est.get("n_fragments")
            if not isinstance(scale, (int, float)):
                scale = est.get("n_reads")
            hours, note = preparation_step_hours(
                sid,
                float(scale) if isinstance(scale, (int, float)) else None,
                mode=str(est.get("scatac_mode") or est.get("aggregation_mode") or ""),
                cell_line=str(est.get("cell_line") or ""),
            )
            if hours is None:
                note = "preparation is estimated from its own records, not from the caller wall"
        elif sid not in _DOWNSTREAM:
            hours = each
            note = str(est.get("caller_basis") or "")
            if est.get("split") == "history" and each is not None and len(caller_steps) > 1:
                extra = "history has only the whole caller wall clock, split evenly across these sub-steps"
                note = f"{note}。{extra}" if note else extra
        elif sid == "motif":
            if motif_separate:
                hours = float(est["motif_hours"])
                note = str(est.get("motif_basis") or "historical motif parallel wall clock (time 3)")
            elif est.get("motif_work") == "motif_import":
                hours = 0.0
                note = (
                    "the caller already scored the motifs; "
                    "this step only organizes those labels into the annotation table"
                )
            elif est.get("split") != "history" and each is not None:
                hours = 0.0
                note = "calling counts only the historical segments that were split out; motif is not taken from this segment and is not added again"
            elif est.get("split") == "history" and est.get("motif_in_caller") is False:
                hours = None
                asked = _positive(est.get("n_groups"))
                scope = f" This run annotates {int(asked)} TFs." if asked else ""
                note = (
                    "Motif annotation runs after calling and scans the footprints."
                    f"{scope} This history has no separate annotation wall, "
                    "so the signed total does not add one."
                )
            elif est.get("split") == "history":
                hours = 0.0
                note = "historical time is already inside the caller step and is not added again"
            else:
                hours = None
                note = "no caller time, so Motif annotation cannot be estimated"
        elif sid == "evaluate":
            hours = est.get("evaluate_hours")
            note = str(est.get("evaluate_basis") or "")
        elif sid == "mpbs_peak":
            raw_mpbs = est.get("mpbs_hours")
            if isinstance(raw_mpbs, (int, float)):
                hours = float(raw_mpbs)
                note = str(est.get("mpbs_basis") or "matching mpbs history")
            else:
                hours = None
                note = str(est.get("mpbs_basis") or "no matching mpbs history")
        elif sid == "finemapping":
            raw_fine = est.get("finemapping_hours")
            hours = float(raw_fine) if isinstance(raw_fine, (int, float)) else None
            note = str(est.get("finemapping_basis") or "no matching finemapping history")
        elif sid in _GWAS:
            own = est.get(f"{sid}_hours")
            if isinstance(own, (int, float)):
                hours = float(own)
                note = str(est.get(f"{sid}_basis") or "")
            else:
                raw = est.get("gwas_hours")
                hours = None
                if isinstance(raw, (int, float)):
                    note = (
                        f"LDSC and g-chromVAR share one {float(raw):g} h reference; "
                        "it is not split into an independent time for this step"
                    )
                else:
                    note = "no LDSC / g-chromVAR reference time"
        else:
            hours = None
            note = ""

        if index is None:
            state = "pending"
        elif i < index:
            state = "done"
        elif i == index:
            state = "running"
        else:
            state = "pending"
        seen = None if state == "running" else _lookup_observed(observed_hours, sid, name)
        display = name
        if sid == "motif" and est.get("motif_work") == "motif_import":
            display = "Motif import"
            lead = "organize the motif labels the call already produced"
            note = f"{lead}. {note}" if note else lead
        elif sid == "motif":
            display = "Motif annotation"
        row = {
            "id": sid,
            "name": display,
            "hours": None if hours is None else round(float(hours), 4),
            "state": state,
            "note": note,
            "observed_hours": None if seen is None else round(seen, 4),
        }
        row.update(_step_provenance(sid, est))
        rows.append(row)

    pace, pace_note = (1.0, "")
    if index is not None:
        pace, pace_note = _pace_from_done(rows, fill=fill, elapsed_hours=elapsed_hours)
    pct = 0.0 if fill is None else max(0.0, min(100.0, float(fill)))
    for row in rows:
        hours = row.get("hours")
        state = row.get("state")
        if index is None:
            remaining = hours
        elif state == "done":
            remaining = 0.0 if hours is not None else None
        elif state == "running":
            if elapsed_hours is not None and elapsed_hours > 0 and pct >= 5:
                remaining = elapsed_hours * (100.0 - pct) / pct
                extra = "using the pace of the finished part of this step"
                row["note"] = f"{row['note']}；{extra}" if row.get("note") else extra
            elif isinstance(hours, (int, float)):
                remaining = float(hours) * (1.0 - pct / 100.0) * pace
            else:
                remaining = None
        elif isinstance(hours, (int, float)):
            remaining = 0.0 if float(hours) == 0 else float(hours) * pace
        else:
            remaining = None
        row["remaining_hours"] = None if remaining is None else round(float(remaining), 4)
        if state == "done":
            row["pct"] = 100.0
        elif state == "running":
            row["pct"] = round(pct, 2)
        else:
            row["pct"] = 0.0
        if pace_note:
            row["pace_note"] = pace_note
    return rows


def _sum_hours(rows: list[dict[str, Any]], key: str, *, states: set[str] | None = None) -> float | None:
    total = 0.0
    seen = False
    for row in rows:
        if states is not None and row.get("state") not in states:
            continue
        value = row.get(key)
        if isinstance(value, (int, float)):
            total += float(value)
            seen = True
    return round(total, 4) if seen else None


def progress_lines(rows: list[dict[str, Any]]) -> list[str]:
    """One line per step, then the total remaining time."""
    if not rows:
        return []
    bits: list[str] = []
    for row in rows:
        name = str(row.get("name") or row.get("id") or "")
        state = row.get("state")
        if state == "done":
            seen = row.get("observed_hours")
            if isinstance(seen, (int, float)) and float(seen) > 0:
                bits.append(f"{name} done, took {format_duration(float(seen))}")
            else:
                bits.append(f"{name} done")
            continue
        remaining = row.get("remaining_hours")
        pct = row.get("pct")
        progress = f"{float(pct):.0f}% · " if isinstance(pct, (int, float)) else ""
        if remaining is None:
            bits.append(f"{name} {progress}no remaining estimate")
        elif state == "running":
            bits.append(f"{name} {progress}about {format_duration(float(remaining))} left")
        elif float(remaining) == 0:
            bits.append(f"{name} {progress}not added")
        else:
            bits.append(f"{name} {progress}about {format_duration(float(remaining))} left")
    lines = ["Steps: " + "; ".join(bits)]
    pace_note = next((str(row.get("pace_note")) for row in rows if row.get("pace_note")), "")
    if pace_note:
        lines.append(pace_note)
    total = _sum_hours(rows, "remaining_hours")
    if total is None:
        lines.append("Time left: recorded steps have no duration yet")
    else:
        lines.append(f"about {format_duration(total)} left in total")
    missing = [str(row.get("name") or row.get("id")) for row in rows if row.get("hours") is None]
    if missing:
        lines.append("Not in the total: " + ", ".join(missing))
    return lines


def decision_text(
    rows: list[dict[str, Any]],
    *,
    basis: str,
    notes: list[str],
) -> str:
    lines = ["Step time estimates (for deciding whether and which steps to run)"]
    if basis:
        lines.append(basis)
    for row in rows:
        lines.append(f"  {row.get('name') or row.get('id')}  {_hours_label(row.get('hours'))}")
        if row.get("note"):
            lines.append(f"    {row['note']}")
    total = _sum_hours(rows, "hours")
    lines.append("Total " + (_hours_label(total) if total is not None else "no recorded time"))
    missing = [str(row.get("name") or row.get("id")) for row in rows if row.get("hours") is None]
    if missing:
        lines.append("Not in the total: " + ", ".join(missing))
    if notes:
        lines.append("；".join(notes))
    return "\n".join(lines)


def _deaminase(assay: str | None) -> bool:
    key = str(assay or "").lower().replace("_", "").replace("-", "")
    return "deaminase" in key or "foodie" in key


def _download_bytes(
    tool: str,
    assay: str | None,
    table: dict[str, Any] | None,
) -> int | None:
    if tool in {"fetch_benchmark_data", "search_then_download"} and _deaminase(assay):
        return _FOODIE_BYTES
    custom = (table or {}).get("download_bytes") or {}
    if tool in custom:
        return int(custom[tool])
    return _DOWNLOAD_BYTES.get(tool)


def _current_executor_id() -> str:
    try:
        from .config import load_config
        from .executor import remote_executor_id

        cfg = load_config().execution
        if str(cfg.mode or "") == "ssh":
            return remote_executor_id(cfg)
        return "local"
    except Exception:
        return ""


def _label_transfer_row(row: dict[str, Any], executor_id: str) -> None:
    """Mark a setup or download row. A live probe is not a caller measurement."""
    rate = row.get("mb_per_s")
    tool = str(row.get("tool") or row.get("id") or "")
    note = str(row.get("note") or "")
    if row.get("blocked") or row.get("state") == "blocked":
        source = "unavailable"
        method = "transfer_routes_failed"
        reason = "no_valid_transfer_rate"
    elif row.get("reused"):
        source = "unavailable"
        method = "existing_file"
        reason = "file_already_present"
    elif isinstance(rate, (int, float)) and float(rate) > 0:
        source = "current_speed_measurement"
        method = "bytes_per_second"
        reason = None
    elif "apptainer pull" in note and "started" in note:
        source = "planning_prior"
        method = "image_start_without_throughput"
        reason = "image_pull_started_without_throughput"
    elif tool in _DOWNLOAD_BYTES or row.get("bytes") or "pull_container" in tool:
        source = "planning_prior"
        method = "default_transfer_rate"
        reason = "probe_unavailable"
    else:
        source = "planning_prior"
        method = "short_task_prior"
        reason = "no_historical_duration"
    row["time_estimation_source"] = source
    row["memory_estimation_source"] = "unavailable"
    row["time_estimation_method"] = method
    row["memory_estimation_method"] = ""
    row["estimation_model_id"] = None
    row["estimation_input_scale"] = row.get("bytes")
    row["estimation_input_unit"] = "bytes" if row.get("bytes") else ""
    row["estimation_executor_id"] = executor_id or row.get("estimation_executor_id") or ""
    row["estimation_environment"] = row.get("route") or ""
    row["estimation_confidence"] = "measured" if source == "current_speed_measurement" else "prior"
    row["estimation_fallback_reason"] = reason
    if source == "current_speed_measurement" and not row.get("probed_at"):
        row["probed_at"] = datetime.now(timezone.utc).isoformat()
        row["probe_ttl_s"] = _PROBE_TTL_S


def transfer_probe_current(row: dict[str, Any], executor_id: str, *, now: datetime | None = None) -> bool:
    """A saved probe is reusable only for the same executor and within its TTL."""
    recorded = str(row.get("estimation_executor_id") or row.get("executor_id") or "")
    if recorded and executor_id and recorded != executor_id:
        return False
    if str(row.get("time_estimation_source") or "") != "current_speed_measurement":
        return True
    stamped = str(row.get("probed_at") or "")
    if not stamped:
        return False
    try:
        measured = datetime.fromisoformat(stamped)
    except ValueError:
        return False
    if measured.tzinfo is None:
        measured = measured.replace(tzinfo=timezone.utc)
    clock = now or datetime.now(timezone.utc)
    ttl = row.get("probe_ttl_s")
    limit = float(ttl) if isinstance(ttl, (int, float)) and float(ttl) > 0 else float(_PROBE_TTL_S)
    return (clock - measured).total_seconds() <= limit


def transfer_rate(table: dict[str, Any] | None = None) -> tuple[float, str]:
    """MB/s and the note. An explicit table wins; otherwise the stored probe."""
    src = table if table is not None else load_step_table()
    raw = src.get("transfer_mb_per_s") if isinstance(src, dict) else None
    if isinstance(raw, (int, float)) and float(raw) > 0:
        return float(raw), str(src.get("transfer_basis") or "")
    return _TRANSFER_MB_PER_S, ""


def download_url(tool: str, assay: str | None = None) -> str | None:
    """The file a short probe should touch for this download step."""
    if tool in {"fetch_benchmark_data", "search_then_download"} and _deaminase(assay):
        return _PUBLIC_ZENODO
    return _DOWNLOAD_URLS.get(tool)


def curl_probe_command(url: str) -> str:
    from .net_proxy import system_proxy_shell

    end = _PROBE_BYTES - 1
    return system_proxy_shell() + (
        "curl -L --fail --silent --show-error "
        f"--range 0-{end} -o /dev/null --max-time 20 "
        "-w 'bytes=%{size_download} time=%{time_total} speed=%{speed_download}' "
        "-A yeti-mcp-demo "
        + shlex.quote(url)
    )


def parse_probe_output(text: str) -> dict[str, Any]:
    """Read curl's -w line. A login page is not a speed."""
    match = _CURL_STAT.search(text or "")
    if not match:
        return {"ok": False, "mb_per_s": None, "note": "the short probe returned no speed"}
    nbytes = float(match.group(1))
    seconds = float(match.group(2))
    speed = float(match.group(3))
    if nbytes < _PROBE_MIN_BYTES or seconds <= 0 or speed <= 0:
        return {
            "ok": False,
            "mb_per_s": None,
            "bytes": nbytes,
            "seconds": seconds,
            "note": "the short probe did not receive a file body",
        }
    return {
        "ok": True,
        "mb_per_s": speed / 1_000_000,
        "bytes": nbytes,
        "seconds": seconds,
        "note": "",
    }


def _local_probe_runner(command: str, timeout: int = 25) -> str:
    try:
        proc = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return f"{proc.stdout}\n{proc.stderr}"


def _execution_probe_runner(timeout: int = 25):
    """Curl on the host that will actually download. Local curl if that host is this one."""
    try:
        from .config import load_config
        from .executor import Executor

        cfg = load_config()
        if getattr(cfg.execution, "mode", "") != "ssh":
            return lambda command: _local_probe_runner(command, timeout=timeout)
        ex = Executor(cfg.execution)

        def run(command: str) -> str:
            res = ex.run(command, timeout=timeout, effect=False)
            return f"{res.stdout}\n{res.stderr}"
        return run
    except Exception:
        return lambda command: _local_probe_runner(command, timeout=timeout)


def _host(url: str) -> str:
    return urlparse(url).netloc or url


def curl_reach_command(url: str) -> str:
    """Ask only for an HTTP status. This does not download an image or archive."""
    from .net_proxy import system_proxy_shell

    return system_proxy_shell() + (
        "curl -sS -o /dev/null --connect-timeout 8 --max-time 15 "
        "-A yeti-mcp-demo -w 'http=%{http_code} time=%{time_total}' "
        + shlex.quote(url)
    )


def _connect_failure(text: str) -> bool:
    lowered = (text or "").lower()
    return any(
        token in lowered
        for token in (
            "no route to host",
            "connection refused",
            "network is unreachable",
            "failed to connect",
            "could not resolve",
            "timed out",
            "timeout",
            "connection reset",
        )
    )


_HTTP_STAT = re.compile(r"http=(\d+)\s+time=(\d+(?:\.\d+)?)")


def parse_reach_output(text: str) -> dict[str, Any]:
    """A registry that answers is reachable. A timeout is not a download."""
    match = _HTTP_STAT.search(text or "")
    if match is None:
        return {
            "ok": False,
            "connect": _connect_failure(text),
            "note": "unreachable" if _connect_failure(text) else "the short probe returned no status",
        }
    code = int(match.group(1))
    if code == 0 or _connect_failure(text):
        return {"ok": False, "connect": True, "http": code, "note": "unreachable"}
    if 200 <= code < 500:
        return {"ok": True, "connect": False, "http": code, "note": ""}
    return {"ok": False, "connect": False, "http": code, "note": f"HTTP {code}"}


def _image_probe_urls() -> list[tuple[str, str]]:
    """Direct Docker Hub, then a configured mirror, then the built-in mirror."""
    urls = [("https://registry-1.docker.io/v2/", "docker.io")]
    mirrors: list[str] = []
    try:
        from .config import load_config
        from .docker_mirror import FALLBACK_MIRROR, normalize_mirror_host

        configured = normalize_mirror_host(
            getattr(load_config().execution, "docker_registry_mirror", "") or ""
        )
        if configured:
            mirrors.append(configured)
        if FALLBACK_MIRROR not in mirrors:
            mirrors.append(FALLBACK_MIRROR)
    except Exception:
        mirrors = ["docker.1ms.run"]
    for host in mirrors:
        urls.append((f"https://{host}/v2/", host))
    return urls


def _probe_image_spec(image_key: str | None) -> tuple[str, str, str]:
    """One locked image for the plan-time pull test. Returns key, repo, digest.

    An empty or unknown name is not replaced with another image.
    """
    loaded = _image_lock()
    images = loaded.get("images") if isinstance(loaded.get("images"), dict) else {}
    key = str(image_key or "")
    if key not in images:
        key = next((str(name) for name in images if str(name).lower() == key.lower()), "")
    spec = images.get(key) if key and isinstance(images.get(key), dict) else {}
    repo = str(spec.get("repository") or "").removeprefix("docker.io/").strip("/")
    digest = str(spec.get("image_digest") or spec.get("index_digest") or "")
    return key, repo, digest


def _locked_image_key(name: str) -> str:
    key, repo, digest = _probe_image_spec(name)
    return key if repo and digest else ""


def _containers_dir() -> str:
    try:
        from .config import load_config

        return str(load_config().execution.containers_dir or "").strip()
    except Exception:
        return ""


def _present_sif_keys(keys: list[str], run) -> set[str]:
    """Keys whose SIF is already on the host the pull probe would use."""
    root = _containers_dir()
    if not root or not keys:
        return set()
    loaded = _image_lock().get("images")
    images = loaded if isinstance(loaded, dict) else {}
    pairs: list[tuple[str, str]] = []
    for key in keys:
        spec = images.get(key) if isinstance(images.get(key), dict) else {}
        sif = str(spec.get("sif") or f"{key}.sif")
        pairs.append((key, str(Path(root) / sif)))
    found = _present_from_pairs(pairs, run, runtime="apptainer")
    return {key for key, present in found.items() if present}


def _resolved_image_path(cfg: Any, row: dict[str, Any]) -> str:
    """SIF path the pull would write. A bare filename joins ``containers_dir``."""
    image = str(row.get("image") or "").strip()
    runtime = str(getattr(getattr(cfg, "execution", None), "container_runtime", "") or "")
    root = str(getattr(getattr(cfg, "execution", None), "containers_dir", "") or "").strip().rstrip("/")
    if image and "/" not in image and root and runtime == "apptainer":
        return f"{root}/{image}"
    return image


def _plan_image_key(row: dict[str, Any]) -> str:
    key = _locked_image_key(str(row.get("image_key") or ""))
    if key:
        return key
    stem = Path(str(row.get("image") or "")).name
    if stem.endswith(".sif"):
        stem = stem[: -len(".sif")]
    return _locked_image_key(stem)


def probe_plan_images(
    cfg: Any,
    rows: list[dict[str, Any]],
    runner=None,
) -> dict[str, bool]:
    """Lock key → whether that image is already on the execution host.

    An empty map means the host was not checked. A missing file is ``False``,
    not an omitted key.
    """
    runtime = str(getattr(getattr(cfg, "execution", None), "container_runtime", "") or "")
    if runtime not in {"apptainer", "docker"}:
        return {}
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _plan_image_key(row)
        path = _resolved_image_path(cfg, row)
        if not key or not path or key in seen:
            continue
        seen.add(key)
        pairs.append((key, path))
    if not pairs:
        return {}
    run = runner or _execution_probe_runner()
    return _present_from_pairs(pairs, run, runtime=runtime)


def _present_from_pairs(
    pairs: list[tuple[str, str]],
    run,
    *,
    runtime: str,
) -> dict[str, bool]:
    if runtime == "docker":
        script = "; ".join(
            f"if docker image inspect {shlex.quote(path)} >/dev/null 2>&1; "
            f"then echo PRESENT {shlex.quote(key)}; else echo MISSING {shlex.quote(key)}; fi"
            for key, path in pairs
        )
    else:
        script = "; ".join(
            f"if test -f {shlex.quote(path)}; then echo PRESENT {shlex.quote(key)}; "
            f"else echo MISSING {shlex.quote(key)}; fi"
            for key, path in pairs
        )
    try:
        text = run(script)
    except Exception:
        return {}
    found: dict[str, bool] = {}
    for line in str(text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in {"PRESENT", "MISSING"}:
            found[parts[1]] = parts[0] == "PRESENT"
    return found


def drop_present_image_downloads(
    estimates: dict[str, Any],
    present_keys: list[str],
) -> dict[str, Any]:
    """Stop counting a pull whose SIF is already on the execution host."""
    wanted = {_locked_image_key(str(key)) for key in present_keys}
    wanted.discard("")
    if not wanted or not isinstance(estimates, dict):
        return estimates
    saved = 0.0
    released: list[str] = []
    counted_once: set[str] = set()

    def _release(row: dict[str, Any]) -> None:
        nonlocal saved
        if _execution_tool(row) != "pull_container_images":
            return
        name = _locked_image_key(str(row.get("name") or ""))
        if name not in wanted:
            return
        hours = row.get("hours")
        if (
            name not in counted_once
            and row.get("counted")
            and isinstance(hours, (int, float))
            and float(hours) > 0
        ):
            saved += float(hours)
            counted_once.add(name)
        row["hours"] = 0.0
        row["remaining_hours"] = 0.0
        row["counted"] = False
        row["skipped"] = True
        row["state"] = "done"
        row["bytes"] = 0
        row["note"] = f"{name} is already on the host; do not download"
        if name not in released:
            released.append(name)

    for collection in ("locked_steps", "setup_steps"):
        rows = estimates.get(collection)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                _release(row)
    if not released:
        return estimates
    for field in (
        "setup_hours",
        "grand_total_hours",
        "workflow_walltime_estimate",
        "sum_of_step_walltimes",
    ):
        value = estimates.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            estimates[field] = round(max(0.0, float(value) - saved), 4)
    names = ", ".join(released)
    note = f"Already on the host and not downloaded: {names}."
    text = str(estimates.get("text") or "").rstrip()
    if note not in text:
        estimates["text"] = f"{text}\n{note}".strip()
    return estimates


def _images_to_probe(
    image_keys: list[str] | None,
    present_image_keys: list[str] | None,
    run,
) -> dict[str, list[str]]:
    """Images this plan still has to download. Presence is checked before any pull."""
    selected: list[str] = []
    for raw in image_keys or []:
        key = _locked_image_key(str(raw))
        if key and key not in selected:
            selected.append(key)
    marked = {_locked_image_key(str(raw)) for raw in (present_image_keys or [])}
    marked.discard("")
    remaining = [key for key in selected if key not in marked]
    on_host = _present_sif_keys(remaining, run) if remaining else set()
    present = [key for key in selected if key in marked or key in on_host]
    missing = [key for key in remaining if key not in on_host]
    return {"selected": selected, "present": present, "missing": missing}


def apptainer_pull_probe_command(ref: str) -> str:
    """Start the same ``apptainer pull`` the download uses, sample its speed, then stop it.

    Wait up to thirty seconds for the layer fetch to start, then sample until
    about 1 MiB has arrived or fifteen seconds pass. The whole script stays inside
    the 50 second probe timeout so ``plan_request`` receives the byte line and
    returns. The temp image and cache are removed. The plan does not keep the file.
    """
    quoted = shlex.quote(ref)
    start_wait = int(_IMAGE_PROBE_START_WAIT_S)
    sample_wait = int(_IMAGE_PROBE_SAMPLE_S)
    return (
        "export PATH=\"$HOME/.local/bin:$PATH\"; "
        "cache=$(mktemp -d /tmp/yeti-pull-cache.XXXXXX); "
        "export APPTAINER_CACHEDIR=\"$cache\"; "
        "dest=$(mktemp /tmp/yeti-pull-probe.XXXXXX); rm -f \"$dest\"; "
        "log=$(mktemp /tmp/yeti-pull-probe.XXXXXX); "
        f"setsid apptainer pull \"$dest\" {quoted} >\"$log\" 2>&1 & "
        "pid=$!; ok=0; "
        f"for _ in $(seq 1 {start_wait}); do "
        "  if grep -q 'Fetching OCI image' \"$log\" || grep -q 'Starting build' \"$log\" "
        "     || grep -q 'Creating SIF' \"$log\" || grep -q 'Copying blob' \"$log\"; then ok=1; break; fi; "
        "  if ! kill -0 \"$pid\" 2>/dev/null; then "
        "    if grep -q 'Creating SIF' \"$log\" || grep -q 'Copying blob' \"$log\"; then ok=1; fi; "
        "    break; fi; "
        "  sleep 1; "
        "done; "
        "start=0; end=0; bytes=0; "
        "if [ \"$ok\" = 1 ]; then "
        "  start=$(python3 -c 'import time; print(\"%.3f\" % time.time())'); "
        f"  for _ in $(seq 1 {sample_wait}); do "
        "    bytes=$(find \"$cache\" \"$dest\" -type f -printf '%s\\n' 2>/dev/null | awk '{s+=$1} END{print s+0}'); "
        "    if [ \"${bytes:-0}\" -ge 1000000 ]; then break; fi; "
        "    sleep 1; "
        "  done; "
        "  end=$(python3 -c 'import time; print(\"%.3f\" % time.time())'); "
        "  bytes=$(find \"$cache\" \"$dest\" -type f -printf '%s\\n' 2>/dev/null | awk '{s+=$1} END{print s+0}'); "
        "fi; "
        "kill -- -\"$pid\" 2>/dev/null || kill \"$pid\" 2>/dev/null || true; "
        "wait \"$pid\" 2>/dev/null || true; "
        "cat \"$log\"; echo; "
        "python3 -c 'import sys; b=float(sys.argv[1] or 0); t=float(sys.argv[3])-float(sys.argv[2]); sp=(b/t) if t>0 else 0; print(\"bytes=%.0f time=%.3f speed=%.0f\" % (b, t, sp))' "
        "\"${bytes:-0}\" \"$start\" \"$end\"; "
        "echo \"probe_ok=$ok\"; "
        "rm -rf \"$dest\" \"$log\" \"$cache\""
    )


def parse_apptainer_pull_probe(text: str) -> dict[str, Any]:
    """A pull that reached the image layers is usable. A registry status by itself is not."""
    measured = _CURL_STAT.search(text or "")
    speed: float | None = None
    nbytes = None
    seconds = None
    if measured:
        nbytes = float(measured.group(1))
        seconds = float(measured.group(2))
        raw_speed = float(measured.group(3))
        if nbytes > 0 and seconds > 0 and raw_speed > 0:
            speed = raw_speed / 1_000_000
    if "probe_ok=1" in (text or ""):
        # A pull that started is a sample. Under 1 MiB still has a speed;
        # a later step may replace that speed with a same-route sample that
        # reached 1 MiB. Zero bytes are not a speed.
        below = (
            speed is not None
            and isinstance(nbytes, (int, float))
            and float(nbytes) < _PROBE_MIN_BYTES
        )
        note = ""
        if speed is None:
            note = "the pull started but the sample had no bytes; time uses the planned transfer rate"
        elif below:
            note = "the pull started; the sample stayed under 1 MiB"
        out = {"ok": True, "connect": False, "note": note, "mb_per_s": speed}
        if speed is not None:
            out["bytes"] = nbytes
            out["seconds"] = seconds
            if below:
                out["below_min_sample"] = True
        return out
    lowered = (text or "").lower()
    if "toomanyrequests" in lowered or "rate limit" in (text or "").lower():
        return {"ok": False, "connect": False, "mb_per_s": None, "note": "apptainer pull was rate-limited"}
    if _connect_failure(text):
        return {"ok": False, "connect": True, "mb_per_s": None, "note": "apptainer pull could not connect"}
    for line in reversed((text or "").splitlines()):
        if "FATAL" in line:
            return {"ok": False, "connect": False, "mb_per_s": None, "note": line.strip()}
    return {"ok": False, "connect": False, "mb_per_s": None, "note": "apptainer pull did not start"}


def _probe_image_registries(
    run,
    image_key: str | None = None,
    *,
    prefer: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Try ``apptainer pull`` on Docker Hub, then each mirror. Stop at the first pull that starts.

    ``prefer`` is a ``(route, label)`` that already worked for another image.
    It is tried first so this image's speed is measured there, and the other
    routes are still tried when that pull does not start.
    """
    from .pinned_fetch import mirrored_apptainer_pull_uri

    key, repo, digest = _probe_image_spec(image_key)
    if not repo or not digest:
        return {
            "ok": False,
            "blocked": True,
            "mb_per_s": None,
            "note": "no locked image to test with apptainer pull",
        }
    attempts: list[tuple[str, str, str]] = [
        ("direct", mirrored_apptainer_pull_uri("docker.io", repo, digest), "docker.io"),
    ]
    for _url, label in _image_probe_urls():
        if label == "docker.io":
            continue
        attempts.append(("mirror", mirrored_apptainer_pull_uri(label, repo, digest), label))
    if prefer:
        attempts.sort(key=lambda item: 0 if (item[0], item[2]) == prefer else 1)
    failed: list[str] = []
    for route, ref, label in attempts:
        try:
            text = run(apptainer_pull_probe_command(ref))
        except Exception as exc:
            text = str(exc)
        reached = parse_apptainer_pull_probe(text)
        if reached.get("ok"):
            speed = reached.get("mb_per_s")
            speed_note = ""
            if isinstance(speed, (int, float)) and float(speed) > 0:
                speed_note = f" at {float(speed):.2f} MB/s"
            note = (
                f"apptainer pull of {key} started from {label} "
                f"and was stopped before the image finished{speed_note}"
            )
            payload = {
                "ok": True,
                "mb_per_s": float(speed) if isinstance(speed, (int, float)) and float(speed) > 0 else None,
                "url": ref,
                "route": route,
                "note": note if route == "direct" else f"{'; '.join(failed)}; {note}".strip("; "),
            }
            if route != "direct":
                payload["mirror_host"] = label
            return payload
        failed.append(f"{label} ({reached.get('note') or 'apptainer pull did not start'})")
    detail = "; ".join(failed) or "no apptainer pull was started"
    return {
        "ok": False,
        "blocked": True,
        "mb_per_s": None,
        "note": f"{detail}, so this cannot be downloaded with apptainer pull",
    }


def _fill_short_image_samples(found: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Give every started image a speed.

    A sample of at least 1 MiB keeps its own speed. A shorter sample on that
    same route uses the 1 MiB speed when one exists. Otherwise it keeps its
    own short-sample speed, so the row is not left blank.
    """
    qualified: dict[str, float] = {}
    donors: dict[str, str] = {}
    for key, row in found.items():
        if not isinstance(row, dict) or not row.get("ok"):
            continue
        nbytes = row.get("bytes")
        rate = row.get("mb_per_s")
        if (
            isinstance(nbytes, (int, float))
            and float(nbytes) >= _PROBE_MIN_BYTES
            and isinstance(rate, (int, float))
            and float(rate) > 0
        ):
            label = str(row.get("mirror_host") or "docker.io")
            if label not in qualified:
                qualified[label] = float(rate)
                donors[label] = str(key)
    for key, row in found.items():
        if not isinstance(row, dict) or not row.get("ok") or not row.get("below_min_sample"):
            continue
        label = str(row.get("mirror_host") or "docker.io")
        borrowed = qualified.get(label)
        if borrowed:
            donor = donors[label]
            row["mb_per_s"] = borrowed
            row["speed_from"] = donor
            extra = (
                f"sample stayed under 1 MiB; this time uses the {label} speed "
                f"measured for {donor}"
            )
        else:
            extra = "sample stayed under 1 MiB; this time uses that image's own short sample"
        note = str(row.get("note") or "").rstrip()
        if extra not in note:
            row["note"] = f"{note}; {extra}".strip("; ")
    return found


def _probe_missing_images(run, keys: list[str]) -> dict[str, dict[str, Any]]:
    """Probe every image that still needs a download, each for its own speed."""
    found: dict[str, dict[str, Any]] = {}
    prefer: tuple[str, str] | None = None
    for key in keys:
        row = _probe_image_registries(run, key, prefer=prefer)
        found[key] = row
        if prefer is None and row.get("ok"):
            label = str(row.get("mirror_host") or "docker.io")
            prefer = (str(row.get("route") or ""), label)
    return _fill_short_image_samples(found)

def _read_file_probe(text: str) -> dict[str, Any]:
    parsed = parse_probe_output(text)
    if not parsed.get("ok") and _connect_failure(text):
        parsed["connect"] = True
        parsed["note"] = "unreachable"
    return parsed


def _blocked_download(url: str, hit: dict[str, Any], *, tried_other: bool) -> dict[str, Any]:
    host = _host(url)
    if hit.get("connect") and tried_other:
        note = f"the execution host cannot reach {host}, and this machine cannot either, so this URL cannot be used"
    elif hit.get("connect"):
        note = f"cannot reach {host}, so this URL cannot be used"
    elif tried_other:
        note = f"neither the execution host nor this machine received a file from {host}, so this URL cannot be used"
    else:
        note = f"{hit.get('note') or 'short probe failed'}; no other download route"
    return {"ok": False, "blocked": True, "mb_per_s": None, "url": url, "note": note}


def probe_download_tools(
    steps: list[Any],
    *,
    assay: str | None = None,
    runner=None,
    local_runner=None,
    image_keys: list[str] | None = None,
    present: dict[str, bool] | None = None,
    present_image_keys: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Probe each download, and switch route when that host cannot connect.

    A failed connection is not given another file's speed. Image pulls are
    probed only after the plan names images that are not already present.
    Each of those images gets its own short apptainer pull, and that pull's
    speed prices that image. Other files try the controller when the
    execution host cannot connect.
    """
    tools: list[str] = []
    for item in steps or []:
        tool = str(item.get("tool") or item.get("id") or "") if isinstance(item, dict) else str(item)
        if tool and _download_bytes(tool, assay, None) and tool not in tools:
            tools.append(tool)
    if not tools:
        return {}
    run = runner or _execution_probe_runner()
    other = local_runner
    if other is None and runner is None:
        other = _local_probe_runner
    if other is run:
        other = None
    cache: dict[tuple[str, int], dict[str, Any]] = {}

    def fetch(url: str, which) -> dict[str, Any]:
        key = (url, id(which))
        if key in cache:
            return cache[key]
        try:
            parsed = _read_file_probe(which(curl_probe_command(url)))
        except Exception as exc:
            text = str(exc)
            parsed = {
                "ok": False,
                "mb_per_s": None,
                "connect": _connect_failure(text),
                "note": "unreachable" if _connect_failure(text) else f"short probe failed: {exc}",
            }
        parsed["url"] = url
        cache[key] = parsed
        return parsed

    out: dict[str, dict[str, Any]] = {}
    for tool in tools:
        if present and present.get(tool):
            out[tool] = {
                "ok": True,
                "reused": True,
                "blocked": False,
                "mb_per_s": None,
                "route": "existing_file",
                "note": "the file is already present and can be reused",
            }
            continue
        if tool == "pull_container_images":
            planned = _images_to_probe(image_keys, present_image_keys, run)
            if not planned["selected"]:
                out[tool] = {
                    "ok": False,
                    "skipped": True,
                    "blocked": False,
                    "mb_per_s": None,
                    "missing_image_keys": [],
                    "present_image_keys": [],
                    "note": "no image is selected for download, so this pull was not probed",
                }
                continue
            if not planned["missing"]:
                out[tool] = {
                    "ok": True,
                    "reused": True,
                    "blocked": False,
                    "mb_per_s": None,
                    "route": "existing_file",
                    "missing_image_keys": [],
                    "present_image_keys": planned["present"],
                    "note": "the images are already present, so this pull was not probed",
                }
                continue
            image_run = run if runner is not None else _execution_probe_runner(
                timeout=_IMAGE_PROBE_TIMEOUT_S
            )
            per_image = _probe_missing_images(image_run, planned["missing"])
            first_key = planned["missing"][0]
            probed = dict(per_image[first_key])
            probed["probed_image_key"] = first_key
            probed["missing_image_keys"] = planned["missing"]
            probed["present_image_keys"] = planned["present"]
            probed["image_probes"] = per_image
            if len(per_image) > 1:
                probed["blocked"] = all(bool(row.get("blocked")) for row in per_image.values())
                probed["ok"] = any(row.get("ok") for row in per_image.values()) and not probed["blocked"]
                probed["mb_per_s"] = None
                bits = []
                for key in planned["missing"]:
                    row = per_image[key]
                    rate = row.get("mb_per_s")
                    if isinstance(rate, (int, float)) and float(rate) > 0:
                        bits.append(f"{key} {float(rate):.2f} MB/s")
                    else:
                        bits.append(f"{key}: {row.get('note') or 'no speed'}")
                probed["note"] = "; ".join(bits)
            out[tool] = probed
            continue
        url = download_url(tool, assay)
        if not url:
            out[tool] = {
                "ok": False,
                "blocked": True,
                "mb_per_s": None,
                "note": "no direct URL to probe, so this download cannot be estimated",
            }
            continue
        hit = fetch(url, run)
        if hit.get("ok"):
            out[tool] = {
                **hit,
                "route": "direct",
                "note": (
                    f"short probe {_host(url)} {hit['seconds']:.1f}s, "
                    f"{hit['mb_per_s']:.2f} MB/s"
                ),
            }
            continue
        if not hit.get("connect"):
            fallback = _HOST_FALLBACK.get(_host(url))
            alt = fetch(fallback, run) if fallback and fallback != url else None
            if alt and alt.get("ok"):
                out[tool] = {
                    **alt,
                    "route": "same_host",
                    "note": (
                        f"the target file probe did not receive a body; probed a public file on the same host {_host(str(fallback))} "
                        f"{alt['seconds']:.1f}s，{alt['mb_per_s']:.2f} MB/s"
                    ),
                }
                continue
        switched = fetch(url, other) if other is not None and hit.get("connect") else None
        if switched and switched.get("ok"):
            out[tool] = {
                **switched,
                "route": "controller",
                "note": (
                    f"the execution host cannot reach {_host(url)}; download on this machine and copy it over. "
                    f"Short probe {switched['seconds']:.1f}s, {switched['mb_per_s']:.2f} MB/s"
                ),
            }
            continue
        out[tool] = _blocked_download(url, hit, tried_other=switched is not None)
    executor_id = _current_executor_id()
    for item in out.values():
        if isinstance(item, dict):
            item["executor_id"] = executor_id
    return out


def planned_download(tool: str) -> dict[str, Any] | None:
    """The route chosen while planning. Download uses this and does not probe again."""
    try:
        from .request_plan import current_request_plan
    except Exception:
        return None
    plan = current_request_plan() or {}
    estimates = plan.get("step_estimates") if isinstance(plan, dict) else None
    rows = (estimates or {}).get("setup_steps") if isinstance(estimates, dict) else None
    if not isinstance(rows, list):
        rows = plan.get("setup_steps") if isinstance(plan, dict) else None
    if not isinstance(rows, list):
        return None
    matched: list[dict[str, Any]] = []
    prefix = f"{tool}:"
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = str(row.get("id") or "")
        name = str(row.get("name") or "")
        row_tool = str(row.get("tool") or "")
        if ident != tool and name != tool and row_tool != tool and not ident.startswith(prefix):
            continue
        if row.get("skipped") or row.get("state") == "done":
            continue
        if not (row.get("route") or row.get("blocked")):
            continue
        if not transfer_probe_current(row, _current_executor_id()):
            continue
        matched.append(row)
    if not matched:
        return None
    for row in matched:
        if str(row.get("route") or "") == "mirror":
            return row
    return matched[0]


def planned_setup_estimate() -> dict[str, Any] | None:
    """Setup ETA recorded when the plan was accepted. Later steps reuse it."""
    try:
        from .request_plan import current_request_plan
    except Exception:
        return None
    plan = current_request_plan() or {}
    estimates = plan.get("step_estimates") if isinstance(plan, dict) else None
    if not isinstance(estimates, dict):
        return None
    rows = estimates.get("setup_steps")
    if not isinstance(rows, list) or not rows:
        locked = estimates.get("locked_steps")
        rows = [
            row for row in locked
            if isinstance(row, dict) and row.get("kind") == "setup"
        ] if isinstance(locked, list) else []
    if not rows:
        return None
    return {
        "steps": rows,
        "total_hours": estimates.get("setup_hours"),
        "remaining_hours": estimates.get("setup_hours"),
        "text": str(estimates.get("text") or ""),
        "progress_text": "",
        "reused_plan": True,
        "image_keys": list(estimates.get("image_keys") or []),
    }


def probe_environment(runner=None) -> dict[str, Any]:
    """One short check of the tools an environment step would install."""
    command = (
        "python3 -c \"import shutil,time; t=time.perf_counter(); "
        "print('apptainer', 'yes' if shutil.which('apptainer') else 'no'); "
        "print('fimo', 'yes' if shutil.which('fimo') else 'no'); "
        "print('seconds', round(time.perf_counter()-t, 4))\""
    )
    run = runner or _execution_probe_runner()
    try:
        text = run(command)
    except Exception as exc:
        return {"ok": False, "note": f"environment probe failed: {exc}"}
    found: dict[str, str] = {}
    for line in str(text).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in {"apptainer", "fimo", "seconds"}:
            found[parts[0]] = parts[1]
    if "seconds" not in found:
        return {"ok": False, "note": "environment probe returned no result"}
    try:
        seconds = float(found["seconds"])
    except ValueError:
        return {"ok": False, "note": "environment probe returned no result"}
    return {
        "ok": True,
        "apptainer": found.get("apptainer") == "yes",
        "fimo": found.get("fimo") == "yes",
        "seconds": seconds,
        "note": "",
    }


def setup_step_prior(
    tool: str,
    *,
    assay: str | None = None,
    table: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
    env: dict[str, Any] | None = None,
) -> tuple[float, str]:
    """Hours and the basis for one environment or download step."""
    probed = probe if probe and probe.get("ok") and probe.get("mb_per_s") else None
    if probed:
        rate = float(probed["mb_per_s"])
    else:
        rate, _prior_note = transfer_rate(table)

    def priced(size_note: str, nbytes: int) -> tuple[float, str]:
        hours = nbytes / (rate * 1_000_000) / 3600.0
        if probed:
            return hours, f"{size_note}。{probe.get('note') or ''}"
        if probe and probe.get("note") and probe.get("ok"):
            return hours, f"{size_note}. {probe.get('note')}; speed uses the planned {rate:.2f} MB/s"
        return hours, f"{size_note}, estimated at the planned {rate:.2f} MB/s"

    custom = (table or {}).get("download_bytes") or {}
    custom_notes = (table or {}).get("download_notes") or {}
    if tool in custom:
        nbytes = int(custom[tool])
        size_note = str(custom_notes.get(tool) or f"this download is {nbytes} bytes")
        if nbytes <= 0:
            return 0.0, size_note
        return priced(size_note, nbytes)
    nbytes = _download_bytes(tool, assay, table)
    if nbytes:
        if tool in {"fetch_benchmark_data", "search_then_download"} and _deaminase(assay):
            size_note = "FOODIE paired FASTQ uses the average recorded size of the two samples"
        else:
            size_note = _DOWNLOAD_NOTES.get(tool) or f"about {nbytes / 1024**3:.1f} GiB"
        return priced(size_note, nbytes)
    if env and env.get("ok"):
        if tool == "install_remote_apptainer":
            if env.get("reconfigure"):
                return 0.5, "full reconfigure: install Apptainer, plan half an hour"
            if env.get("apptainer"):
                return 0.0, "Apptainer is already on the node; do not download"
            return 0.5, "probe: the compute node has no Apptainer; plan half an hour to install"
        if tool == "ensure_fimo":
            if env.get("reconfigure"):
                return 0.25, "full reconfigure: prepare FIMO"
            if env.get("fimo"):
                return 0.05, "probe: FIMO is already on the compute node; count one check"
            return 0.25, "probe: FIMO is not present; plan the check and prepare"
    fixed = {**_SETUP_HOURS, **((table or {}).get("setup_hours") or {})}
    if tool in fixed:
        return float(fixed[tool]), _SETUP_NOTES.get(tool) or "a check on this machine; plan one short task"
    return 0.1, "no separate record; plan a 6-minute task"


def _image_lock() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "registry" / "image-lock.yaml"
    try:
        import yaml
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def plan_image_keys(caller: str | None) -> list[str]:
    """Lock names for the images this caller will pull, each image once.

    An empty caller is not the whole registry. Image timing starts after the
    user names one method.
    """
    if not str(caller or "").strip():
        return []
    from .config import load_config
    from .runs import plan_container_requirements

    plan = plan_container_requirements(load_config(), caller=caller)
    loaded = _image_lock().get("images")
    images = loaded if isinstance(loaded, dict) else {}
    by_repo: dict[str, str] = {}
    by_name = {str(name).lower(): str(name) for name in images}
    for name, row in images.items():
        if not isinstance(row, dict):
            continue
        repo = str(row.get("repository") or "").removeprefix("docker.io/").lower()
        if repo:
            by_repo[repo] = str(name)
    found: list[str] = []
    for row in plan.get("union_images") or []:
        ref = str(row.get("image") or row.get("pull") or "")
        repo = ref.split("@", 1)[0].rsplit(":", 1)[0].removeprefix("docker.io/").lower()
        name = by_repo.get(repo) or by_name.get(str(row.get("image_key") or "").lower())
        if name and name not in found:
            found.append(name)
    return found


def _image_pull_rows(
    keys: list[str],
    *,
    probe: dict[str, Any],
    table: dict[str, Any] | None,
    env: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """One download row per plan image, priced from that image's compressed size."""
    from .pinned_fetch import mirrored_apptainer_pull_uri

    loaded = _image_lock()
    images = loaded.get("images") if isinstance(loaded.get("images"), dict) else {}
    per_image = probe.get("image_probes") if isinstance(probe.get("image_probes"), dict) else {}

    def _own(key: str) -> dict[str, Any]:
        row = per_image.get(key)
        return row if isinstance(row, dict) else probe

    def _mirror_for(own: dict[str, Any]) -> str:
        if own.get("mirror_host"):
            return str(own["mirror_host"])
        if own.get("route") == "direct":
            return "docker.io"
        return str(loaded.get("mirror") or "docker.1ms.run")

    present = {
        str(key) for key in ((table or {}).get("present_image_keys") or []) if key
    }
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in keys:
        key = raw if raw in images else next(
            (str(name) for name in images if str(name).lower() == raw.lower()),
            raw,
        )
        if key in seen:
            continue
        seen.add(key)
        own = _own(key)
        mirror = _mirror_for(own)
        blocked = bool(own.get("blocked"))
        spec = images.get(key) if isinstance(images.get(key), dict) else {}
        recorded = int(spec.get("bytes") or 0)
        repo = str(spec.get("repository") or "").removeprefix("docker.io/")
        digest = str(spec.get("image_digest") or "")
        url = mirrored_apptainer_pull_uri(mirror, repo, digest) if repo and digest else ""
        if key in present:
            # Needed by this path, and already on the host: keep the row.
            hours, note, nbytes, skipped = 0.0, f"{key} is already present; do not download", 0, True
        elif recorded <= 0:
            hours, note, nbytes, skipped = 0.0, f"{key} has no recorded compressed size and is not counted", 0, True
        elif blocked:
            hours, note, nbytes, skipped = None, str(own.get("note") or "this download route does not work"), recorded, False
        else:
            hours, note = setup_step_prior(
                "pull_container_images",
                table={
                    "download_bytes": {"pull_container_images": recorded},
                    "download_notes": {"pull_container_images": f"{key} compressed layers {recorded} bytes"},
                    "transfer_mb_per_s": (table or {}).get("transfer_mb_per_s"),
                    "transfer_basis": (table or {}).get("transfer_basis"),
                },
                probe=own or None,
                env=env,
            )
            nbytes, skipped = recorded, False
        rows.append({
            "id": f"pull_container_images:{key}",
            "name": key,
            "tool": "pull_container_images",
            "hours": None if hours is None else round(float(hours), 4),
            "remaining_hours": None if hours is None else (0.0 if skipped else round(float(hours), 4)),
            "state": "blocked" if blocked and not skipped else ("done" if skipped else "pending"),
            "skipped": skipped,
            "blocked": blocked and not skipped,
            "route": "" if skipped else (own.get("route") or ""),
            "mirror_host": "" if skipped else mirror,
            "mb_per_s": None if skipped else own.get("mb_per_s"),
            "counted": isinstance(hours, (int, float)) and float(hours) > 0 and not skipped,
            "bytes": nbytes,
            "url": url,
            "note": note,
            "pct": None,
            "elapsed_hours": None,
            "observed_hours": None,
        })
    return rows


def estimate_setup_steps(
    steps: list[Any],
    *,
    assay: str | None = None,
    table: dict[str, Any] | None = None,
    probes: dict[str, dict[str, Any]] | None = None,
    probe: bool = False,
    runner=None,
    env: dict[str, Any] | None = None,
    assume_reconfigure: bool = False,
    chroms: str | None = None,
    genome: str | None = None,
    image_keys: list[str] | None = None,
) -> dict[str, Any]:
    """A duration for every setup and download step, including ones with no wall log."""
    keys_for_presence = [
        str(key) for key in (image_keys or (table or {}).get("image_keys") or []) if key
    ]
    if keys_for_presence and _containers_dir():
        host_run = runner or _execution_probe_runner()
        on_host = _present_sif_keys(keys_for_presence, host_run)
        if on_host:
            table = dict(table or {})
            already = [str(key) for key in (table.get("present_image_keys") or []) if key]
            table["present_image_keys"] = list(dict.fromkeys([*already, *sorted(on_host)]))
    if probe and probes is None:
        probes = probe_download_tools(
            steps,
            assay=assay,
            runner=runner,
            image_keys=image_keys,
            present_image_keys=[
                str(key) for key in ((table or {}).get("present_image_keys") or []) if key
            ],
        )
    pull_probe = (probes or {}).get("pull_container_images") if isinstance(probes, dict) else None
    if isinstance(pull_probe, dict) and pull_probe.get("present_image_keys"):
        table = dict(table or {})
        already = [str(key) for key in (table.get("present_image_keys") or []) if key]
        table["present_image_keys"] = list(dict.fromkeys([
            *already,
            *[str(key) for key in pull_probe["present_image_keys"] if key],
        ]))
    if assume_reconfigure:
        env = {"ok": True, "apptainer": False, "fimo": False, "reconfigure": True}
    elif probe and env is None:
        env = probe_environment(runner)
    rows: list[dict[str, Any]] = []
    for item in steps or []:
        if isinstance(item, dict):
            tool = str(item.get("tool") or item.get("id") or "")
            status = str(item.get("status") or "pending").lower()
            raw_pct = item.get("pct")
            message = str(item.get("message") or "")
            detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        else:
            tool = str(item)
            status = "pending"
            raw_pct = None
            message = ""
            detail = {}
        if not tool:
            continue
        if (
            tool == "install_remote_apptainer"
            and env
            and env.get("ok")
            and env.get("apptainer")
            and not env.get("reconfigure")
        ):
            continue
        if tool == "pull_container_images":
            keys = [str(key) for key in (image_keys or (table or {}).get("image_keys") or []) if key]
            if keys:
                rows.extend(_image_pull_rows(
                    keys,
                    probe=(probes or {}).get(tool) or {},
                    table=table,
                    env=env,
                ))
                continue
        item_rows = [
            item for item in ((table or {}).get("download_items") or [])
            if isinstance(item, dict) and str(item.get("tool") or "") == tool
        ]
        if item_rows:
            for item in item_rows:
                nbytes = int(item.get("bytes") or 0)
                label = str(item.get("id") or tool)
                if nbytes <= 0:
                    hours, note = 0.0, str(item.get("note") or f"{label} is already present; do not download")
                else:
                    hours, note = setup_step_prior(
                        tool,
                        assay=assay,
                        table={
                            "download_bytes": {tool: nbytes},
                            "download_notes": {tool: str(item.get("note") or label)},
                            "transfer_mb_per_s": (table or {}).get("transfer_mb_per_s"),
                            "transfer_basis": (table or {}).get("transfer_basis"),
                        },
                        probe=(probes or {}).get(tool) or None,
                        env=env,
                    )
                probe_row = (probes or {}).get(tool) or {}
                rows.append({
                    "id": f"{tool}:{label}",
                    "name": label,
                    "tool": tool,
                    "hours": None if hours is None else round(float(hours), 4),
                    "remaining_hours": 0.0 if nbytes <= 0 else (None if hours is None else round(float(hours), 4)),
                    "state": "done" if nbytes <= 0 else "pending",
                    "skipped": nbytes <= 0,
                    "counted": nbytes > 0 and isinstance(hours, (int, float)) and float(hours) > 0,
                    "blocked": False,
                    "bytes": nbytes,
                    "url": str(item.get("url") or probe_row.get("url") or ""),
                    "route": "" if nbytes <= 0 else (probe_row.get("route") or ""),
                    "mb_per_s": None if nbytes <= 0 else probe_row.get("mb_per_s"),
                    "note": note,
                })
            continue
        probe_row = (probes or {}).get(tool) or {}
        if probe_row.get("reused"):
            hours = 0.0
            note = str(probe_row.get("note") or "the file is already present and can be reused")
        elif probe_row.get("blocked"):
            hours = None
            note = str(probe_row.get("note") or "this download route does not work")
        else:
            hours, note = setup_step_prior(
                tool, assay=assay, table=table, probe=probe_row or None, env=env,
            )
        frac, _chrom_note = chrom_fraction(chroms, genome)
        if (
            frac is not None
            and tool in _GENOME_SCALED_SETUP
            and isinstance(hours, (int, float))
            and hours > 0
        ):
            hours = float(hours) * frac
            note = f"{note}; chromosome range is about {frac * 100:.0f}% of the genome"
        skipped = status in {"skipped", "skip"} or bool(probe_row.get("reused"))
        if hours is None:
            state = "blocked"
            remaining = None
        elif status in {"done", "complete", "ok", "finished"} or skipped:
            state = "done"
            remaining = 0.0
        elif status in {"in_progress", "running", "failed"}:
            state = "running"
            try:
                frac = 0.0 if raw_pct is None else max(0.0, min(100.0, float(raw_pct))) / 100.0
            except (TypeError, ValueError):
                frac = 0.0
            remaining = hours * (1.0 - frac)
        else:
            state = "pending"
            remaining = hours
        try:
            pct = None if raw_pct is None else max(0.0, min(100.0, float(raw_pct)))
        except (TypeError, ValueError):
            pct = None
        elapsed = elapsed_hours_from_message(message)
        if elapsed is None:
            raw_elapsed = detail.get("elapsed_s") if detail else None
            if isinstance(raw_elapsed, (int, float)) and float(raw_elapsed) > 0:
                elapsed = float(raw_elapsed) / 3600.0
        rows.append({
            "id": tool,
            "name": tool,
            "hours": None if hours is None else round(hours, 4),
            "remaining_hours": None if remaining is None else round(remaining, 4),
            "state": state,
            "skipped": skipped,
            "blocked": bool(probe_row.get("blocked")),
            "reused": bool(probe_row.get("reused")),
            "route": probe_row.get("route") or "",
            "mirror_host": probe_row.get("mirror_host") or "",
            "mb_per_s": probe_row.get("mb_per_s"),
            "note": note,
            "pct": pct,
            "elapsed_hours": elapsed,
            "observed_hours": elapsed if state == "done" else None,
            "counted": isinstance(hours, (int, float)) and float(hours) > 0 and not skipped,
            "bytes": None,
            "url": str(probe_row.get("url") or ""),
        })
        if tool == "install_remote_apptainer" and not rows[-1]["counted"]:
            rows[-1]["note"] = "Apptainer is already on the node; do not download"
    running = next((row for row in rows if row["state"] == "running"), None)
    if running is not None or any(row.get("observed_hours") for row in rows):
        pace, pace_note = _pace_from_done(
            rows,
            fill=running.get("pct") if running else None,
            elapsed_hours=running.get("elapsed_hours") if running else None,
        )
        run_pct = float(running.get("pct") or 0) if running else 0.0
        run_elapsed = running.get("elapsed_hours") if running else None
        for row in rows:
            if row["state"] == "done" or row.get("skipped"):
                continue
            if (
                row["state"] == "running"
                and isinstance(run_elapsed, (int, float)) and run_elapsed > 0
                and run_pct >= 5
            ):
                row["remaining_hours"] = round(float(run_elapsed) * (100.0 - run_pct) / run_pct, 4)
                extra = "using the pace of the finished part of this step"
                row["note"] = f"{row['note']}；{extra}" if row.get("note") else extra
            elif pace != 1.0 and isinstance(row.get("hours"), (int, float)):
                frac_left = 1.0
                if row["state"] == "running":
                    frac_left = 1.0 - run_pct / 100.0
                row["remaining_hours"] = round(float(row["hours"]) * frac_left * pace, 4)
                if pace_note:
                    row["note"] = f"{row['note']}；{pace_note}" if row.get("note") else pace_note
    executor_id = ""
    for probe in (probes or {}).values():
        if isinstance(probe, dict) and probe.get("executor_id"):
            executor_id = str(probe["executor_id"])
            break
    if not executor_id:
        executor_id = _current_executor_id()
    for row in rows:
        _label_transfer_row(row, executor_id)
    detailed = ["Setup and downloads"]
    for row in rows:
        if row.get("state") == "blocked":
            detailed.append(f"  {row['name']}  cannot be downloaded from this URL")
        else:
            detailed.append(f"  {row['name']}  {_hours_label(row.get('hours'))}")
        if row.get("note"):
            detailed.append(f"    {row['note']}")
    setup_total = _sum_hours(rows, "hours")
    detailed.append("Total " + (_hours_label(setup_total) if setup_total is not None else "none"))
    if probes or (env and env.get("ok")):
        bits_probe = []
        if probes:
            bits_probe.append("each download uses its own short probe")
        if env and env.get("reconfigure"):
            bits_probe.append("full reconfigure; Apptainer and FIMO are planned as not installed")
        elif env and env.get("ok"):
            bits_probe.append("Apptainer and FIMO used one environment probe")
        detailed.append(". ".join(bits_probe) + ". Check steps are planned as one short task.")
    else:
        _rate, basis = transfer_rate(table)
        if basis:
            detailed.append(basis)
        else:
            detailed.append("Downloads use the recorded size at 5 MB/s; there is no short probe yet.")
        detailed.append("Check steps are planned as one short task.")
    bits: list[str] = []
    for row in rows:
        name = str(row["name"])
        if row.get("state") == "blocked":
            bits.append(f"{name} cannot be downloaded from this URL")
        elif row.get("skipped"):
            bits.append(f"{name} skipped")
        elif row.get("state") == "done":
            bits.append(f"{name} done")
        elif row.get("state") == "running":
            bits.append(f"{name} about {format_duration(float(row['remaining_hours']))} left")
        else:
            bits.append(f"{name} about {format_duration(float(row['hours']))}")
    progress = ["Setup and downloads"]
    if bits:
        progress.append("Steps: " + "; ".join(bits))
    left = _sum_hours(rows, "remaining_hours")
    progress.append(
        "about " + format_duration(float(left)) + " left" if left is not None else "Time left: no steps yet"
    )
    return {
        "steps": rows,
        "total_hours": setup_total,
        "remaining_hours": left,
        "text": "\n".join(detailed),
        "progress_text": "\n".join(progress),
    }


def _size_label(nbytes: int) -> str:
    if nbytes >= 1024 ** 3:
        return f"{nbytes / 1024 ** 3:.1f} GiB"
    if nbytes >= 1024 ** 2:
        return f"{nbytes / 1024 ** 2:.1f} MiB"
    return f"{nbytes} B"


# Wall-clock order. Environment and downloads finish before prepare and submit.
# The submitted job's own steps come after submit. Ties keep the incoming order.
_EXECUTION_RANK = {
    "plan_docker_environment": 10,
    "plan_apptainer_environment": 10,
    "install_remote_apptainer": 15,
    "prepare_demo": 20,
    "plan_workdir": 30,
    "plan_setup_environment": 40,
    "run_setup_environment": 50,
    "sync_drivers": 60,
    "fetch_benchmark_data": 70,
    "search_then_download": 71,
    "check_run_readiness": 80,
    "ensure_references": 90,
    "ensure_hint_rgtdata": 91,
    "bootstrap_scprinter_offline_cache": 92,
    "ensure_scprinter_cache": 93,
    "build_peakseq_mapdir": 94,
    "ensure_fimo": 95,
    "ensure_cell_tf_list": 96,
    "plan_fimo_cache_staging": 97,
    "stage_benchmark_fimo_cache": 98,
    "plan_evaluate_ground_truth": 99,
    "stage_benchmark_reference_set": 100,
    "import_evaluate_reference_set_cache": 101,
    "plan_chip_union_staging": 102,
    "stage_benchmark_chip_unions": 103,
    "import_chip_union_beds": 104,
    "pull_container_images": 110,
    "prepare_run": 120,
    "run_downstream": 130,
    "submit_job": 140,
}


def _execution_tool(row: dict[str, Any]) -> str:
    tool = str(row.get("tool") or "")
    if tool:
        return tool
    ident = str(row.get("id") or "")
    if ":" in ident:
        return ident.split(":", 1)[0]
    return ident


def _execution_key(index: int, row: dict[str, Any]) -> tuple[int, int]:
    if row.get("kind") == "compute":
        return (200, index)
    return (_EXECUTION_RANK.get(_execution_tool(row), 150), index)


def _hours_or_none(hours: Any) -> float | None:
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        return None
    return round(float(hours), 4)


def _gib_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        return None
    return round(float(value), 4)


def _ledger_row(
    row: dict[str, Any],
    *,
    kind: str,
    tool: str,
    hours: Any,
    counted: bool,
    peak_mem_gb: Any,
) -> dict[str, Any]:
    """One run step with the estimate filled in and the measurement still empty."""
    estimated_hours = _hours_or_none(hours)
    memory_source = str(row.get("memory_estimation_source") or "")
    if kind != "compute" or memory_source == "unavailable":
        estimated_mem = None
    else:
        own = row.get("estimated_memory_gb")
        chosen = own if isinstance(own, (int, float)) and float(own) > 0 else peak_mem_gb
        estimated_mem = _gib_or_none(chosen)
    note = str(row.get("note") or "")
    if estimated_mem is not None and memory_source != "fitted_curve":
        shared = "estimated peak memory is the caller job, shared by these steps"
        note = f"{note}. {shared}" if note else shared
    ledger = {
        "id": row.get("id"),
        "name": row.get("name") or row.get("id"),
        "kind": kind,
        "tool": tool,
        "hours": estimated_hours,
        "estimated_hours": estimated_hours,
        "actual_hours": None,
        "estimated_peak_mem_gb": estimated_mem,
        "actual_peak_mem_gb": None,
        "memory_scope": "job" if estimated_mem is not None else "",
        "counted": counted,
        "bytes": row.get("bytes"),
        "url": str(row.get("url") or ""),
        "images": row.get("images") or [],
        "note": note,
    }
    for key in (
        "time_estimation_source",
        "memory_estimation_source",
        "time_estimation_method",
        "estimation_fallback_reason",
        "estimation_executor_id",
    ):
        if key in row:
            ledger[key] = row[key]
    return ledger


def _workflow_clock(
    locked: list[dict[str, Any]],
    joint: float | None,
) -> tuple[float | None, float | None]:
    """Serial wall clock, with LDSC and g-chromVAR sharing one slot.

    Caller sub-steps are slices of one job, so adding them restores that job.
    Other stages wait for the previous output. The two GWAS methods are the
    only pair the pipeline runs together. Their joint reference is one slot;
    when each has its own history, the slot is the longer of the two.
    """
    def counted(row: dict[str, Any]) -> float | None:
        if row.get("counted") and isinstance(row.get("hours"), (int, float)):
            return float(row["hours"])
        return None

    serial = 0.0
    saw_serial = False
    gwas: list[float] = []
    naive_parts: list[float] = []
    for row in locked:
        value = counted(row)
        if value is not None:
            naive_parts.append(value)
        if str(row.get("id") or "") in {"ldsc", "gchromvar"}:
            if value is not None:
                gwas.append(value)
            continue
        if value is not None:
            serial += value
            saw_serial = True
    if gwas:
        parallel: float | None = max(gwas)
    elif isinstance(joint, (int, float)) and float(joint) > 0:
        parallel = float(joint)
        naive_parts.append(float(joint))
    else:
        parallel = None
    parts: list[float] = []
    if saw_serial:
        parts.append(serial)
    if parallel is not None:
        parts.append(parallel)
    wall = round(sum(parts), 4) if parts else None
    step_sum = round(sum(naive_parts), 4) if naive_parts else None
    return wall, step_sum


def lock_forecast(forecast: dict[str, Any]) -> dict[str, Any]:
    """One step list in execution order. The total sums the steps that run."""
    locked: list[dict[str, Any]] = []
    for row in forecast.get("steps") or []:
        if not isinstance(row, dict) or row.get("needed") is False:
            continue
        hours = row.get("hours")
        counted = isinstance(hours, (int, float)) and float(hours) > 0
        locked.append(_ledger_row(
            row,
            kind="compute",
            tool=str(row.get("id") or ""),
            hours=hours,
            counted=counted,
            peak_mem_gb=forecast.get("peak_mem_gb"),
        ))
    for row in forecast.get("setup_steps") or []:
        if not isinstance(row, dict) or row.get("needed") is False:
            continue
        hours = row.get("hours")
        counted = row.get("counted")
        if counted is None:
            counted = isinstance(hours, (int, float)) and float(hours) > 0 and not row.get("skipped")
        locked.append(_ledger_row(
            row,
            kind="setup",
            tool=_execution_tool(row),
            hours=hours,
            counted=bool(counted),
            peak_mem_gb=None,
        ))
    locked = [row for _, row in sorted(enumerate(locked), key=lambda item: _execution_key(*item))]
    def _part(kind: str) -> float:
        return round(sum(
            float(row["hours"]) for row in locked
            if row["counted"] and row["kind"] == kind and isinstance(row.get("hours"), (int, float))
        ), 4)
    compute = _part("compute")
    setup = _part("setup")
    joint = forecast.get("gwas_joint_hours")
    if isinstance(joint, (int, float)) and float(joint) > 0:
        compute = round(compute + float(joint), 4)
    grand = round(compute + setup, 4)
    lines = ["Step time estimates. The total adds only counted steps and excludes queue time."]
    if forecast.get("basis"):
        lines.append(str(forecast["basis"]))
    for note in forecast.get("notes") or []:
        lines.append(str(note))
    lines.append("The grand total is the last line.")
    for row in locked:
        mark = "" if row["counted"] else "  not counted"
        hours = row.get("hours")
        label = _hours_label(hours) if isinstance(hours, (int, float)) else "none"
        lines.append(f"  {row['name']}  {label}{mark}")
        bits = []
        if isinstance(row.get("bytes"), int) and row["bytes"] > 0:
            bits.append(_size_label(row["bytes"]))
        if row.get("url"):
            bits.append(str(row["url"]))
        if row.get("images"):
            bits.append("images " + ", ".join(str(name) for name in row["images"]))
        if row.get("note"):
            bits.append(str(row["note"]))
        if bits:
            lines.append("    " + "；".join(bits))
    if isinstance(forecast.get("gwas_joint_hours"), (int, float)):
        lines.append(
            f"LDSC and g-chromVAR share one {float(forecast['gwas_joint_hours']):g} h reference, counted once."
        )
    joint_covered = set()
    if isinstance(joint, (int, float)) and float(joint) > 0:
        joint_covered = {"ldsc", "gchromvar"}
    def _known_hours(row: dict[str, Any]) -> bool:
        # A recorded zero is an estimate. Only a missing number is unestimated.
        return isinstance(row.get("hours"), (int, float)) and not isinstance(row.get("hours"), bool)

    unestimated = [
        str(row.get("name") or row.get("id") or "")
        for row in locked
        if not _known_hours(row)
        and not row.get("skipped")
        and str(row.get("id") or "") not in joint_covered
    ]
    covered = [
        row for row in locked
        if _known_hours(row) or row.get("skipped") or str(row.get("id") or "") in joint_covered
    ]
    wall, step_sum = _workflow_clock(locked, joint if isinstance(joint, (int, float)) else None)
    forecast["unestimated_steps"] = unestimated
    forecast["estimate_coverage"] = round(len(covered) / len(locked), 4) if locked else None
    forecast["estimate_complete"] = bool(locked) and not unestimated
    forecast["sum_of_step_walltimes"] = step_sum
    forecast["workflow_walltime_estimate"] = wall
    forecast["workflow_parallel_groups"] = [["ldsc", "gchromvar"]]
    if unestimated:
        lines.append(
            "This total counts only estimated steps and is not the full workflow ETA."
        )
        lines.append("Unestimated: " + ", ".join(unestimated))
    if wall is None:
        lines.append("Workflow wall-clock estimate is incomplete.")
    else:
        lines.append(
            f"Workflow wall-clock estimate {wall:g} h. "
            "Setup, caller, motif, evaluate, MPBS, and finemapping run in series. "
            "LDSC and g-chromVAR run together, so their shared or longer step is counted once. "
            f"Sum of step walltimes {step_sum:g} h."
        )
        if not forecast["estimate_complete"]:
            lines.append("The workflow wall-clock estimate omits steps that have no prediction.")
    lines.append("Total " + _hours_label(grand))
    forecast["locked_steps"] = locked
    forecast["total_hours"] = compute
    forecast["setup_hours"] = setup
    forecast["grand_total_hours"] = grand
    forecast["text"] = "\n".join(lines)
    return forecast


def attach_setup(forecast: dict[str, Any], setup: dict[str, Any]) -> dict[str, Any]:
    """Append environment and download estimates and a grand total."""
    if not setup.get("steps"):
        return forecast
    out = dict(forecast)
    out["setup_steps"] = setup["steps"]
    out["setup_hours"] = setup.get("total_hours")
    compute = forecast.get("total_hours")
    setup_total = setup.get("total_hours")
    if isinstance(compute, (int, float)) and isinstance(setup_total, (int, float)):
        grand = round(float(compute) + float(setup_total), 4)
    elif isinstance(setup_total, (int, float)):
        grand = round(float(setup_total), 4)
    elif isinstance(compute, (int, float)):
        grand = round(float(compute), 4)
    else:
        grand = None
    out["grand_total_hours"] = grand
    text = str(forecast.get("text") or "").rstrip()
    text += "\n\n" + str(setup.get("text") or "").rstrip()
    text += "\nGrand total (compute + setup and downloads) " + _hours_label(grand)
    out["text"] = text
    return lock_forecast(out)


def elapsed_hours_from_message(message: str | None) -> float | None:
    match = _ELAPSED.search(str(message or ""))
    if not match:
        return None
    return float(match.group(1)) / 3600.0


def forecast_steps(
    *,
    caller: str | None,
    plan: list[tuple[str, str]],
    assay: str | None = None,
    depth: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    count_source: str | None = None,
    count_note: str | None = None,
    launch: dict[str, Any] | None = None,
    index: int | None = None,
    fill: float | None = None,
    elapsed_hours: float | None = None,
    observed_hours: dict[str, float] | None = None,
    table: dict[str, Any] | None = None,
    catalog: Any = None,
    setup_steps: list[Any] | None = None,
    probe_downloads: bool | None = None,
    n_groups: float | None = None,
    group_size: float | None = None,
    n_loci: float | None = None,
    locus_snps: float | None = None,
    n_traits: float | None = None,
    n_annotations: float | None = None,
    n_libraries: float | None = None,
    cell_line: str | None = None,
    sample: str | None = None,
    assume_reconfigure: bool = False,
    image_keys: list[str] | None = None,
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Estimate every step on ``plan`` for this method, library, and launch."""
    est = dict(estimate_runtime(
        caller,
        assay=assay,
        depth=depth,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        count_source=count_source,
        count_note=count_note,
        catalog=catalog,
        n_groups=n_groups,
        group_size=group_size,
        n_loci=n_loci,
        locus_snps=locus_snps,
        n_traits=n_traits,
        n_annotations=n_annotations,
        n_libraries=n_libraries,
        cell_line=cell_line,
        sample=sample,
        execution_context={
            "executor_id": (launch or {}).get("executor_id"),
            "environment": (launch or {}).get("container_runtime") or (launch or {}).get("scheduler"),
            "container_runtime": (launch or {}).get("container_runtime"),
            "cpus": (launch or {}).get("cpus"),
            "image": (launch or {}).get("image"),
            "gpu": (launch or {}).get("gpu"),
            "gpu_type": (launch or {}).get("gpu_type"),
            "gpu_identity_status": (launch or {}).get("gpu_identity_status"),
            "caller_version": (launch or {}).get("caller_version"),
        },
    ))
    # A caller missing from the resource table still has a known TF count.
    # Motif scaling reads it from this dict, not from the table lookup.
    if _positive(n_groups):
        est["n_groups"] = float(n_groups)
    launch = launch or launch_context()
    if table is not None:
        est = dict(est)
        est.pop("split", None)
    enriched = attach_history(est, caller, assay, table)
    if (
        enriched.get("motif_hours") is None
        and not enriched.get("motif_in_caller")
        and not _binds_motifs(caller)
    ):
        source = table if isinstance(table, dict) else load_step_table()
        runs = source.get("caller_runs") if isinstance(source, dict) else None
        if isinstance(runs, list):
            borrowed = _annotation_from_recorded_motif_jobs(runs, assay, enriched)
            if borrowed:
                enriched = dict(enriched)
                enriched["motif_hours"] = borrowed["motif_hours"]
                enriched["motif_basis"] = borrowed["motif_basis"]
                enriched["motif_time_source"] = "recorded_separate_motif_jobs"
                if isinstance(enriched.get("caller_hours"), (int, float)):
                    enriched["hours"] = round(
                        float(enriched["caller_hours"]) + float(enriched["motif_hours"]), 4,
                    )
    from .resource_engine.stage_eta import apply_approved_stage_hours

    enriched = apply_approved_stage_hours(enriched)
    adjusted, notes = apply_launch(enriched, launch)
    from .runs import motif_stage_for_caller

    if (
        motif_stage_for_caller(str(caller or "")) == "motif_import"
        and any(sid == "motif" for sid, _ in plan)
    ):
        adjusted = dict(adjusted)
        adjusted["motif_work"] = "motif_import"
        adjusted["motif_hours"] = 0.0
        adjusted["motif_time_source"] = "planning_prior"
    rows = allocate_steps(
        plan, adjusted, index=index, fill=fill, elapsed_hours=elapsed_hours,
        observed_hours=observed_hours,
    )
    core_total = None
    if adjusted.get("split") == "equal" and isinstance(adjusted.get("hours"), (int, float)):
        core_total = float(adjusted["hours"])
    else:
        parts = [
            adjusted.get("caller_hours"),
            adjusted.get("motif_hours") if adjusted.get("motif_hours") is not None else 0.0,
        ]
        if isinstance(parts[0], (int, float)):
            core_total = float(parts[0]) + float(parts[1])
    from .resource_engine.pipeline_timing import critical_path_remaining

    timing = critical_path_remaining(rows, plan_ids=[sid for sid, _ in plan])
    result = {
        "available": bool(adjusted.get("available")) or any(row.get("hours") is not None for row in rows),
        "basis": str(adjusted.get("basis") or ""),
        "mode": adjusted.get("mode"),
        "depth": adjusted.get("depth"),
        "library_fraction": adjusted.get("library_fraction"),
        "split": adjusted.get("split"),
        "hours": None if core_total is None else round(core_total, 4),
        "caller_hours": adjusted.get("caller_hours"),
        "motif_hours": adjusted.get("motif_hours"),
        "evaluate_hours": adjusted.get("evaluate_hours"),
        "launch": {
            "scheduler": launch.get("scheduler"),
            "container_runtime": launch.get("container_runtime"),
            "cpus": launch.get("cpus"),
            "partition": launch.get("partition"),
            "chroms": launch.get("chroms"),
        },
        "notes": notes,
        "steps": rows,
        "total_hours": _sum_hours(rows, "hours"),
        "remaining_hours": timing.get("remaining_hours_critical_path")
        if timing.get("remaining_hours_critical_path") is not None
        else _sum_hours(rows, "remaining_hours"),
        "remaining_hours_naive_sum": timing.get("remaining_hours_naive_sum"),
        "remaining_hours_critical_path": timing.get("remaining_hours_critical_path"),
        "elapsed_hours_measured": timing.get("elapsed_hours_measured"),
        "predicted_total_hours": timing.get("predicted_total_hours"),
        "pipeline_timing": timing,
        "text": decision_text(rows, basis=str(adjusted.get("basis") or ""), notes=notes),
        "peak_mem_gb": _gib_or_none(adjusted.get("resource_engine_peak_mem_gb")),
        "memory_estimation_source": (
            "fitted_curve"
            if isinstance(adjusted.get("resource_engine_peak_mem_gb"), (int, float))
            else "unavailable"
        ),
        "time_estimation_source": adjusted.get("caller_time_source") or "unavailable",
        "estimation_context": {
            "caller": caller or "",
            "assay": assay or "",
            "n_reads": n_reads,
            "n_fragments": n_fragments,
            "n_barcodes": n_barcodes,
            "n_cut_sites": n_cut_sites,
            "executor_id": str((launch or {}).get("executor_id") or _current_executor_id()),
            "environment": str((launch or {}).get("container_runtime") or (launch or {}).get("scheduler") or ""),
            "container_runtime": str((launch or {}).get("container_runtime") or ""),
            "image": str((launch or {}).get("image") or ""),
            "caller_version": str((launch or {}).get("caller_version") or ""),
            "cpus": (launch or {}).get("cpus"),
        },
    }
    owns_gwas = any(isinstance(adjusted.get(f"{sid}_hours"), (int, float)) for sid in _GWAS)
    joint = adjusted.get("gwas_hours")
    if (
        isinstance(joint, (int, float))
        and not owns_gwas
        and any(sid in _GWAS for sid, _name in plan)
    ):
        result["gwas_joint_hours"] = float(joint)
    if setup_steps:
        if probe_downloads is None:
            probe_downloads = not os.environ.get("PYTEST_CURRENT_TEST")
        result = attach_setup(
            result,
            estimate_setup_steps(
                setup_steps,
                assay=assay,
                table=table,
                probe=bool(probe_downloads),
                assume_reconfigure=assume_reconfigure,
                chroms=str(launch.get("chroms") or "") or None,
                genome=str(launch.get("genome") or "") or None,
                image_keys=image_keys,
                env=environment,
            ),
        )
    else:
        result = lock_forecast(result)
    return result
