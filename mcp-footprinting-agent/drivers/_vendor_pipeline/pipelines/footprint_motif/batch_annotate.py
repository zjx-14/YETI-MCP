"""Native (no Apptainer) batch footprint × FIMO annotation."""

from __future__ import annotations

import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from pipelines.footprint_motif.fimo_bed_cache import build_sorted_fimo_cache
from pipelines.footprint_motif.interval_intersect import (
    Bed3,
    compare_overlap_results,
    intersect_twopointer,
    load_bed3,
    load_fimo_bed6,
    summarize_overlap_rows,
    time_intersect_bedtools,
    time_intersect_twopointer,
)
from pipelines.footprint_motif.sample_annotation import matched_footprints_path
from pipelines.trace.tf_list import read_tf_lines


def _fp_chroms(footprints3: Path) -> Set[str]:
    chroms: Set[str] = set()
    with footprints3.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            chroms.add(line.split("\t", 1)[0])
    return chroms


def _status_for_summary(summary: dict, *, skip_on_empty: bool) -> str:
    if summary["n_unique_footprints"] > 0:
        return "ok"
    return "skipped_empty" if skip_on_empty else "error"


def annotate_one_tf_native(
    *,
    tf: str,
    footprints3: Path,
    fimo_root: Path,
    motif_transfac: Path,
    fimo_top: int = 0,
    method: str = "twopointer",
    chr_workers: int = 1,
    tmp_base: Optional[Path] = None,
    write_matched: bool = False,
    skip_on_empty: bool = True,
    force_cache_rebuild: bool = False,
    fp_chroms: Optional[Set[str]] = None,
    fps_preloaded: Optional[List[Bed3]] = None,
) -> dict:
    """Annotate one TF in-process (no container)."""
    if fp_chroms is None:
        fp_chroms = _fp_chroms(footprints3)
    t_cache0 = time.perf_counter()
    bed_path, cache_stats = build_sorted_fimo_cache(
        fimo_root=fimo_root,
        tf=tf,
        motif_transfac=motif_transfac,
        fp_chroms=fp_chroms,
        fimo_top=fimo_top,
        force=force_cache_rebuild,
    )
    cache_sec = time.perf_counter() - t_cache0

    if method == "bedtools":
        rows, intersect_sec = time_intersect_bedtools(footprints3, bed_path)
    elif method == "twopointer":
        fps = fps_preloaded if fps_preloaded is not None else load_bed3(footprints3)
        fimo = load_fimo_bed6(bed_path)
        rows, intersect_sec = time_intersect_twopointer(
            fps, fimo, workers=chr_workers, fp_chroms=fp_chroms
        )
    else:
        raise ValueError(f"unknown method: {method}")

    summary = summarize_overlap_rows(rows)
    footprint_keys = list({(r[0], r[1], r[2]) for r in rows})
    if write_matched and tmp_base is not None:
        out = matched_footprints_path(tmp_base, tf)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "".join(f"{c}\t{s}\t{e}\t{mid}\t{tf}\n" for c, s, e, mid in rows),
            encoding="utf-8",
        )

    return {
        "tf": tf,
        "method": method,
        "status": _status_for_summary(summary, skip_on_empty=skip_on_empty),
        "n_footprints_annotated": summary["n_unique_footprints"],
        "n_overlap_rows": summary["n_overlap_rows"],
        "cache_sec": round(cache_sec, 4),
        "cache_hit": cache_stats.get("cache_hit", False),
        "intersect_sec": round(intersect_sec, 4),
        "fimo_lines": cache_stats.get("n_lines", 0),
        "sorted_bed": str(bed_path),
        "footprint_keys": footprint_keys,
    }


