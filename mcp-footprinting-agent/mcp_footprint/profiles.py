"""Benchmark profile helpers: main / scbenchmark / naked.

Mirrors the pipeline's three tracks without depending on the external pipeline
package. scbenchmark samples are pe_bulk cell-type BAMs under a shared root;
naked samples are SRA naked-DNA controls scored against main-profile ChIP GT.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

PROFILES = frozenset({"main", "scbenchmark", "naked", "scatac", "deaminase"})
PROFILE_ALIASES = {"bmmc": "scbenchmark"}

_CELLTYPE_PE_BULK_RE = re.compile(r"^BM_.+_.+_pe_bulk$")
_BMMC_META_RE = re.compile(r"^(BM_(?:CD34_Rep[12]|Tcelldep_Rep[12]))_(.+)_pe_bulk$")

DEFAULT_SCBENCHMARK_REPLICATES: dict[str, list[str]] = {
    "BM_CD34_Rep1": ["CLP", "Ery", "HMP", "HSC", "MEP", "Mono", "cDC", "pDC"],
    "BM_CD34_Rep2": ["CLP", "Ery", "HMP", "HSC", "MEP", "Mono", "cDC", "pDC"],
    "BM_Tcelldep_Rep1": [
        "BcellPre", "DC", "Ery", "EryPre", "HSPC", "MEP",
        "Mono", "Mono2", "MonoPre", "MyeloidPre",
    ],
    "BM_Tcelldep_Rep2": [
        "BcellPre", "DC", "Ery", "EryPre", "HSPC", "MEP",
        "Mono", "Mono2", "MonoPre", "MyeloidPre",
    ],
}

DEFAULT_NAKED_SAMPLES = [
    "naked_SRR1565781_DNase",
    "naked_SRR1565782_DNase",
    "naked_SRR072187_ATAC",
]


def normalize_profile(profile: str | None) -> str:
    p = (profile or "main").strip().lower()
    return PROFILE_ALIASES.get(p, p)


def is_scbenchmark_profile(profile: str | None) -> bool:
    return normalize_profile(profile) == "scbenchmark"


def is_naked_profile(profile: str | None) -> bool:
    return normalize_profile(profile) == "naked"


def is_celltype_pe_bulk(name: str) -> bool:
    if "_lib_pe_bulk" in name:
        return False
    return bool(_CELLTYPE_PE_BULK_RE.match(name))


def parse_pe_bulk_meta(name: str) -> tuple[str, str]:
    m = _BMMC_META_RE.match(name)
    if not m:
        return "", ""
    return m.group(1), m.group(2)


def scbenchmark_section(cfg) -> dict[str, Any]:
    raw = getattr(cfg, "raw", {}) or {}
    return dict(raw.get("benchmark_scbenchmark") or {})


def naked_section(cfg) -> dict[str, Any]:
    raw = getattr(cfg, "raw", {}) or {}
    return dict(raw.get("benchmark_naked") or {})


def scbenchmark_replicates(cfg) -> dict[str, list[str]]:
    sec = scbenchmark_section(cfg)
    reps = sec.get("replicates")
    if isinstance(reps, dict) and reps:
        return {str(k): [str(c) for c in (v or [])] for k, v in reps.items()}
    return {k: list(v) for k, v in DEFAULT_SCBENCHMARK_REPLICATES.items()}


def scbenchmark_pe_bulk_root(cfg) -> str:
    sec = scbenchmark_section(cfg)
    return str(sec.get("pe_bulk_root") or "").rstrip("/")


def scbenchmark_assay(cfg) -> str:
    sec = scbenchmark_section(cfg)
    return str(sec.get("assay") or "ATAC-seq")


def pe_bulk_paths(cfg, sample: str) -> tuple[str, str]:
    """Return (bam, peaks) for a ``BM_*_*_pe_bulk`` sample name."""
    root = scbenchmark_pe_bulk_root(cfg)
    rep, ct = parse_pe_bulk_meta(sample)
    if not root or not rep or not ct:
        return "", ""
    bam = f"{root}/{rep}/{ct}/pseudo_bulk.paired.bam"
    peaks = f"{root}/{rep}/{ct}/peaks_call/{ct}_peaks.narrowPeak"
    return bam, peaks


def expand_scbenchmark_samples(cfg, sample: str) -> list[str]:
    """Expand a replicate name or pe_bulk sample into pe_bulk sample names."""
    name = (sample or "").strip()
    if not name:
        return []
    if is_celltype_pe_bulk(name):
        return [name]
    reps = scbenchmark_replicates(cfg)
    if name in reps:
        return [f"{name}_{ct}_pe_bulk" for ct in reps[name]]
    # Alias: bare "all" → every CT across configured replicates
    if name.lower() == "all":
        out: list[str] = []
        for rep, cts in reps.items():
            out.extend(f"{rep}_{ct}_pe_bulk" for ct in cts)
        return out
    return []


def synthesize_scbenchmark_spec(cfg, sample: str) -> dict[str, Any] | None:
    """Build a dataset dict for a pe_bulk sample (no ChIP; GWAS track)."""
    if not is_celltype_pe_bulk(sample):
        return None
    bam, peaks = pe_bulk_paths(cfg, sample)
    if not bam:
        return None
    rep, ct = parse_pe_bulk_meta(sample)
    return {
        "profile": "scbenchmark",
        "assay": scbenchmark_assay(cfg),
        "sample": sample,
        "replicate": rep,
        "cell_type": ct,
        "chip_bed": "",  # no ChIP AUPRC on scbenchmark
        "bam": {"local": bam},
        "peaks": {"local": peaks},
    }


def synthesize_naked_spec(cfg, name: str) -> dict[str, Any] | None:
    """Look up a naked dataset from config ``benchmark_naked.datasets`` or
    ``benchmark_datasets`` entries already tagged profile=naked."""
    if not name.startswith("naked_"):
        return None
    datasets = getattr(cfg, "benchmark_datasets", {}) or {}
    if name in datasets:
        spec = dict(datasets[name])
        spec.setdefault("profile", "naked")
        return spec
    naked = naked_section(cfg).get("datasets") or {}
    if name in naked:
        spec = dict(naked[name])
        spec.setdefault("profile", "naked")
        return spec
    return None


def naked_chip_key(assay: str) -> str:
    """Naked evaluate uses main-profile K562 ChIP for the matching assay."""
    a = (assay or "").lower()
    if "atac" in a:
        return "K562"  # same chip_bed map key; assay routing is caller's job
    return "K562"


def dataset_profile(spec: dict[str, Any] | None) -> str:
    if not spec:
        return "main"
    return normalize_profile(str(spec.get("profile") or "main"))


def list_profile_dataset_names(cfg, profile: str | None = None) -> list[str]:
    """Names visible for ``list_benchmark_datasets``, optionally filtered."""
    want = normalize_profile(profile) if profile else None
    if want and want not in PROFILES:
        return []

    names: list[str] = []
    datasets = getattr(cfg, "benchmark_datasets", {}) or {}
    for name, spec in datasets.items():
        p = dataset_profile(spec if isinstance(spec, dict) else {})
        if want is None or p == want:
            names.append(name)

    # Synthesize scbenchmark pe_bulk names not already in benchmark_datasets.
    if want in (None, "scbenchmark") and scbenchmark_replicates(cfg):
        existing = set(names)
        for sample in expand_scbenchmark_samples(cfg, "all"):
            if sample not in existing and sample not in datasets:
                names.append(sample)

    # Naked extras under benchmark_naked.datasets
    if want in (None, "naked"):
        naked = naked_section(cfg).get("datasets") or {}
        for name in naked:
            if name not in names:
                names.append(name)

    return sorted(set(names))
