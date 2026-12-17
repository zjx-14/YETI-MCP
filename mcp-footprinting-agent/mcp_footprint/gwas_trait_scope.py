"""Vuckovic blood-trait scope for MCP GWAS / LDSC / g-chromVAR."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .config import REPO_ROOT, Config, config_workdir

# Same set/order as pipeline ``pipelines.gwas_ldsc.paths.PILOT_TRAITS``.
PIPELINE_PILOT_TRAIT_IDS: tuple[str, ...] = (
    "rbc",
    "hgb",
    "hct",
    "mcv",
    "mch",
    "mchc",
    "rdw_cv",
    "mrv",
    "ret",
    "plt",
    "mpv",
    "lym",
    "mono",
    "neut",
    "eo",
    "baso",
    "irf",
    "hlr",
    "mscv",
    "pdw",
)

TRAIT_PRESETS: dict[str, tuple[str, ...]] = {
    "all20": (),  # filled from manifest at resolve time
    "pipeline_pilot": PIPELINE_PILOT_TRAIT_IDS,
    "quick4": ("mono", "rbc", "hgb", "lym"),
}


def load_vuckovic_manifest(cfg: Config) -> dict[str, Any]:
    path = cfg.gwas_vuckovic_manifest
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def trait_catalog(cfg: Config) -> list[dict[str, Any]]:
    manifest = load_vuckovic_manifest(cfg)
    return list(manifest.get("traits") or [])


def trait_by_id(cfg: Config) -> dict[str, dict[str, Any]]:
    return {str(t["trait_id"]): t for t in trait_catalog(cfg) if t.get("trait_id")}


def resolve_gwas_validation_root(cfg: Config) -> Path:
    bg = cfg.benchmark_gwas or {}
    explicit = str(bg.get("gwas_validation_root") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    manifest = load_vuckovic_manifest(cfg)
    staging = manifest.get("pipeline_staging") or {}
    rel = str(staging.get("traits_tsv") or "").strip()
    if rel and "gwas_trait_validation" in rel:
        # traits_tsv is …/gwas_trait_validation/traits.tsv
        candidate = Path(config_workdir()) / rel
        if candidate.is_file():
            return candidate.parent
        candidate = REPO_ROOT / rel
        if candidate.is_file():
            return candidate.parent
    for base in (Path(config_workdir()), REPO_ROOT):
        candidate = base / "benchmark" / "BM_sc_data" / "gwas_trait_validation"
        if candidate.is_dir():
            return candidate
    nested = REPO_ROOT.parent.parent.parent / "BM_sc_data" / "gwas_trait_validation"
    return nested


def sumstats_dir(cfg: Config) -> Path:
    manifest = load_vuckovic_manifest(cfg)
    staging = manifest.get("pipeline_staging") or {}
    sub = str(staging.get("sumstats_dir") or "sumstats/").strip().rstrip("/")
    return resolve_gwas_validation_root(cfg) / sub


def resolve_trait_ids(
    cfg: Config,
    *,
    trait_ids: list[str] | None = None,
    preset: str | None = None,
) -> list[str]:
    by_id = trait_by_id(cfg)
    all_ids = sorted(by_id.keys())
    if not all_ids:
        return []

    preset_key = (preset or "").strip().lower() or None
    if trait_ids:
        out: list[str] = []
        for tid in trait_ids:
            key = str(tid).strip().lower()
            if key not in by_id:
                raise ValueError(f"unknown trait_id: {tid} (see list_vuckovic_gwas_traits)")
            out.append(key)
        return out

    if preset_key:
        if preset_key == "all20":
            return all_ids
        if preset_key not in TRAIT_PRESETS:
            known = ", ".join(sorted({*TRAIT_PRESETS.keys(), "all20"}))
            raise ValueError(f"unknown preset: {preset!r}; choose one of: {known}")
        tpl = TRAIT_PRESETS[preset_key]
        if preset_key == "all20":
            return all_ids
        return [t for t in tpl if t in by_id]

    return []


def resolve_trait_scope(
    cfg: Config,
    *,
    trait_ids: list[str] | None = None,
    preset: str | None = None,
    gwas_validation_root: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve trait list and per-trait sumstats paths under the validation bundle."""
    ids = resolve_trait_ids(cfg, trait_ids=trait_ids, preset=preset)
    by_id = trait_by_id(cfg)
    root = Path(gwas_validation_root).expanduser() if gwas_validation_root else resolve_gwas_validation_root(cfg)
    manifest = load_vuckovic_manifest(cfg)
    staging = manifest.get("pipeline_staging") or {}
    sub = str(staging.get("sumstats_dir") or "sumstats/").strip().rstrip("/")
    stats_root = root / sub
    discovery_n = (manifest.get("discovery") or {}).get("n") or cfg.benchmark_gwas.get("discovery_n")

    traits: list[dict[str, Any]] = []
    missing_files: list[str] = []
    for tid in ids:
        meta = dict(by_id[tid])
        fname = str(meta.get("sumstats_file") or f"{tid}_subset.txt")
        spath = stats_root / fname
        exists = spath.is_file()
        if not exists:
            missing_files.append(str(spath))
        traits.append({
            "trait_id": tid,
            "label": meta.get("label"),
            "gcst": meta.get("gcst"),
            "sumstats_file": fname,
            "sumstats_path": str(spath),
            "sumstats_exists": exists,
        })

    return {
        "trait_ids": ids,
        "preset": preset,
        "count": len(ids),
        "discovery_n": discovery_n,
        "gwas_validation_root": str(root),
        "sumstats_dir": str(stats_root),
        "traits": traits,
        "missing_sumstats": missing_files,
        "all_sumstats_present": not missing_files,
    }


def trait_scope_from_user_inputs(user_inputs: dict[str, Any]) -> dict[str, Any] | None:
    raw = user_inputs.get("gwas_trait_ids")
    if not raw:
        return None
    ids = [str(x).strip().lower() for x in raw if str(x).strip()]
    if not ids:
        return None
    return {
        "trait_ids": ids,
        "preset": user_inputs.get("gwas_trait_preset"),
        "gwas_validation_root": user_inputs.get("gwas_validation_root"),
        "confirmed": bool(user_inputs.get("gwas_trait_scope_confirmed")),
    }


def plan_trait_scope_from_user_inputs(cfg: Config, user_inputs: dict[str, Any]) -> dict[str, Any]:
    scope = trait_scope_from_user_inputs(user_inputs)
    if not scope:
        return {"configured": False, "note": "no gwas_trait_ids in user_inputs"}
    return {
        "configured": True,
        **resolve_trait_scope(
            cfg,
            trait_ids=scope["trait_ids"],
            preset=scope.get("preset"),
            gwas_validation_root=scope.get("gwas_validation_root"),
        ),
        "gwas_trait_scope_confirmed": scope.get("confirmed"),
    }
