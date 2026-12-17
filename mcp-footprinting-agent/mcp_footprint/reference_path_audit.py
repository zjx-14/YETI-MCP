"""Probe and repair reference paths on the execution host (FIMO aliases, etc.)."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .fimo_staging import canonical_fimo_root, fimo_cache_ready, sorted_cache_dir

ExistsFn = Callable[[str], bool]


def _exists_or_default(cfg: Config, exists: ExistsFn | None) -> ExistsFn:
    """Use the caller's probe. SSH mode does not fall back to this disk."""
    from .fs_owner import bind_exists

    return bind_exists(cfg, exists)

# Legacy directory names seen on clusters / old configs → canonical hg38 tree name.
FIMO_HG38_CANONICAL_NAME = "fimo_hg38_jaspar2026_1e-4"
FIMO_LEGACY_DIR_NAMES: tuple[str, ...] = (
    "fimo_jaspar2026_1e-4",
    "jaspar2026_1e-4_new",
)


def _ref_cache(cfg: Config) -> str:
    return str(cfg.reference_cache_dir or "").strip().rstrip("/")


def fimo_canonical_under_cache(cfg: Config) -> str:
    """hg38 FIMO root under the active reference_cache_dir (not expanded template drift)."""
    base = _ref_cache(cfg)
    if base:
        return f"{base}/{FIMO_HG38_CANONICAL_NAME}"
    return canonical_fimo_root(cfg)


def fimo_legacy_candidates(cfg: Config) -> list[tuple[str, str]]:
    """(legacy_abs_path, canonical_abs_path) pairs under reference_cache_dir."""
    base = _ref_cache(cfg)
    if not base:
        return []
    canon = fimo_canonical_under_cache(cfg)
    out: list[tuple[str, str]] = []
    for name in FIMO_LEGACY_DIR_NAMES:
        legacy = f"{base}/{name}"
        if legacy != canon:
            out.append((legacy, canon))
    configured = (cfg.fimo_root or "").strip()
    if configured and configured != canon and configured not in {l for l, _ in out}:
        out.append((configured, canon))
    return out


def effective_fimo_root(cfg: Config, exists: ExistsFn | None = None) -> str:
    """Best FIMO root for hg38: first ready path among canonical, configured, legacy."""
    ex: ExistsFn = _exists_or_default(cfg, exists)
    configured = (cfg.fimo_root or "").strip()
    canon = fimo_canonical_under_cache(cfg)
    candidates: list[str] = []
    for p in (canon, configured):
        if p and p not in candidates:
            candidates.append(p)
    for legacy, canon_path in fimo_legacy_candidates(cfg):
        for p in (canon_path, legacy):
            if p and p not in candidates:
                candidates.append(p)
    for cand in candidates:
        if fimo_cache_ready(cand, ex):
            return cand
    return canon or configured or ""


def audit_reference_paths(
    cfg: Config,
    *,
    exists: ExistsFn | None = None,
) -> dict[str, Any]:
    """Check key reference paths; suggest symlinks when only legacy names exist."""
    ex: ExistsFn = _exists_or_default(cfg, exists)
    issues: list[dict[str, Any]] = []
    repairs: list[dict[str, Any]] = []

    ref = _ref_cache(cfg)
    if not ref:
        issues.append({
            "severity": "fail",
            "code": "reference_cache_unset",
            "message": "paths.reference_cache_dir / runs_root is empty",
        })
        return {"ok": False, "issues": issues, "repairs": repairs, "effective": {}}

    canon = fimo_canonical_under_cache(cfg)
    configured = (cfg.fimo_root or "").strip()
    eff = effective_fimo_root(cfg, ex)

    fimo_block: dict[str, Any] = {
        "configured": configured,
        "canonical": canon,
        "effective": eff,
        "sorted_cache": sorted_cache_dir(eff) if eff else "",
        "ready": bool(eff and fimo_cache_ready(eff, ex)),
    }
    if not fimo_block["ready"]:
        issues.append({
            "severity": "fail",
            "code": "fimo_cache_missing",
            "message": (
                f"FIMO cache not ready (need {sorted_cache_dir(canon or configured)}/"
                "CTCF.coords_sorted.bed6 or equivalent). "
                "Run stage_benchmark_fimo_cache or ensure_fimo."
            ),
            "paths": fimo_block,
        })
    elif configured and configured != eff:
        issues.append({
            "severity": "warn",
            "code": "fimo_config_path_stale",
            "message": (
                f"references.fimo_root points to {configured} but the ready tree is {eff}. "
                "Update config or create a symlink (repair_reference_paths)."
            ),
            "paths": fimo_block,
        })

    for legacy, canon_path in fimo_legacy_candidates(cfg):
        leg_ok = fimo_cache_ready(legacy, ex) or ex(legacy)
        can_ok = fimo_cache_ready(canon_path, ex) or ex(canon_path)
        if can_ok and not ex(legacy) and legacy != canon_path:
            repairs.append({
                "action": "symlink",
                "link": legacy,
                "target": canon_path if fimo_cache_ready(canon_path, ex) else eff,
                "reason": "config or old docs expect legacy fimo_root name",
            })
        elif leg_ok and not can_ok and legacy != canon_path:
            repairs.append({
                "action": "symlink",
                "link": canon_path,
                "target": legacy,
                "reason": "data lives under legacy name; align canonical path",
            })

    # De-duplicate repairs by link path
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for r in repairs:
        link = str(r.get("link") or "")
        if link and link not in seen:
            seen.add(link)
            deduped.append(r)

    ok = not any(i["severity"] == "fail" for i in issues)
    return {
        "ok": ok,
        "reference_cache_dir": ref,
        "fimo": fimo_block,
        "issues": issues,
        "repairs": deduped,
        "config_hint": {
            "references.fimo_root.path": (
                f"{{reference_cache_dir}}/{FIMO_HG38_CANONICAL_NAME}"
            ),
            "paths.runs_root": str(cfg.runs_root or ""),
        },
    }


def shell_repair_commands(repairs: list[dict[str, Any]]) -> list[str]:
    cmds: list[str] = []
    for r in repairs:
        if r.get("action") != "symlink":
            continue
        link, target = r.get("link"), r.get("target")
        if link and target:
            cmds.append(f"ln -sfn {shlex_quote(target)} {shlex_quote(link)}")
    return cmds


def shlex_quote(s: str) -> str:
    return shlex.quote(s)


def paths_to_probe(cfg: Config) -> list[str]:
    """Paths for a single execution-host existence batch."""
    paths: list[str] = []
    ref = _ref_cache(cfg)
    if ref:
        paths.append(ref)
    for key in (
        cfg.fimo_root,
        fimo_canonical_under_cache(cfg),
        cfg.fimo_root_hg19,
        cfg.fimo_root_mm39,
        cfg.fimo_root_mm10,
    ):
        p = str(key or "").strip()
        if p:
            paths.append(p)
            sc = sorted_cache_dir(p)
            if sc:
                paths.append(sc)
            paths.append(f"{sc}/CTCF.coords_sorted.bed6")
    for legacy, canon in fimo_legacy_candidates(cfg):
        paths.extend([legacy, canon])
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out
