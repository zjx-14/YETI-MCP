"""PRINT multiscale footprints via official scPrinter ``tl.get_footprint_score`` / bed export.

After ``pp.sync_footprints``, this computes bias-corrected footprint scores
(-log10 p from the background dispersion model) at configurable radii and writes
a BED5 scored track for benchmark / IGV use.

Env (inside Apptainer encode):
  SCPRINTER_RUN_PRINT_FOOTPRINTS   default 1 — set 0 to skip
  SCPRINTER_PRINT_FOOTPRINT_MODES  comma radii, default 10,20,30,50,80,100
                                   (≈ diameters 20–200 bp; paper TF→nucleosome range)
  SCPRINTER_PRINT_FOOTPRINT_CUTOFF score floor for BED rows (default 0.1)
  SCPRINTER_PRINT_FOOTPRINT_SAVE_KEY  anndata key (default FootPrints_<group>)
  SCPRINTER_EXPORT_FOOTPRINT_BED3  default 0 — also write IGV shoebox beds
  SCPRINTER_PRINT_FOOTPRINT_N_JOBS override n_jobs (else BULK_THREADS)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np


def _msg(*a: object) -> None:
    print("[print_multiscale]", *a, flush=True)


def _err(*a: object) -> None:
    print("[print_multiscale][Error]", *a, flush=True)


def env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def print_footprints_dir(work_dir: Path) -> Path:
    return Path(work_dir) / "print_footprints"


def print_bed5_path(work_dir: Path, group_name: str) -> Path:
    return print_footprints_dir(work_dir) / f"{group_name}_PRINT.bed"


def parse_modes(raw: str | None = None) -> list[int]:
    text = (raw if raw is not None else os.environ.get("SCPRINTER_PRINT_FOOTPRINT_MODES", "")).strip()
    if not text:
        # Radii ≈ half of paper diameters 20,40,60,100,160,200 bp
        return [10, 20, 30, 50, 80, 100]
    modes: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        modes.append(int(part))
    if not modes:
        raise ValueError("SCPRINTER_PRINT_FOOTPRINT_MODES parsed empty")
    return modes


def _score_cutoff() -> float:
    raw = (os.environ.get("SCPRINTER_PRINT_FOOTPRINT_CUTOFF") or "0.1").strip()
    return float(raw)


def _n_jobs(default: int) -> int:
    raw = (os.environ.get("SCPRINTER_PRINT_FOOTPRINT_N_JOBS") or "").strip()
    if raw:
        return max(1, int(raw))
    return max(1, int(default))


def _group_bigwig_ready(printer: Any, group_name: str) -> bool:
    try:
        gb = printer.insertion_file.uns.get("group_bigwig") or {}
        return group_name in gb
    except Exception:
        return False


def _matrix_for_group(arr: np.ndarray, group_idx: int) -> np.ndarray:
    """Return (n_modes, width) for one group from obsm payload."""
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 2:
        return a
    if a.ndim == 3:
        return a[group_idx]
    raise ValueError(f"unexpected footprint matrix ndim={a.ndim} shape={a.shape}")


def bed5_from_footprints_adata(
    adata: Any,
    *,
    group_name: str,
    out_bed: Path,
    cutoff: float,
) -> int:
    """Collapse multi-scale scores to BED5 (max over modes), merge contiguous bases."""
    obs_names = [str(x) for x in list(adata.obs_names)]
    if group_name not in obs_names:
        # bulk often uses sample as sole obs
        if len(obs_names) == 1:
            group_idx = 0
            _msg(f"group {group_name!r} not in obs; using sole group {obs_names[0]!r}")
        else:
            raise KeyError(f"group {group_name!r} not in footprints adata obs {obs_names}")
    else:
        group_idx = obs_names.index(group_name)

    rows: list[tuple[str, int, int, float]] = []
    var_names = [str(x) for x in list(adata.var_names)]
    for region_id in var_names:
        chrom, se = region_id.split(":")
        start_s, end_s = se.split("-")
        region_start = int(start_s)
        mat = _matrix_for_group(adata.obsm[region_id], group_idx)
        # mat: (n_modes, width)
        if mat.ndim != 2:
            raise ValueError(f"{region_id}: expected 2d modes×width, got {mat.shape}")
        width = mat.shape[1]
        scores = np.max(mat, axis=0)
        for i in range(width):
            sc = float(scores[i])
            if sc < cutoff:
                continue
            pos = region_start + i
            rows.append((chrom, pos, pos + 1, sc))

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    merged: list[tuple[str, int, int, float]] = []
    for chrom, start, end, score in rows:
        if merged and merged[-1][0] == chrom and start <= merged[-1][2]:
            prev = merged[-1]
            merged[-1] = (chrom, prev[1], max(prev[2], end), max(prev[3], score))
        else:
            merged.append((chrom, start, end, score))

    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, score in merged:
            fh.write(f"{chrom}\t{start}\t{end}\t.\t{score:.6g}\n")
    return len(merged)


def bed5_from_shoebox_bed(
    shoebox_bed: Path,
    *,
    out_bed: Path,
    cutoff: float,
) -> int:
    """Convert ``export_footprint_bed3`` shoebox (chrom start end m1 m2 …) → BED5."""
    import gzip

    open_fn = gzip.open if str(shoebox_bed).endswith(".gz") else open
    rows: list[tuple[str, int, int, float]] = []
    with open_fn(shoebox_bed, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#") or line.startswith("track"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            chrom, start_s, end_s = parts[0], parts[1], parts[2]
            vals = [float(x) for x in parts[3:] if x not in ("", ".")]
            if not vals:
                continue
            sc = max(vals)
            if sc < cutoff:
                continue
            rows.append((chrom, int(start_s), int(end_s), sc))

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    merged: list[tuple[str, int, int, float]] = []
    for chrom, start, end, score in rows:
        if merged and merged[-1][0] == chrom and start <= merged[-1][2]:
            prev = merged[-1]
            merged[-1] = (chrom, prev[1], max(prev[2], end), max(prev[3], score))
        else:
            merged.append((chrom, start, end, score))

    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, score in merged:
            fh.write(f"{chrom}\t{start}\t{end}\t.\t{score:.6g}\n")
    return len(merged)


def run_print_multiscale_footprints(
    *,
    scp_module: Any,
    printer: Any,
    work_dir: Path,
    regions_bed: Path | str,
    group_name: str,
    threads: int = 8,
    overwrite: bool = False,
) -> Path | None:
    """Run ``tl.get_footprint_score`` (+ optional bed3) and write ``{group}_PRINT.bed``.

    Returns path to BED5, or None if skipped.
    """
    if not env_flag("SCPRINTER_RUN_PRINT_FOOTPRINTS", default=True):
        _msg("SCPRINTER_RUN_PRINT_FOOTPRINTS=0 — skip PRINT multiscale footprints")
        return None

    regions_bed = Path(regions_bed)
    if not regions_bed.is_file():
        raise FileNotFoundError(f"regions bed missing for PRINT footprints: {regions_bed}")

    out_bed = print_bed5_path(work_dir, group_name)
    if out_bed.is_file() and out_bed.stat().st_size > 0 and not overwrite:
        _msg("reuse existing PRINT BED5:", out_bed)
        return out_bed

    modes = parse_modes()
    cutoff = _score_cutoff()
    n_jobs = _n_jobs(threads)
    save_key = (os.environ.get("SCPRINTER_PRINT_FOOTPRINT_SAVE_KEY") or "").strip() or (
        f"FootPrints_{group_name}"
    )

    adata = None
    try:
        adata = printer.footprintsadata.get(save_key)
    except Exception:
        adata = None

    if adata is None or overwrite:
        use_bw = _group_bigwig_ready(printer, group_name)
        if use_bw:
            cell_grouping: Any = "bigwig"
            _msg("get_footprint_score cell_grouping=bigwig group=", group_name)
        else:
            obs = [str(x) for x in list(printer.insertion_file.obs_names)]
            if group_name in obs:
                cell_grouping = group_name
            elif len(obs) == 1:
                cell_grouping = obs[0]
                _msg(f"using sole obs barcode {obs[0]!r} for footprints")
            else:
                cell_grouping = obs
                _msg(f"using all {len(obs)} obs barcodes as one group for footprints")

        _msg(
            "modes=",
            modes,
            "cutoff=",
            cutoff,
            "n_jobs=",
            n_jobs,
            "save_key=",
            save_key,
            "regions=",
            regions_bed,
        )

        scp_module.tl.get_footprint_score(
            printer,
            cell_grouping=cell_grouping,
            group_names=group_name,
            regions=str(regions_bed),
            modes=modes,
            n_jobs=n_jobs,
            save_key=save_key,
            backed=True,
            overwrite=overwrite,
            return_pval=True,
            collapse_barcodes=False,
        )
        try:
            adata = printer.footprintsadata.get(save_key)
        except Exception:
            adata = None

    if adata is None:
        raise RuntimeError(f"printer.footprintsadata[{save_key!r}] missing after get_footprint_score")

    n = bed5_from_footprints_adata(
        adata,
        group_name=group_name,
        out_bed=out_bed,
        cutoff=cutoff,
    )
    _msg(f"wrote PRINT BED5 ({n} intervals): {out_bed}")

    if env_flag("SCPRINTER_EXPORT_FOOTPRINT_BED3", default=False):
        use_bw = _group_bigwig_ready(printer, group_name)
        if use_bw:
            cell_grouping = "bigwig"
        else:
            obs = [str(x) for x in list(printer.insertion_file.obs_names)]
            cell_grouping = group_name if group_name in obs else (obs[0] if len(obs) == 1 else obs)
        shoebox_dir = print_footprints_dir(work_dir) / "shoebox"
        shoebox_dir.mkdir(parents=True, exist_ok=True)
        _msg("export_footprint_bed3 →", shoebox_dir)
        scp_module.tl.export_footprint_bed3(
            printer,
            cell_grouping=cell_grouping,
            group_names=group_name,
            regions=str(regions_bed),
            modes=modes,
            n_jobs=n_jobs,
            save_path=str(shoebox_dir),
            footprint_save_cutoff=cutoff,
        )
        for cand in (
            shoebox_dir / f"{group_name}.bed.gz",
            shoebox_dir / f"{group_name}.bed",
        ):
            if cand.is_file():
                _msg("shoebox bed:", cand)
                break

    marker = print_footprints_dir(work_dir) / "print_footprints_complete.json"
    marker.write_text(
        (
            "{\n"
            f'  "group_name": "{group_name}",\n'
            f'  "save_key": "{save_key}",\n'
            f'  "modes": {modes!r},\n'
            f'  "cutoff": {cutoff},\n'
            f'  "bed5": "{out_bed}",\n'
            f'  "n_intervals": {n}\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    return out_bed
