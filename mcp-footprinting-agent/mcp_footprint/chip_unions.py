"""Zenodo ENCODE TF ChIP unions (23060054) — plan/stage/import; no evaluate-time fetch."""

from __future__ import annotations

from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable

from .config import Config

ExistsFn = Callable[[str], bool]

_CONFIRMED_CHIP_DOWNLOADS: set[str] = set()
_CALL_CHIP: ContextVar[set[str] | None] = ContextVar("yeti_call_chip_downloads", default=None)


def _chip_ids() -> set[str]:
    bound = _CALL_CHIP.get()
    return _CONFIRMED_CHIP_DOWNLOADS if bound is None else bound


def bind_chip_confirmations() -> Token[set[str] | None] | None:
    if _CALL_CHIP.get() is not None:
        return None
    return _CALL_CHIP.set(set(_CONFIRMED_CHIP_DOWNLOADS))


def reset_chip_confirmations(token: Token[set[str] | None] | None) -> None:
    if token is not None:
        _CALL_CHIP.reset(token)


def reset_chip_union_session_for_tests() -> None:
    _CONFIRMED_CHIP_DOWNLOADS.clear()
    bound = _CALL_CHIP.get()
    if bound is not None:
        bound.clear()


def confirm_chip_union_download(archive_ids: list[str] | None = None) -> list[str]:
    chosen = _chip_ids()
    for aid in archive_ids or ["k562", "gm12878"]:
        chosen.add(str(aid))
    return sorted(chosen)


def chip_union_download_confirmed(archive_id: str) -> bool:
    return str(archive_id) in _chip_ids()


def _archives(cfg: Config) -> dict[str, dict[str, Any]]:
    raw = (getattr(cfg, "benchmark_chip_unions", None) or {}).get("archives") or {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def canonical_chip_bed_path(cfg: Config, cell_line: str) -> str:
    asset = (cfg.reference_assets or {}).get(f"chip_bed.{cell_line}") or {}
    return str(asset.get("path") or cfg.chip_bed_map.get(cell_line) or "")


def staged_bed_path(cfg: Config, archive_id: str) -> str:
    entry = _archives(cfg).get(archive_id) or {}
    extract = str(entry.get("extract_to") or "").strip()
    rel = str(entry.get("bed_relpath") or "").strip()
    if extract and rel:
        return str(Path(extract) / rel)
    return ""


def chip_union_plan(
    cfg: Config,
    *,
    cell_line: str | None = None,
    chip_bed: str | None = None,
    chip_bed_user: bool = False,
    exists: ExistsFn | None = None,
) -> dict[str, Any]:
    """Chip BED checklist for evaluate planning (23060054 or user path)."""
    from .fs_owner import bind_exists

    ex = bind_exists(cfg, exists)
    if chip_bed_user and chip_bed and ex(chip_bed):
        return {
            "ok": True,
            "source": "user_chip_bed",
            "chip_bed": chip_bed,
            "needs_confirmation": False,
            "download_offered": False,
            "import_needed": False,
        }
    cells = [cell_line] if cell_line else ["K562", "GM12878"]
    missing: list[dict[str, Any]] = []
    import_needed: list[str] = []
    resolved: dict[str, str] = {}
    for cell in cells:
        if not cell:
            continue
        canon = chip_bed if (chip_bed_user and cell == cell_line) else canonical_chip_bed_path(cfg, cell)
        if canon and ex(canon):
            resolved[cell] = canon
            continue
        aid = cell.lower() if cell.lower() in _archives(cfg) else ""
        if not aid:
            continue
        entry = _archives(cfg)[aid]
        staged = staged_bed_path(cfg, aid)
        if staged and ex(staged):
            import_needed.append(cell)
        elif entry.get("url"):
            missing.append({"id": aid, "cell_line": cell, **entry})
    download_offered = bool(missing) and not chip_bed_user
    return {
        "ok": not missing and not import_needed and bool(resolved),
        "needs_confirmation": download_offered or bool(import_needed),
        "download_offered": download_offered,
        "import_needed": bool(import_needed),
        "missing_archives": missing,
        "cells_needing_import": import_needed,
        "resolved_chip_bed": resolved,
        "zenodo_token_env": (getattr(cfg, "benchmark_chip_unions", None) or {}).get(
            "zenodo_token_env", ""
        ),
        "next_steps": [
            "stage_benchmark_chip_unions(confirm_workdir=True, confirm_download=True) when missing_archives non-empty",
            "import_chip_union_beds(confirm_workdir=True, confirm_import=True) when cells_needing_import non-empty",
        ],
    }


def import_chip_bed_command(cfg: Config, *, cell_line: str, force: bool = False) -> str:
    import shlex

    script = f"{cfg.drivers_dir.rstrip('/')}/_lib/chip_union_import.py"
    aid = cell_line.lower()
    out = canonical_chip_bed_path(cfg, cell_line)
    staged = staged_bed_path(cfg, aid)
    cmd = (
        f"python3 {shlex.quote(script)} install "
        f"--staged-bed {shlex.quote(staged)} "
        f"--output {shlex.quote(out)}"
    )
    if force:
        cmd += " --force"
    if not staged or not out:
        raise ValueError(f"incomplete chip union config for {cell_line}")
    return cmd
