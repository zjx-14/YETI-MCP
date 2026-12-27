"""Find figure inputs that a finished run directory already contains.

A path is recorded only when that file is in the directory. A sibling such as
``{run}_motif`` or ``{run}_gchromvar`` is not created and not guessed.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

# Paper panel, then how this workflow figure differs from that page.
PAPER: dict[str, tuple[str, str]] = {
    "footprint_count": (
        "Fig. 4b",
        "Count of footprints in this run. Not the fourteen-caller boxplot.",
    ),
    "length_ridge": (
        "Fig. S17–S19",
        "One sample's called-length distribution. Not the multi-column ridge grid.",
    ),
    "chromosome_density": (
        "Fig. S29",
        "Chromosome counts for this run. Not the eight-panel per-megabase page.",
    ),
    "position_score": (
        "No Fig. 2–5 or SF28–33 panel",
        "Histogram of the score stored on each footprint. It is not a binding-strength rank page.",
    ),
    "representative_tn5": (
        "No Fig. 2–5 or SF28–33 panel",
        "One highest-scoring locus, 50 bp each side. Not a motif-centred mean profile.",
    ),
    "motif_bound_rank": (
        "Fig. 5 motif ranking",
        "Bar chart of BINDetect bound counts. Not the Fig. 5e motif-centred curve.",
    ),
    "motif_bound_distribution": (
        "Fig. 5 motif ranking",
        "Histogram of bound counts across motifs. Not a per-TF precision plot.",
    ),
    "motif_score_distribution": (
        "Fig. 5 motif ranking",
        "Footprint-score histogram for rows named as one motif. Not a PWM bit score.",
    ),
    "motif_sequence_logo": (
        "Fig. 5 motif identity",
        "The logo PNG already stored under TFBS/. This workflow does not draw a new logo.",
    ),
    "motif_profile": (
        "Fig. 5e",
        "One motif's mean signal with versus without footprint overlap. Not the multi-cell page.",
    ),
    "group_jaccard": (
        "Fig. 4c; Fig. S32–S33",
        "Base-pair Jaccard from group BEDs. The manuscript interval-Jaccard square is drawn only when that matrix file is already recorded.",
    ),
    "mds": (
        "Fig. 4c embedding",
        "Classical MDS of the base-pair Jaccard distance. No class ellipses.",
    ),
    "genetic_enrichment": (
        "Fig. 4f; Fig. 5g–h",
        "One Z heatmap. A star means Z > 0 and BH q < 0.05 among the tests on this figure. Not an LDSC page.",
    ),
    "depth_metrics": (
        "Fig. 2 metric panels",
        "Per-TF footprint AUPRC, precision versus recall, and a caller-by-TF heatmap from metrics.json. Not the manuscript subsampled rank square, and not Fig. S28.",
    ),
}


def paper_for(category: str) -> dict[str, str]:
    pair = PAPER.get(str(category or ""))
    if not pair:
        return {}
    return {"paper_panel": pair[0], "paper_difference": pair[1]}


def _first(paths: list[Path]) -> Path | None:
    for path in paths:
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def discover_run_artifacts(run_dir: str | Path) -> dict[str, Any]:
    """Paths inside ``run_dir`` that the existing plotters already know how to read."""
    root = Path(run_dir)
    if not root.is_dir():
        return {}
    found: dict[str, Any] = {"run_dir": str(root), "artifacts_scanned": True}
    bed = _first([
        root / "footprints.bed",
        root / "footprints" / "footprints.bed",
    ])
    if bed is not None:
        found["footprint_bed"] = str(bed)
        found["bed"] = str(bed)
    bind = _first([
        root / "overview" / "bindetect_results.txt",
        root / "bindetect_results.txt",
    ])
    if bind is not None:
        found["bindetect_results"] = str(bind)
    tfbs = root / "TFBS"
    if tfbs.is_dir():
        logos = sorted(path for path in tfbs.glob("*/*.png") if path.is_file() and path.stat().st_size > 0)
        if logos:
            found["motif_logo"] = str(logos[0])
    profile = _first([
        root / "motif_footprint_contrast.tsv",
        root / "tables" / "motif_footprint_contrast.tsv",
    ])
    if profile is not None:
        found["motif_profile"] = str(profile)
    meme = _first([root / "motif_db.meme", root / "motifs.meme"])
    if meme is not None:
        found["motif_db"] = str(meme)
    enrichment = _first([root / "gchromvar.tsv"])
    if enrichment is not None:
        found["enrichment"] = str(enrichment)
        found["enrichment_table"] = str(enrichment)
    metrics = _first([root / "metrics.json", root / "evaluate" / "metrics.json"])
    if metrics is not None:
        found["evaluate_metrics"] = str(metrics)
        found["evaluate_run_dir"] = str(metrics.parent)
    groups = []
    cell_root = root / "by_celltype"
    if cell_root.is_dir():
        groups = sorted(
            path for path in cell_root.glob("*/footprints.bed")
            if path.is_file() and path.stat().st_size > 0
        )
    if len(groups) >= 2:
        found["group_beds"] = [str(path) for path in groups]
        found["n_groups"] = len(groups)
        found["footprint_dir"] = str(cell_root)
    return found


def figure_host_of(executor: Any) -> str:
    """``local`` or ``remote`` from the task executor. An unknown mode is empty."""
    cfg = getattr(executor, "cfg", None)
    mode = str(getattr(cfg, "mode", "") or "")
    if mode == "ssh":
        return "remote"
    if mode == "local":
        return "local"
    return ""


def driver_route(tool: str, figure_host: str) -> str:
    """Where a figure driver runs. The host is already decided; this does not pick one.

    ``local_process`` is the in-process evaluate plotter and only applies when
    the task executor is local. Every remote figure, including evaluate, stays
    on the executor.
    """
    host = str(figure_host or "")
    if host == "local" and tool == "plot_benchmark":
        return "local_process"
    if host == "local":
        return "local_executor"
    if host == "remote":
        return "remote_executor"
    return "blocked"


def remote_inventory_command(run_dir: str) -> str:
    """One read on the execution host. It does not look at this machine."""
    root = shlex.quote(run_dir)
    return "\n".join([
        "echo yeti-figure-inventory",
        f"root={root}",
        'if ! test -d "$root"; then echo ABSENT; exit 0; fi',
        "echo SCANNED",
        'test -f "$root/footprints.bed" && echo "FILE footprint_bed $root/footprints.bed"',
        'test -f "$root/footprints/footprints.bed" && echo "FILE footprint_bed $root/footprints/footprints.bed"',
        'test -f "$root/overview/bindetect_results.txt" && echo "FILE bindetect_results $root/overview/bindetect_results.txt"',
        'test -f "$root/bindetect_results.txt" && echo "FILE bindetect_results $root/bindetect_results.txt"',
        'test -f "$root/motif_footprint_contrast.tsv" && echo "FILE motif_profile $root/motif_footprint_contrast.tsv"',
        'test -f "$root/tables/motif_footprint_contrast.tsv" && echo "FILE motif_profile $root/tables/motif_footprint_contrast.tsv"',
        'test -f "$root/motif_db.meme" && echo "FILE motif_db $root/motif_db.meme"',
        'test -f "$root/motifs.meme" && echo "FILE motif_db $root/motifs.meme"',
        'test -f "$root/gchromvar.tsv" && echo "FILE enrichment $root/gchromvar.tsv"',
        'test -f "$root/metrics.json" && echo "FILE evaluate_metrics $root/metrics.json"',
        'test -f "$root/evaluate/metrics.json" && echo "FILE evaluate_metrics $root/evaluate/metrics.json"',
        'if test -d "$root/TFBS"; then',
        '  for dir in "$root/TFBS"/*; do',
        '    for logo in "$dir"/*.png; do',
        '      if test -f "$logo"; then echo "FILE motif_logo $logo"; break 2; fi',
        "    done",
        "  done",
        "fi",
        'if test -d "$root/by_celltype"; then',
        '  for bed in "$root/by_celltype"/*/footprints.bed; do',
        '    if test -f "$bed"; then echo "BED $bed"; fi',
        "  done",
        "fi",
    ])


def parse_inventory(run_dir: str, stdout: str) -> dict[str, Any]:
    """Turn one inventory listing into figure inputs. Lines name files on that host."""
    text = stdout or ""
    if "SCANNED" not in text:
        return {"figure_host": "remote", "artifacts_scanned": True, "run_dir": run_dir}
    found: dict[str, Any] = {
        "figure_host": "remote",
        "artifacts_scanned": True,
        "run_dir": run_dir,
    }
    beds: list[str] = []
    for raw in text.splitlines():
        parts = raw.split()
        if len(parts) >= 3 and parts[0] == "FILE":
            key, path = parts[1], " ".join(parts[2:])
            if key not in found:
                found[key] = path
        elif len(parts) >= 2 and parts[0] == "BED":
            beds.append(" ".join(parts[1:]))
    if found.get("footprint_bed") and "bed" not in found:
        found["bed"] = found["footprint_bed"]
    if found.get("enrichment"):
        found["enrichment_table"] = found["enrichment"]
    metrics = str(found.get("evaluate_metrics") or "")
    if metrics:
        parent, _sep, _name = metrics.rpartition("/")
        if parent:
            found["evaluate_run_dir"] = parent
    if len(beds) >= 2:
        found["group_beds"] = beds
        found["n_groups"] = len(beds)
        found["footprint_dir"] = run_dir.rstrip("/") + "/by_celltype"
    return found


def discover_for_executor(run_dir: str, executor: Any) -> dict[str, Any]:
    """Read figure inputs on the task executor. A remote failure does not read this disk."""
    host = figure_host_of(executor)
    if host == "local":
        found = discover_run_artifacts(run_dir)
        found["figure_host"] = "local"
        eid = str(getattr(getattr(executor, "cfg", None), "executor_id", "") or "")
        if eid:
            found["executor_id"] = eid
        return found
    if host != "remote":
        return {"figure_host_error": "figure execution host is not configured"}
    result = executor.run(remote_inventory_command(run_dir), effect=False)
    if not getattr(result, "ok", False):
        detail = str(getattr(result, "stderr", "") or getattr(result, "stdout", "") or "executor is unavailable")
        return {"figure_host": "remote", "figure_host_error": detail.strip() or "executor is unavailable"}
    found = parse_inventory(run_dir, str(getattr(result, "stdout", "") or ""))
    eid = str(getattr(getattr(executor, "cfg", None), "executor_id", "") or "")
    if eid:
        found["executor_id"] = eid
    return found


def _metrics_file(run_dir: Path) -> Path | None:
    return _first([run_dir / "metrics.json", run_dir / "evaluate" / "metrics.json"])


def draw_evaluate_figures(run_dirs: list[str], outdir: str | Path | None = None) -> dict[str, Any]:
    """Draw evaluate panels in this process.

    Callers may use this only after ``driver_route`` has selected the local
    executor. It does not decide the host and it does not replace a remote call.
    """
    roots = [Path(path) for path in run_dirs if str(path).strip()]
    if not roots or not all(path.is_dir() for path in roots):
        return {
            "local": True,
            "ok": False,
            "error": "evaluate directory is not on the local executor",
            "figures": [],
        }
    if any(_metrics_file(path) is None for path in roots):
        return {
            "local": True,
            "ok": False,
            "error": "metrics.json is not in the evaluate directory",
            "figures": [],
        }
    for path in roots:
        metrics = _metrics_file(path)
        try:
            json.loads(metrics.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {
                "local": True,
                "ok": False,
                "error": "metrics.json could not be read",
                "figures": [],
            }
    viz = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "viz"
    if str(viz) not in sys.path:
        sys.path.insert(0, str(viz))
    try:
        import plot_evaluation as evaluation
    except ImportError as exc:
        return {
            "local": True,
            "ok": False,
            "error": "evaluate panels require matplotlib, which is not installed: " + str(exc),
            "figures": [],
        }

    destination = Path(outdir) if outdir else roots[0] / "results_summary" / "evaluate_figures"
    destination.mkdir(parents=True, exist_ok=True)
    evaluation.T.apply_style()
    runs = [row for row in (evaluation.load_run(path) for path in roots) if row]
    if not runs:
        return {
            "local": True,
            "ok": False,
            "error": "metrics.json could not be read",
            "figures": [],
        }
    written: list[str] = []
    panels: dict[str, str] = {}
    for run in runs:
        tag = run["name"].replace("/", "_")
        per_tf = evaluation.panel_per_tf(run, destination / f"{tag}.auprc_per_tf.png")
        if per_tf is not None:
            written.append(str(per_tf))
            panels["per_tf"] = str(per_tf)
        precision = evaluation.panel_precision_recall(run, destination / f"{tag}.precision_recall.png")
        if precision is not None:
            written.append(str(precision))
            panels["precision_recall"] = str(precision)
    compared = evaluation.panel_compare(runs, destination / "caller_comparison.png", None)
    if compared is not None:
        written.append(str(compared))
        panels["compare"] = str(compared)
    heatmap = evaluation.panel_heatmap(runs, destination / "auprc_per_tf_heatmap.png")
    if heatmap is not None:
        written.append(str(heatmap))
        panels["heatmap"] = str(heatmap)
    if not written:
        return {
            "local": True,
            "ok": False,
            "error": "evaluate panels were not written",
            "figures": [],
        }
    return {
        "local": True,
        "ok": True,
        "figures": written,
        "figure": panels.get("heatmap") or written[-1],
        "panels": panels,
    }
