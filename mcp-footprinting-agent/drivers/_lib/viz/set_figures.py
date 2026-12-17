"""UpSet of caller footprint intervals, and group × TF composition.

Interval overlap uses the same merge and base-pair intersection as the
caller Jaccard in ``run_summary``: spans on one chromosome merge when the
next start is at or before the current end, and any positive overlap counts.
There is no extra overlap threshold.

A consensus region is one maximal span of that union. Membership is the set
of callers whose merged intervals overlap the span. Splitting a span at
caller boundaries would count the same overlap more than once, so those
pieces are not separate intersections.

TF counts follow ``_split_tfs`` and ``_count_annotated_tfs``: one annotation
row is one footprint, a repeated name on that row counts once, and each
distinct TF on the row is incremented. A row with no TF is ``unannotated``.
The stacked percentage uses those assignments as the denominator, so a
footprint with two TFs contributes to both and the segments still sum to
100% of the assignments.
"""

from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path

_TF_EMPTY = {"", ".", "na", "nan", "none"}
_TOP_TFS = 12
_MAX_INTERSECTIONS = 20
_UNANNOTATED = "unannotated"
_OTHER = "Other"


def _intervals():
    from run_summary import Interval, _intersection_bp, _merged_by_chrom, _split_tfs
    return Interval, _merged_by_chrom, _intersection_bp, _split_tfs


def parse_specs(text) -> list[tuple[str, str]]:
    """``Name=/path`` items, separated by commas or newlines. A bare path is kept."""
    if isinstance(text, (list, tuple)):
        raw = [str(item) for item in text]
    else:
        raw = str(text or "").replace("\n", ",").split(",")
    specs: list[tuple[str, str]] = []
    for item in raw:
        piece = item.strip()
        if not piece:
            continue
        if "=" in piece:
            name, path = piece.split("=", 1)
            specs.append((name.strip(), path.strip()))
        else:
            specs.append(("", piece))
    return [(name, path) for name, path in specs if path]


def read_bed(path: Path) -> list[tuple[str, int, int]]:
    rows: list[tuple[str, int, int]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                parts = line.split()
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            rows.append((parts[0], start, end))
    return rows


def consensus_counts(caller_intervals: dict[str, list[tuple[str, int, int]]]) -> dict[frozenset[str], int]:
    """One count per maximal union span. Membership is positive base-pair overlap."""
    Interval, merge, intersection, _split = _intervals()
    merged: dict[str, dict] = {}
    union_rows = []
    for name, rows in caller_intervals.items():
        ivs = [Interval(chrom, start, end, None) for chrom, start, end in rows]
        if not ivs:
            merged[name] = {}
            continue
        blocks, _covered = merge(ivs)
        merged[name] = blocks
        for chrom, spans in blocks.items():
            union_rows.extend(Interval(chrom, start, end, None) for start, end in spans)
    if not union_rows:
        return {}
    union, _covered = merge(union_rows)
    counts: Counter[frozenset[str]] = Counter()
    for chrom, spans in union.items():
        for start, end in spans:
            region = {chrom: [(start, end)]}
            members = [name for name, blocks in merged.items() if blocks and intersection(region, blocks) > 0]
            if members:
                counts[frozenset(members)] += 1
    return dict(counts)


def select_intersections(counts: dict[frozenset[str], int], limit: int = _MAX_INTERSECTIONS):
    """Largest intersections. Ties break by caller name. The table keeps the rest."""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], tuple(sorted(item[0]))))
    if len(ranked) <= limit:
        return ranked, 0
    return ranked[:limit], len(ranked) - limit


def _style():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ink, muted, grid = "#1D3557", "#6C757D", "#DEE2E6"
    try:
        import plot_theme as theme
        theme.apply_style()
        ink = theme.UI_COLORS.ink
        muted = theme.UI_COLORS.text_muted
        grid = theme.UI_COLORS.grid
    except Exception:
        plt.rcParams.update({"axes.unicode_minus": False, "font.size": 11})
    return plt, ink, muted, grid


def _save(fig, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=160, bbox_inches="tight", facecolor="white")


