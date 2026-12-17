"""FIMO sorted BED6 cache (Zenodo 23171620) — plan/stage or recompute via ensure_fimo."""

from __future__ import annotations

from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable

from .config import Config

ExistsFn = Callable[[str], bool]

_CONFIRMED_FIMO_DOWNLOADS: set[str] = set()
_CALL_FIMO: ContextVar[set[str] | None] = ContextVar("yeti_call_fimo_downloads", default=None)


def _fimo_ids() -> set[str]:
    bound = _CALL_FIMO.get()
    return _CONFIRMED_FIMO_DOWNLOADS if bound is None else bound


def bind_fimo_confirmations() -> Token[set[str] | None] | None:
    """Copy download approval onto this call. A nested call keeps the same set."""
    if _CALL_FIMO.get() is not None:
        return None
    return _CALL_FIMO.set(set(_CONFIRMED_FIMO_DOWNLOADS))


def reset_fimo_confirmations(token: Token[set[str] | None] | None) -> None:
    if token is not None:
        _CALL_FIMO.reset(token)


def reset_fimo_staging_session_for_tests() -> None:
    _CONFIRMED_FIMO_DOWNLOADS.clear()
    bound = _CALL_FIMO.get()
    if bound is not None:
        bound.clear()


def confirm_fimo_cache_download(archive_ids: list[str] | None = None) -> list[str]:
    chosen = _fimo_ids()
    for aid in archive_ids or ["hg38_sorted_bed6"]:
        chosen.add(str(aid))
    return sorted(chosen)


def _archives(cfg: Config) -> dict[str, dict[str, Any]]:
    raw = (getattr(cfg, "benchmark_fimo_cache", None) or {}).get("archives") or {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def canonical_fimo_root(cfg: Config) -> str:
    ref = getattr(cfg, "benchmark_fimo_cache", None) or {}
    staged = str(ref.get("default_root") or "").strip()
    if staged:
        return staged
    return str(cfg.fimo_root or "").strip()


def sorted_cache_dir(fimo_root: str) -> str:
    if not fimo_root:
        return ""
    return str(Path(fimo_root) / "_sorted_bed_cache")


def fimo_cache_ready(fimo_root: str, exists: ExistsFn) -> bool:
    cache = sorted_cache_dir(fimo_root)
    if not cache or not exists(cache):
        return False
    probe = str(Path(cache) / "CTCF.coords_sorted.bed6")
    if exists(probe):
        return True
    return exists(cache)


def fimo_plan(
    cfg: Config,
    *,
    fimo_root: str | None = None,
    fimo_root_user: bool = False,
    exists: ExistsFn | None = None,
) -> dict[str, Any]:
    from .fs_owner import bind_exists

    ex = bind_exists(cfg, exists)
    if fimo_root_user and fimo_root and ex(fimo_root):
        return {
            "ok": True,
            "source": "user_fimo_root",
            "fimo_root": fimo_root,
            "needs_confirmation": False,
            "download_offered": False,
            "recompute_offered": False,
        }
    root = fimo_root or canonical_fimo_root(cfg)
    if root and fimo_cache_ready(root, ex):
        return {
            "ok": True,
            "source": "staged_or_existing",
            "fimo_root": root,
            "sorted_cache_dir": sorted_cache_dir(root),
            "needs_confirmation": False,
            "download_offered": False,
            "recompute_offered": False,
        }
    missing: list[dict[str, Any]] = []
    for aid, entry in _archives(cfg).items():
        if aid == "supplement":
            continue
        dest = str(entry.get("extract_to") or root or "")
        if entry.get("url") and dest and not fimo_cache_ready(dest, ex):
            missing.append({"id": aid, **entry})
    recompute_options = [
        {
            "id": "ensure_fimo",
            "tool": "ensure_fimo",
            "note": (
                "Genome-wide FIMO scan (Slurm); builds TF/MA/fimo.tsv under fimo_root. "
                "Sorted BED6 cache can be built on demand during motif/evaluate."
            ),
        },
    ]
    return {
        "ok": False,
        "source": "missing",
        "fimo_root": root,
        "needs_confirmation": bool(missing),
        "download_offered": bool(missing) and not fimo_root_user,
        "recompute_offered": True,
        "missing_archives": missing,
        "recompute_options": recompute_options,
        "zenodo_token_env": (getattr(cfg, "benchmark_fimo_cache", None) or {}).get(
            "zenodo_token_env", ""
        ),
        "next_steps": [
            "User OK → stage_benchmark_fimo_cache(confirm_workdir=True, confirm_download=True)",
            "Or user OK → ensure_fimo(fimo_root=<canonical path>, submit=True)",
        ],
    }