def annotate_tfs_native_serial(
    *,
    tfs: List[str],
    footprints3: Path,
    fimo_root: Path,
    motif_transfac: Path,
    fimo_top: int = 0,
    method: str = "twopointer",
    tmp_base: Optional[Path] = None,
    write_matched: bool = False,
    skip_on_empty: bool = True,
    progress_every: int = 50,
    on_progress: Optional[Callable[[int, int, dict], None]] = None,
) -> List[dict]:
    """
    Annotate many TFs in one Python process (no per-TF Apptainer, no chr parallel).

    Footprints are loaded once; each TF uses the persistent coordinate-sorted FIMO cache.
    """
    fp_chroms = _fp_chroms(footprints3)
    fps_preloaded = load_bed3(footprints3) if method == "twopointer" else None
    rows: List[dict] = []
    total = len(tfs)
    for idx, tf in enumerate(tfs, start=1):
        try:
            row = annotate_one_tf_native(
                tf=tf,
                footprints3=footprints3,
                fimo_root=fimo_root,
                motif_transfac=motif_transfac,
                fimo_top=fimo_top,
                method=method,
                chr_workers=1,
                tmp_base=tmp_base,
                write_matched=write_matched,
                skip_on_empty=skip_on_empty,
                fp_chroms=fp_chroms,
                fps_preloaded=fps_preloaded,
            )
        except Exception as e:
            row = {
                "tf": tf,
                "method": method,
                "status": "error",
                "n_footprints_annotated": 0,
                "n_overlap_rows": 0,
                "message": str(e),
            }
        rows.append(row)
        if on_progress is not None:
            on_progress(idx, total, row)
    return rows


def _batch_worker(args: tuple) -> dict:
    kw = args[0]
    method = kw.get("method", "twopointer")
    try:
        return annotate_one_tf_native(**kw)
    except Exception as e:
        return {
            "tf": kw["tf"],
            "method": method,
            "status": "error",
            "n_footprints_annotated": 0,
            "n_overlap_rows": 0,
            "message": str(e),
        }


def annotate_tfs_native_batch(
    *,
    tfs: List[str],
    footprints3: Path,
    fimo_root: Path,
    motif_transfac: Path,
    fimo_top: int = 0,
    method: str = "twopointer",
    chr_workers: int = 1,
    tf_workers: int = 1,
    tmp_base: Optional[Path] = None,
    write_matched: bool = False,
    skip_on_empty: bool = True,
    on_progress: Optional[Callable[[int, int, dict], None]] = None,
) -> List[dict]:
    """In-process TF annotation; ``tf_workers>1`` uses ProcessPoolExecutor (chr_workers stay at 1)."""
    if tf_workers <= 1:
        return annotate_tfs_native_serial(
            tfs=tfs,
            footprints3=footprints3,
            fimo_root=fimo_root,
            motif_transfac=motif_transfac,
            fimo_top=fimo_top,
            method=method,
            tmp_base=tmp_base,
            write_matched=write_matched,
            skip_on_empty=skip_on_empty,
            on_progress=on_progress,
        )
    task_kwargs = [
        {
            "tf": tf,
            "footprints3": footprints3,
            "fimo_root": fimo_root,
            "motif_transfac": motif_transfac,
            "fimo_top": fimo_top,
            "method": method,
            "chr_workers": chr_workers,
            "tmp_base": tmp_base,
            "write_matched": write_matched,
            "skip_on_empty": skip_on_empty,
        }
        for tf in tfs
    ]
    rows: List[dict] = []
    total = len(task_kwargs)
    done_n = 0
    with ProcessPoolExecutor(max_workers=tf_workers) as ex:
        futs = {ex.submit(_batch_worker, (kw,)): kw["tf"] for kw in task_kwargs}
        for fut in as_completed(futs):
            row = fut.result()
            rows.append(row)
            done_n += 1
            if on_progress is not None:
                on_progress(done_n, total, row)
    rows.sort(key=lambda r: r["tf"])
    return rows