def draw_upset(beds, outdir, *, limit: int = _MAX_INTERSECTIONS) -> dict:
    """Draw the membership matrix. Returns ok=False and no file when it cannot."""
    specs = parse_specs(beds)
    if len(specs) < 2:
        return {"ok": False, "error": "needs at least two callers with footprint intervals", "figures": []}
    intervals: dict[str, list[tuple[str, int, int]]] = {}
    seen: dict[str, int] = {}
    for name, path in specs:
        bed = Path(path)
        if not bed.is_file():
            return {"ok": False, "error": f"footprint intervals are missing: {path}", "figures": []}
        label = name or bed.stem
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f"{label}-{seen[label]}"
        intervals[label] = read_bed(bed)
    active = [name for name, rows in intervals.items() if rows]
    if len(active) < 2:
        return {"ok": False, "error": "fewer than two callers have footprint intervals", "figures": []}
    counts = consensus_counts(intervals)
    if not counts:
        return {"ok": False, "error": "no overlapping or caller-specific consensus regions", "figures": []}
    shown, omitted = select_intersections(counts, limit)
    out = Path(outdir) if outdir else Path(specs[0][1]).parent / "set_figures"
    table = out / "upset_consensus.tsv"
    out.mkdir(parents=True, exist_ok=True)
    callers = sorted(intervals)
    with table.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(["callers", "n_callers", "consensus_regions"])
        for members, size in sorted(counts.items(), key=lambda item: (-item[1], tuple(sorted(item[0])))):
            writer.writerow([",".join(sorted(members)), len(members), size])
    figure = out / "upset.png"
    _draw_upset(callers, shown, omitted, figure)
    return {
        "ok": True,
        "figure": str(figure),
        "figures": [str(figure)],
        "table": str(table),
        "n_intersections": len(counts),
        "n_omitted": omitted,
        "definition": (
            "Each bar is one membership set. Its height is the number of maximal "
            "union spans whose callers overlap that span by at least one base."
        ),
    }


def _draw_upset(callers: list[str], shown, omitted: int, figure: Path) -> None:
    plt, ink, muted, grid = _style()
    n = len(shown)
    height = max(3.2, 0.38 * len(callers) + 2.4)
    fig, (bars, matrix) = plt.subplots(
        2, 1, sharex=True, figsize=(max(4.8, 0.55 * n + 1.6), height),
        gridspec_kw={"height_ratios": [2.2, max(1.4, 0.35 * len(callers))]},
    )
    xs = list(range(n))
    sizes = [size for _members, size in shown]
    bars.bar(xs, sizes, color="#0072B2", width=0.72)
    for x, size in zip(xs, sizes):
        bars.text(x, size, str(size), ha="center", va="bottom", color=ink, fontsize=8)
    bars.set_ylabel("Consensus regions", color=ink)
    bars.set_xlim(-0.6, n - 0.4)
    if sizes:
        bars.set_ylim(0, max(sizes) * 1.22)
    bars.yaxis.set_major_locator(plt.MaxNLocator(integer=True))
    bars.spines["top"].set_visible(False)
    bars.spines["right"].set_visible(False)
    bars.tick_params(colors=ink)
    bars.grid(axis="y", color=grid, linewidth=0.6)
    title = "Caller footprint intersections"
    if omitted:
        title += f" ({n} shown, {omitted} smaller sets in the table)"
    bars.set_title(title, color=ink, loc="left")
    index = {name: i for i, name in enumerate(callers)}
    for x, (members, _size) in enumerate(shown):
        ys = [index[name] for name in members]
        if len(ys) > 1:
            matrix.plot([x, x], [min(ys), max(ys)], color=ink, linewidth=1.2, zorder=1)
        for name in callers:
            y = index[name]
            on = name in members
            matrix.scatter(
                [x], [y], s=46,
                color="#0072B2" if on else "white",
                edgecolor="#0072B2" if on else muted,
                linewidth=0.8, zorder=2,
            )
    matrix.set_yticks(range(len(callers)))
    matrix.set_yticklabels(callers, color=ink)
    matrix.set_xticks(xs)
    matrix.set_xticklabels([str(i + 1) for i in xs], color=ink)
    matrix.set_xlabel("Intersection, largest first (ties by caller name)", color=ink)
    present = plt.Line2D([0], [0], marker="o", linestyle="none", markersize=7,
                         markerfacecolor="#0072B2", markeredgecolor="#0072B2",
                         label="Overlaps this region")
    absent = plt.Line2D([0], [0], marker="o", linestyle="none", markersize=7,
                        markerfacecolor="white", markeredgecolor=muted,
                        label="No overlap")
    matrix.legend(handles=[present, absent], frameon=False, loc="upper left",
                  bbox_to_anchor=(1.02, 1), labelcolor=ink)
    matrix.set_ylim(-0.6, len(callers) - 0.4)
    matrix.tick_params(colors=ink)
    matrix.spines["top"].set_visible(False)
    matrix.spines["right"].set_visible(False)
    _save(fig, figure)
    plt.close(fig)


