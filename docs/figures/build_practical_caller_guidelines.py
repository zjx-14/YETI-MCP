#!/usr/bin/env python3
"""Rebuild the practical caller guideline table and decision tree.

Leaves are the current ``recommend_caller`` return. An omitted motif strategy
is two separate family lists, so the figure does not draw a merged ranking.
Balanced leaves show the tool's preference limit (four). Other goals show the
suggested caller, or the tie.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp-footprinting-agent"))

from mcp_footprint.benchmark import load_benchmark  # noqa: E402
from mcp_footprint.catalog import load_catalog  # noqa: E402
from mcp_footprint.config import Config  # noqa: E402
from mcp_footprint.recommender import recommend  # noqa: E402
from mcp_footprint.registry import load_registry  # noqa: E402

AGENT = ROOT / "mcp-footprinting-agent"
OUT_DIR = Path(__file__).resolve().parent

ASSAYS = (
    ("ATAC-seq", {"n_reads": 229_000_000}),
    ("DNase-seq", {"n_reads": 328_000_000}),
    ("scATAC", {"n_barcodes": 12_621}),
    ("deaminase", {"n_reads": 105_000_000}),
)
GOALS = ("balanced", "accuracy", "robustness", "speed", "memory")
FAMILIES = ("motif-agnostic", "motif-informed")
RANK_FILL = ("#08306b", "#2171b5", "#6baed6", "#eff3ff")
HEADER = [
    "assay", "gpu_available", "strategy", "goal", "depth_status",
    "suggested_caller", "tied_callers", "rank", "caller", "display_name",
    "caller_strategy", "compute", "preference_score", "record_score",
    "per_tf_auprc", "integrated_score", "accuracy", "robustness", "wall_hours",
    "peak_mem_gb", "resource_depth", "resource_source",
]


def _fmt(value: object) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        text = f"{value:.4f}".rstrip("0").rstrip(".")
        if "." not in text:
            text += ".0"
        return text
    return str(value)


def _load():
    return (
        load_registry(AGENT / "registry" / "tools.yaml"),
        load_benchmark(AGENT / "data" / "benchmark_results.json"),
        load_catalog(Config().benchmark_catalog),
    )


def _call(reg, bench, cat, assay: str, goal: str, strategy: str, gpu: bool, library: dict):
    out = recommend(
        reg, bench, assay=assay, catalog=cat, top_k=5, goal=goal,
        gpu_available=gpu, cell_line="K562", strategy=strategy, **library,
    )
    group = (out.get("preference_groups") or {}).get(strategy) or {}
    rows = group.get("recommendations") or out.get("recommendations") or []
    suggested = group.get("suggested_caller")
    if suggested is None and "suggested_caller" not in group:
        suggested = out.get("suggested_caller")
    tied = group.get("tied_callers") or []
    depth = (out.get("depth_match") or {}).get("status") or ""
    return suggested, tied, rows, depth


def _tsv_rows(reg, bench, cat) -> list[dict[str, str]]:
    written: list[dict[str, str]] = []
    plans = [(True, GOALS), (False, ("balanced",))]
    for gpu, goals in plans:
        for assay, library in ASSAYS:
            for strategy in FAMILIES:
                for goal in goals:
                    suggested, tied, rows, depth = _call(
                        reg, bench, cat, assay, goal, strategy, gpu, library)
                    if not rows:
                        written.append({
                            "assay": assay,
                            "gpu_available": _fmt(gpu),
                            "strategy": strategy,
                            "goal": goal,
                            "depth_status": depth,
                        })
                        continue
                    for row in rows:
                        evidence = row.get("evidence") or {}
                        written.append({
                            "assay": assay,
                            "gpu_available": _fmt(gpu),
                            "strategy": strategy,
                            "goal": goal,
                            "depth_status": depth,
                            "suggested_caller": suggested or "",
                            "tied_callers": ";".join(tied),
                            "rank": _fmt(row.get("category_rank")),
                            "caller": row.get("caller") or "",
                            "display_name": row.get("display_name") or row.get("caller") or "",
                            "caller_strategy": row.get("strategy") or "",
                            "compute": row.get("compute") or "",
                            "preference_score": _fmt(row.get("preference_score")),
                            "record_score": _fmt(row.get("record_score")),
                            "per_tf_auprc": _fmt(evidence.get("per_tf_auprc")),
                            "integrated_score": _fmt(row.get("integrated_score")),
                            "accuracy": _fmt(evidence.get("accuracy")),
                            "robustness": _fmt(evidence.get("robustness")),
                            "wall_hours": _fmt(evidence.get("wall_hours")),
                            "peak_mem_gb": _fmt(evidence.get("peak_mem_gb")),
                            "resource_depth": _fmt(evidence.get("resource_depth")),
                            "resource_source": _fmt(evidence.get("resource_source")),
                        })
    return written


def _write_tsv(rows: list[dict[str, str]]) -> None:
    path = OUT_DIR / "practical-caller-guidelines.tsv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, HEADER, delimiter="\t", lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in HEADER})


def _text_width(text: str, size: float) -> float:
    width = 0.0
    for char in text:
        width += size if ord(char) > 127 else size * 0.62
    return width


class _Svg:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.height = 80

    def text(self, x: float, y: float, body: str, size: float, weight: int = 400, fill: str = "#111") -> None:
        self.parts.append(
            f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size:g}" font-weight="{weight}" fill="{fill}">'
            f"{escape(body)}</text>"
        )

    def box(self, x: float, y: float, w: float, h: float, fill: str, stroke: str = "#222", sw: float = 1) -> None:
        self.parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="2" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>'
        )

    def vline(self, x: float, y1: float, y2: float) -> None:
        self.parts.append(
            f'<path d="M {x:.1f} {y1:.1f} V {y2:.1f}" fill="none" stroke="#222" stroke-width="1.2"/>'
        )

    def hline(self, x1: float, x2: float, y: float) -> None:
        self.parts.append(
            f'<path d="M {x1:.1f} {y:.1f} H {x2:.1f}" fill="none" stroke="#222" stroke-width="1.2"/>'
        )


def _name_chip(svg: _Svg, x: float, y: float, label: str) -> None:
    width = _text_width(label, 11) + 16
    svg.box(x, y, width, 18, "#08306b", "#08306b", 0.8)
    svg.text(x + 8, y + 13, label, 11, 400, "#ffffff")


def _empty_chip(svg: _Svg, x: float, y: float) -> None:
    svg.box(x, y, 64, 18, "#f3f3f3", "#999", 0.8)
    svg.text(x + 8, y + 13, "unranked", 11, 400, "#333")


def _ranked_chips(svg: _Svg, x: float, y: float, rows: list[dict]) -> None:
    cursor = x
    for index, row in enumerate(rows):
        rank = int(row.get("category_rank") or index + 1)
        label = row.get("display_name") or row["caller"]
        fill = RANK_FILL[min(rank, 4) - 1]
        ink = "#ffffff" if rank <= 2 else "#082033"
        width = _text_width(f"{rank} {label}", 11) + 18
        svg.box(cursor, y, width, 18, fill, "#08306b", 0.6)
        svg.text(cursor + 4, y + 13, str(rank), 10, 600, ink)
        svg.text(cursor + 16, y + 13, label, 11, 400, ink)
        cursor += width + 6


def _leaf(svg: _Svg, x: float, y: float, goal: str, suggested, tied, rows: list[dict]) -> None:
    if goal == "balanced" and rows:
        _ranked_chips(svg, x, y, rows)
        return
    leaders = [row for row in rows if int(row.get("category_rank") or 1) == 1]
    if tied and len(leaders) > 1:
        label = " = ".join(row.get("display_name") or row["caller"] for row in leaders)
        _name_chip(svg, x, y, label)
        return
    if suggested:
        shown = next((row for row in rows if row.get("caller") == suggested), None)
        label = (shown or {}).get("display_name") or suggested
        _name_chip(svg, x, y, label)
        return
    _empty_chip(svg, x, y)


def _write_svg(reg, bench, cat) -> None:
    svg = _Svg()
    svg.text(28, 32, "How to choose a footprint caller", 20, 600)
    svg.text(28, 54, "Follow each question downward. As in Saelens et al., Nat Biotechnol 2019 Fig. 5, known conditions choose the branch and the leaves are methods.", 12, 400, "#333")
    svg.text(28, 72, "When no motif strategy is named, the two families come back separately and are not merged. A balanced goal draws the top four of that family. Other goals show only the suggested caller.", 12, 400, "#333")
    svg.box(28, 98, 390, 34, "#f7f7f7")
    svg.text(38, 119.5, "Start: full-depth K562 library, GPU available", 13, 600)
    svg.vline(48, 132, 148)
    svg.box(28, 148, 168, 32, "#f7f7f7")
    svg.text(38, 168.6, "Which assay?", 13, 600)
    y = 194.0
    assay_mids: list[float] = []
    for assay, library in ASSAYS:
        svg.box(56, y, 150, 30, "#f7f7f7")
        svg.text(66, y + 19.6, assay, 13, 600)
        assay_mids.append(y + 15)
        svg.vline(76, y + 30, y + 42)
        y += 42
        svg.box(76, y, 220, 28, "#f7f7f7")
        svg.text(86, y + 18.2, "Which motif family?", 12, 600)
        family_top = y + 28
        y += 46
        for strategy in FAMILIES:
            svg.text(108, y, strategy, 13, 600)
            branch_y = y - 4
            y += 22
            goal_ys: list[float] = []
            for goal in GOALS:
                suggested, tied, rows, _depth = _call(
                    reg, bench, cat, assay, goal, strategy, True, library)
                svg.text(132, y + 12, goal, 12, 400, "#333")
                _leaf(svg, 214, y, goal, suggested, tied, rows)
                goal_ys.append(y + 9)
                y += 26
            svg.vline(118, goal_ys[0], goal_ys[-1])
            for gy in goal_ys:
                svg.hline(118, 128, gy)
            svg.hline(96, 108, branch_y)
            y += 8
        svg.vline(96, family_top, y - 30)
        y += 12
    if assay_mids:
        svg.vline(48, 180, assay_mids[-1])
        for mid in assay_mids:
            svg.hline(48, 56, mid)
    foot = y + 8
    svg.text(28, foot, "ATAC-seq 2.29e8 reads, DNase-seq 3.28e8 reads, scATAC 12,621 barcodes, aligned to the published K562 100% library.", 11, 400, "#444")
    svg.text(28, foot + 18, "Deaminase is passed 1.05e8 reads. Resource curves count cuts, so the read count does not match. depth is unsupported_unit, and speed and memory do not have complete evidence.", 11, 400, "#444")
    svg.height = foot + 36
    body = "\n".join(svg.parts)
    document = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="1120" height="{svg.height:.0f}" viewBox="0 0 1120 {svg.height:.0f}" role="img">
<title>How to choose a footprint caller</title>
<desc>Decision tree of recommend_caller results: assay, then method category, then objective. Motif-agnostic and motif-informed stay separate.</desc>
<rect width="100%" height="100%" fill="#ffffff"/>
<g font-family="Helvetica, Arial, PingFang SC, Hiragino Sans GB, sans-serif">
{body}
</g>
</svg>
'''
    (OUT_DIR / "practical-caller-guidelines.svg").write_text(document, encoding="utf-8")


def main() -> None:
    reg, bench, cat = _load()
    _write_tsv(_tsv_rows(reg, bench, cat))
    _write_svg(reg, bench, cat)


if __name__ == "__main__":
    main()