def benchmark_methods_for_tf(
    *,
    tf: str,
    footprints3: Path,
    fimo_root: Path,
    motif_transfac: Path,
    fimo_top: int = 0,
    chr_workers: int = 4,
    force_cache_rebuild: bool = False,
) -> dict:
    """Build cache once; time bedtools vs two-pointer; compare consistency."""
    fp_chroms = _fp_chroms(footprints3)
    t0 = time.perf_counter()
    bed_path, cache_stats = build_sorted_fimo_cache(
        fimo_root=fimo_root,
        tf=tf,
        motif_transfac=motif_transfac,
        fp_chroms=fp_chroms,
        fimo_top=fimo_top,
        force=force_cache_rebuild,
    )
    cache_sec = time.perf_counter() - t0

    fps = load_bed3(footprints3)
    fimo = load_fimo_bed6(bed_path)

    tp_rows, tp_sec = time_intersect_twopointer(
        fps, fimo, workers=1, fp_chroms=fp_chroms
    )
    tp_par_rows, tp_par_sec = time_intersect_twopointer(
        fps, fimo, workers=chr_workers, fp_chroms=fp_chroms
    )
    bt_rows, bt_sec = time_intersect_bedtools(footprints3, bed_path)

    cmp_serial = compare_overlap_results(tp_rows, bt_rows)
    cmp_parallel = compare_overlap_results(tp_par_rows, bt_rows)

    methods = {
        "twopointer_serial": {"sec": tp_sec, **summarize_overlap_rows(tp_rows)},
        "twopointer_chr_parallel": {"sec": tp_par_sec, **summarize_overlap_rows(tp_par_rows)},
        "bedtools": {"sec": bt_sec, **summarize_overlap_rows(bt_rows)},
    }
    fastest = min(methods.items(), key=lambda kv: kv[1]["sec"])[0]

    return {
        "tf": tf,
        "fimo_top": fimo_top,
        "sorted_bed": str(bed_path),
        "cache": {**cache_stats, "wall_sec": round(cache_sec, 4)},
        "methods": methods,
        "fastest": fastest,
        "consistent_serial_vs_bedtools": cmp_serial,
        "consistent_parallel_vs_bedtools": cmp_parallel,
    }


def benchmark_tf_parallel(
    *,
    tfs: List[str],
    footprints3: Path,
    fimo_root: Path,
    motif_transfac: Path,
    fimo_top: int = 10000,
    tf_workers_list: Optional[List[int]] = None,
    write_matched: bool = False,
) -> dict:
    """Time serial vs TF-parallel batch; verify per-TF counts match serial."""
    if tf_workers_list is None:
        tf_workers_list = [8]
    serial_t0 = time.perf_counter()
    serial_rows = annotate_tfs_native_batch(
        tfs=tfs,
        footprints3=footprints3,
        fimo_root=fimo_root,
        motif_transfac=motif_transfac,
        fimo_top=fimo_top,
        method="twopointer",
        chr_workers=1,
        tf_workers=1,
        write_matched=write_matched,
    )
    serial_sec = time.perf_counter() - serial_t0
    serial_by_tf = {r["tf"]: r for r in serial_rows}

    parallel_runs: List[dict] = []
    for w in tf_workers_list:
        if w <= 1:
            continue
        t0 = time.perf_counter()
        par_rows = annotate_tfs_native_batch(
            tfs=tfs,
            footprints3=footprints3,
            fimo_root=fimo_root,
            motif_transfac=motif_transfac,
            fimo_top=fimo_top,
            method="twopointer",
            chr_workers=1,
            tf_workers=w,
            write_matched=write_matched,
        )
        wall = time.perf_counter() - t0
        mismatches: List[dict] = []
        for tf in tfs:
            a = serial_by_tf.get(tf, {})
            b = next((r for r in par_rows if r["tf"] == tf), {})
            if (
                a.get("n_footprints_annotated") != b.get("n_footprints_annotated")
                or a.get("n_overlap_rows") != b.get("n_overlap_rows")
                or a.get("status") != b.get("status")
            ):
                mismatches.append(
                    {
                        "tf": tf,
                        "serial": {
                            "fp": a.get("n_footprints_annotated"),
                            "rows": a.get("n_overlap_rows"),
                            "status": a.get("status"),
                        },
                        "parallel": {
                            "fp": b.get("n_footprints_annotated"),
                            "rows": b.get("n_overlap_rows"),
                            "status": b.get("status"),
                        },
                    }
                )
        parallel_runs.append(
            {
                "tf_workers": w,
                "wall_sec": round(wall, 4),
                "speedup_vs_serial": round(serial_sec / wall, 3) if wall > 0 else None,
                "identical_to_serial": len(mismatches) == 0,
                "n_mismatch": len(mismatches),
                "sample_mismatch": mismatches[:5],
            }
        )

    return {
        "n_tf": len(tfs),
        "fimo_top": fimo_top,
        "write_matched": write_matched,
        "serial_wall_sec": round(serial_sec, 4),
        "parallel": parallel_runs,
        "recommendation": (
            max(parallel_runs, key=lambda r: r.get("speedup_vs_serial") or 0)
            if parallel_runs
            else None
        ),
    }


def load_tf_list(path: Path) -> List[str]:
    return read_tf_lines(path)