def composition_counts(rows: list[tuple[str, list[str]]]) -> dict[str, Counter]:
    """Footprint–TF assignments per group, plus an unannotated class."""
    counts: dict[str, Counter] = {}
    for group, tfs in rows:
        bucket = counts.setdefault(group, Counter())
        if not tfs:
            bucket[_UNANNOTATED] += 1
            continue
        for tf in tfs:
            bucket[tf] += 1
    return counts


def read_annotations(specs: list[tuple[str, str]]) -> tuple[list[tuple[str, list[str]]], str]:
    _interval, _merge, _overlap, split = _intervals()
    rows: list[tuple[str, list[str]]] = []
    for name, path in specs:
        ann = Path(path)
        if not ann.is_file():
            return [], f"motif annotation is missing: {path}"
        with ann.open(encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh, delimiter="\t")
            if not reader.fieldnames:
                return [], f"motif annotation has no header: {path}"
            fields = {item.strip().lower(): item for item in reader.fieldnames}
            tf_col = fields.get("annotated_tfs") or fields.get("tf") or fields.get("tfs")
            group_col = (
                fields.get("group") or fields.get("cell_type") or fields.get("celltype")
                or fields.get("lineage") or fields.get("sample")
            )
            if not tf_col:
                return [], f"motif annotation column is missing: {path}"
            if not group_col and not name:
                return [], f"group column is missing: {path}"
            for rec in reader:
                group = (rec.get(group_col) or "").strip() if group_col else ""
                group = group or name
                if not group or group.lower() in _TF_EMPTY:
                    return [], f"a footprint row has no group: {path}"
                rows.append((group, split(rec.get(tf_col) or "")))
    if not rows:
        return [], "motif annotation has no footprint rows"
    return rows, ""


def select_tfs(counts: dict[str, Counter], top_n: int = _TOP_TFS) -> list[str]:
    totals: Counter = Counter()
    for bucket in counts.values():
        for tf, n in bucket.items():
            if tf != _UNANNOTATED:
                totals[tf] += n
    ranked = sorted(totals, key=lambda tf: (-totals[tf], tf))
    return ranked[:top_n]


def composition_frame(counts: dict[str, Counter], top: list[str]) -> dict[str, dict[str, float]]:
    """Raw assignment counts. TFs outside ``top`` add into Other. Groups are sorted by name."""
    frame: dict[str, dict[str, float]] = {}
    for group in sorted(counts):
        bucket = counts[group]
        row = {tf: float(bucket.get(tf, 0)) for tf in top}
        other = sum(n for tf, n in bucket.items() if tf not in top and tf != _UNANNOTATED)
        row[_OTHER] = float(other)
        row[_UNANNOTATED] = float(bucket.get(_UNANNOTATED, 0))
        frame[group] = row
    return frame


def _segments(top: list[str], include_other: bool) -> list[str]:
    parts = [_UNANNOTATED]
    if include_other:
        parts.append(_OTHER)
    parts.extend(reversed(top))
    return parts


def draw_lineage(annotations, outdir, *, mode: str = "fraction", top_n: int = _TOP_TFS) -> dict:
    """Stacked composition. ``fraction`` is the default; ``count`` writes the count figure too."""
    specs = parse_specs(annotations)
    if not specs:
        return {"ok": False, "error": "group motif annotation is missing", "figures": []}
    parsed, error = read_annotations(specs)
    if error:
        return {"ok": False, "error": error, "figures": []}
    counts = composition_counts(parsed)
    if len(counts) < 1:
        return {"ok": False, "error": "no groups in the motif annotation", "figures": []}
    top = select_tfs(counts, top_n)
    frame = composition_frame(counts, top)
    include_other = any(row[_OTHER] > 0 for row in frame.values())
    out = Path(outdir) if outdir else Path(specs[0][1]).parent / "set_figures"
    out.mkdir(parents=True, exist_ok=True)
    table = out / "lineage_tf_composition.tsv"
    with table.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        tfs = sorted({tf for bucket in counts.values() for tf in bucket})
        writer.writerow(["group", *tfs])
        for group in sorted(counts):
            writer.writerow([group, *[counts[group].get(tf, 0) for tf in tfs]])
    figures = []
    modes = ["fraction", "count"] if mode == "both" else [mode or "fraction"]
    primary = ""
    for item in modes:
        if item not in {"fraction", "count"}:
            return {"ok": False, "error": f"unknown composition mode: {item}", "figures": []}
        name = "lineage_tf_composition.png" if item == "fraction" else "lineage_tf_composition_counts.png"
        figure = out / name
        _draw_stack(frame, top, include_other, figure, item)
        figures.append(str(figure))
        if item == "fraction" or not primary:
            primary = str(figure)
    return {
        "ok": True,
        "figure": primary,
        "figures": figures,
        "table": str(table),
        "definition": (
            "Each footprint row adds one assignment per distinct TF. "
            "Rows with no TF are unannotated. Percentages divide by the group's assignments."
        ),
    }


def _draw_stack(frame, top, include_other: bool, figure: Path, mode: str) -> None:
    plt, ink, muted, grid = _style()
    groups = list(frame)
    segments = _segments(top, include_other)
    colors = {
        _UNANNOTATED: "#D0D5DD",
        _OTHER: "#8D99AE",
    }
    palette = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#F0E442", "#332288"]
    for i, tf in enumerate(top):
        colors[tf] = palette[i % len(palette)]
    fig, ax = plt.subplots(figsize=(max(4.6, 0.7 * len(groups) + 1.8), 4.6))
    bottoms = [0.0] * len(groups)
    for segment in segments:
        raw = []
        for group in groups:
            total = sum(frame[group].values())
            value = frame[group].get(segment, 0.0)
            raw.append((100.0 * value / total) if mode == "fraction" and total else value)
        if sum(raw) == 0:
            continue
        ax.bar(groups, raw, bottom=bottoms, color=colors[segment], width=0.72, label=segment, edgecolor="white", linewidth=0.4)
        bottoms = [a + b for a, b in zip(bottoms, raw)]
    ax.set_ylabel("Share of assignments (%)" if mode == "fraction" else "Footprint–TF assignments", color=ink)
    if mode == "count":
        ax.yaxis.set_major_locator(plt.MaxNLocator(integer=True))
    ax.set_xlabel("Group", color=ink)
    ax.set_title("TF composition by group", color=ink, loc="left")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.tick_params(colors=ink)
    ax.grid(axis="y", color=grid, linewidth=0.6)
    ax.legend(frameon=False, bbox_to_anchor=(1.02, 1), loc="upper left", labelcolor=ink)
    fig.tight_layout()
    _save(fig, figure)
    plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    """Entry point used inside the biotools image. The MCP host does not call the drawers."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="UpSet and lineage TF composition")
    parser.add_argument("--kind", required=True, choices=["upset", "lineage"])
    parser.add_argument("--specs", required=True, help="Name=path items, comma-separated")
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--mode", default="fraction", choices=["fraction", "count", "both"])
    parser.add_argument("--top-n", type=int, default=_TOP_TFS)
    parser.add_argument("--limit", type=int, default=_MAX_INTERSECTIONS)
    args = parser.parse_args(argv)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        if args.kind == "upset":
            summary = draw_upset(args.specs, outdir, limit=args.limit)
        else:
            summary = draw_lineage(args.specs, outdir, mode=args.mode, top_n=args.top_n)
    except Exception as exc:
        summary = {"ok": False, "error": str(exc), "figures": []}
    (outdir / "plot.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if summary.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
